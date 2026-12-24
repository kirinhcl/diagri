"""Randomization and experimental-design checks (spec 6.3). Pure and seed-reproducible."""

import math
import random
from collections import Counter
from collections.abc import Collection, Sequence
from itertools import groupby
from statistics import NormalDist
from typing import Literal

from growbridge.archive.models import Allocation, ResearchProtocol
from growbridge.planning.findings import block as _block
from growbridge.planning.findings import hint as _hint
from growbridge.planning.findings import treatment_name
from growbridge.ports import Finding

MIN_SAMPLE_SIZE = 2
SD_OF_DIFFERENCE = math.sqrt(2)  # of two independent values, in units of the sd of one
SMALL_COUNT = 2  # times the fewest blocks that can conclude: up to here one block is added


def _check_treatments(treatment_ids: Sequence[str]) -> None:
    if not treatment_ids:
        raise ValueError("At least one treatment is required")
    if len(set(treatment_ids)) != len(treatment_ids):
        raise ValueError("Treatment ids must be unique")


def randomize_series(
    treatment_ids: Sequence[str], blocks: int, seed: int, unit: str = "tent-1"
) -> tuple[Allocation, ...]:
    """One tent, one round at a time: every block holds each treatment once, in seeded order."""
    _check_treatments(treatment_ids)
    if blocks < 1:
        raise ValueError("At least one block is required")
    rng = random.Random(seed)
    allocations = []
    for block in range(1, blocks + 1):
        order = list(treatment_ids)
        rng.shuffle(order)
        for position, treatment_id in enumerate(order):
            round_number = (block - 1) * len(order) + position + 1
            allocations.append(
                Allocation(round=round_number, block=block, unit=unit, treatment_id=treatment_id)
            )
    return tuple(allocations)


def randomize_tents(
    treatment_ids: Sequence[str], units: Sequence[str], rounds: int, seed: int
) -> tuple[Allocation, ...]:
    """Several tents per round: treatments are shuffled over the tents; the round is the block."""
    _check_treatments(treatment_ids)
    if not units or len(units) % len(treatment_ids) != 0:
        raise ValueError("The number of tents must be a positive multiple of the treatments")
    if rounds < 1:
        raise ValueError("At least one round is required")
    rng = random.Random(seed)
    pool = list(treatment_ids) * (len(units) // len(treatment_ids))
    allocations = []
    for round_number in range(1, rounds + 1):
        rng.shuffle(pool)
        allocations.extend(
            Allocation(round=round_number, block=round_number, unit=unit, treatment_id=treatment)
            for unit, treatment in zip(units, pool, strict=True)
        )
    return tuple(allocations)


def make_up_allocation(protocol: ResearchProtocol, failed_round: int) -> Allocation:
    """Repeat the failed round's treatment in its block under a new round number."""
    failed = next((a for a in protocol.allocations if a.round == failed_round), None)
    if failed is None:
        raise ValueError(f"Protocol has no round {failed_round}")
    newest = max(a.round for a in protocol.allocations)
    return failed.model_copy(update={"round": newest + 1})


def _replicate_counts(protocol: ResearchProtocol) -> Counter[str]:
    """Rounds per known treatment. Tents of one round share its conditions: they add none."""
    known = {t.id for t in protocol.treatments}
    seen = {(a.round, a.treatment_id) for a in protocol.allocations}
    return Counter(treatment for _, treatment in seen if treatment in known)


def _check_membership(protocol: ResearchProtocol, counts: Counter[str]) -> list[Finding]:
    known = {t.id for t in protocol.treatments}
    findings = []
    unknown = sorted({a.treatment_id for a in protocol.allocations} - known)
    if unknown:
        findings.append(
            _block(
                "unknown_treatment",
                f"allocations use unknown treatments {unknown}",
                treatments=unknown,
            )
        )
    control = protocol.control_treatment_id
    if control not in known:  # no treatment of that id, so no name: the id is all there is
        message = "control treatment is not a defined treatment"
        findings.append(_block("missing_control", message, variant="undefined", control=control))
    elif counts[control] == 0:
        message = "control treatment is never allocated"
        defined = next(t for t in protocol.treatments if t.id == control)
        findings.append(
            _block(
                "missing_control",
                message,
                variant="unallocated",
                control=treatment_name(defined),
                control_id=control,
            )
        )
    return findings


def _check_replication(protocol: ResearchProtocol, counts: Counter[str]) -> list[Finding]:
    thin = [t for t in protocol.treatments if counts[t.id] < 2]
    if not thin:
        return []
    ids = [t.id for t in thin]
    message = f"treatments that run in fewer than two rounds: {ids}"
    names = [treatment_name(t) for t in thin]
    return [_block("no_replication", message, treatments=names, treatment_ids=ids)]


def _check_blocks(protocol: ResearchProtocol) -> list[Finding]:
    known = [t.id for t in protocol.treatments]
    findings = []
    for block in sorted({a.block for a in protocol.allocations}):
        counts = Counter(a.treatment_id for a in protocol.allocations if a.block == block)
        if len({counts[treatment] for treatment in known}) > 1:
            message = f"block {block} is not balanced"
            findings.append(_block("unbalanced_block", message, block=str(block)))
    return findings


def _check_time_confounding(protocol: ResearchProtocol) -> list[Finding]:
    per_round: dict[int, set[str]] = {}
    for allocation in protocol.allocations:
        per_round.setdefault(allocation.round, set()).add(allocation.treatment_id)
    if any(len(treatments) != 1 for treatments in per_round.values()):
        return []
    sequence = [next(iter(per_round[r])) for r in sorted(per_round)]
    runs = [key for key, _ in groupby(sequence)]
    if len(set(runs)) > 1 and len(runs) == len(set(runs)):
        message = "each treatment occupies one unbroken stretch of rounds"
        return [_block("confounded_with_time", message)]
    return []


def _seed_finding(message: str, variant: str) -> Finding:
    return _hint("seed_mismatch", message, variant=variant)


def _check_seed(protocol: ResearchProtocol) -> list[Finding]:
    ids = [t.id for t in protocol.treatments]
    units = list(dict.fromkeys(a.unit for a in protocol.allocations))
    if not ids or not units or len(set(ids)) != len(ids):
        return []
    seed = protocol.randomization_seed
    try:
        if len(units) == 1:
            expected = randomize_series(ids, protocol.blocks, seed, units[0])
        else:
            expected = randomize_tents(ids, units, protocol.rounds, seed)
    except ValueError:
        return [_seed_finding("allocations cannot be regenerated from the seed", "unreproducible")]
    last_round = max(a.round for a in expected)
    planned = {a for a in protocol.allocations if a.round <= last_round}  # skip make-up rounds
    if planned == set(expected):
        return []
    return [_seed_finding("allocations do not follow from the recorded seed", "differs")]


def check_experimental_design(
    protocol: ResearchProtocol, failed_rounds: Collection[int] = ()
) -> tuple[Finding, ...]:
    """Blocking findings for unusable designs; ``seed_mismatch`` is advisory only.

    Allocations of ``failed_rounds`` (made up in the same block) are ignored for the balance,
    replication and confounding checks; the seed is judged on the original allocations.
    """
    kept = tuple(a for a in protocol.allocations if a.round not in set(failed_rounds))
    effective = protocol.model_copy(update={"allocations": kept})
    counts = _replicate_counts(effective)
    return (
        *_check_membership(effective, counts),
        *_check_replication(effective, counts),
        *_check_blocks(effective),
        *_check_time_confounding(effective),
        *_check_seed(protocol),
    )


def estimate_sample_size(
    effect: float,
    sd: float,
    alpha: float = 0.05,
    power: float = 0.8,
    design: Literal["paired_block", "two_group"] = "paired_block",
) -> int:
    """Blocks needed to find ``effect`` with the report's sign-flip test. Side by side in tents,
    every round is one block.

    ``sd`` is always for one tent per treatment: for ``paired_block`` of the difference between
    two treatments in the same block, from block to block; for ``two_group`` of the value under
    the same treatment, from round to round. The report pairs the treatments within a block for
    both, so a ``two_group`` sd is first turned into that of a difference; values of one block
    that vary together only make the true one smaller.

    The count is the normal approximation with Guenther's small-sample correction
    ``+ z_(1-alpha/2)^2 / 2``, and never below the fewest blocks whose test can reach ``alpha``:
    2^(1-n) <= alpha. With exactly that many the test concludes only when every difference has the
    same sign, so they are enough when that is likely enough. Otherwise the approximation falls
    short by up to about one block while the count is small (``SMALL_COUNT``), and one is added.

    The stated power assumes nearly normal differences, independent blocks, a true ``sd`` and that
    every planned block is completed.

    The result is not divided by the tents per treatment. Tents of one treatment in one round share
    that round's batch, season and handling, and the report averages them into one value: the
    evidence is the number of rounds. More tents add power but never replace a round.
    """
    if effect <= 0 or sd <= 0:
        raise ValueError("effect and sd must be positive")
    if not 0 < alpha < 1 or not 0 < power < 1:
        raise ValueError("alpha and power must lie strictly between 0 and 1")
    sd_of_difference = sd * SD_OF_DIFFERENCE if design == "two_group" else sd
    normal = NormalDist()
    z_alpha = normal.inv_cdf(1 - alpha / 2)
    z_total = z_alpha + normal.inv_cdf(power)
    approximate = math.ceil((z_total * sd_of_difference / effect) ** 2 + z_alpha**2 / 2)
    fewest = max(MIN_SAMPLE_SIZE, math.ceil(1 + math.log2(1 / alpha) - 1e-9))
    blocks = max(fewest, approximate)
    if normal.cdf(effect / sd_of_difference) ** fewest >= power:
        return blocks
    return blocks + 1 if blocks <= SMALL_COUNT * fewest else blocks
