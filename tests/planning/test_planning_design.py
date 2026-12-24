import math
import random
from collections import Counter
from statistics import NormalDist

import pytest

from growbridge.archive.models import Allocation, Treatment
from growbridge.planning.design import (
    check_experimental_design,
    estimate_sample_size,
    make_up_allocation,
    randomize_series,
    randomize_tents,
)
from growbridge.research.stats import paired_block_estimate
from growbridge.sim.fixtures import make_protocol

TREATMENTS = ("control", "high", "mid")


def alloc(round_, block, treatment, unit="tent-1"):
    return Allocation(round=round_, block=block, unit=unit, treatment_id=treatment)


def protocol_with(allocations, **fields):
    rounds = len({a.round for a in allocations})
    blocks = len({a.block for a in allocations})
    return make_protocol(allocations=tuple(allocations), rounds=rounds, blocks=blocks, **fields)


def codes(findings, *, blocking=None):
    return [f.code for f in findings if blocking is None or f.blocking is blocking]


def paired_n(effect, sd, alpha=0.05, power=0.8):
    z = NormalDist().inv_cdf
    return ((z(1 - alpha / 2) + z(power)) * sd / effect) ** 2


# --- randomize_series ---------------------------------------------------------------------------


def test_series_each_block_has_each_treatment_once():
    result = randomize_series(TREATMENTS, blocks=4, seed=1)
    assert len(result) == 12
    for block in range(1, 5):
        in_block = [a.treatment_id for a in result if a.block == block]
        assert sorted(in_block) == sorted(TREATMENTS)


def test_series_rounds_are_consecutive_and_unit_is_set():
    result = randomize_series(TREATMENTS, blocks=2, seed=1, unit="tent-9")
    assert [a.round for a in result] == [1, 2, 3, 4, 5, 6]
    assert {a.unit for a in result} == {"tent-9"}
    assert [a.block for a in result] == [1, 1, 1, 2, 2, 2]


def test_series_same_seed_same_result_different_seed_differs():
    first = randomize_series(TREATMENTS, blocks=6, seed=42)
    assert first == randomize_series(TREATMENTS, blocks=6, seed=42)
    assert first != randomize_series(TREATMENTS, blocks=6, seed=43)


def test_series_does_not_depend_on_global_random_state():
    random.seed(1)
    first = randomize_series(TREATMENTS, blocks=3, seed=7)
    random.seed(999)
    assert first == randomize_series(TREATMENTS, blocks=3, seed=7)


@pytest.mark.parametrize("treatments,blocks", [((), 2), (("a", "a"), 2), (("a", "b"), 0)])
def test_series_rejects_bad_arguments(treatments, blocks):
    with pytest.raises(ValueError):
        randomize_series(treatments, blocks=blocks, seed=1)


# --- randomize_tents ----------------------------------------------------------------------------


def test_tents_each_round_assigns_every_treatment_to_distinct_tents():
    units = ("tent-1", "tent-2", "tent-3")
    result = randomize_tents(TREATMENTS, units, rounds=5, seed=3)
    assert len(result) == 15
    for round_ in range(1, 6):
        in_round = [a for a in result if a.round == round_]
        assert sorted(a.treatment_id for a in in_round) == sorted(TREATMENTS)
        assert sorted(a.unit for a in in_round) == sorted(units)
        assert {a.block for a in in_round} == {round_}


def test_tents_are_reproducible_and_vary_by_seed():
    units = ("tent-1", "tent-2")
    first = randomize_tents(("a", "b"), units, rounds=8, seed=5)
    assert first == randomize_tents(("a", "b"), units, rounds=8, seed=5)
    assert first != randomize_tents(("a", "b"), units, rounds=8, seed=6)


def test_tents_more_tents_than_treatments_stays_balanced():
    units = ("t1", "t2", "t3", "t4")
    result = randomize_tents(("a", "b"), units, rounds=2, seed=1)
    for round_ in (1, 2):
        counts = Counter(a.treatment_id for a in result if a.round == round_)
        assert counts == {"a": 2, "b": 2}


@pytest.mark.parametrize("units", [(), ("t1", "t2", "t3")])
def test_tents_reject_units_that_cannot_balance(units):
    with pytest.raises(ValueError):
        randomize_tents(("a", "b"), units, rounds=2, seed=1)


# --- make_up_allocation -------------------------------------------------------------------------


def test_make_up_repeats_same_block_treatment_with_new_round():
    result = make_up_allocation(make_protocol(), failed_round=2)
    assert result == Allocation(round=5, block=1, unit="tent-1", treatment_id="control")


def test_make_up_numbers_after_existing_make_ups():
    protocol = make_protocol()
    extra = protocol.allocations + (make_up_allocation(protocol, 1),)
    protocol = protocol.model_copy(update={"allocations": extra})
    assert make_up_allocation(protocol, 3).round == 6


def test_make_up_leaves_protocol_untouched_and_rejects_unknown_round():
    protocol = make_protocol()
    before = protocol.digest()
    make_up_allocation(protocol, 1)
    assert protocol.digest() == before
    with pytest.raises(ValueError):
        make_up_allocation(protocol, 99)


# --- check_experimental_design ------------------------------------------------------------------


def test_fixture_protocol_has_no_blocking_findings():
    assert codes(check_experimental_design(make_protocol()), blocking=True) == []


def test_generated_allocations_pass_and_match_seed():
    allocations = randomize_series(("control", "high"), blocks=3, seed=11)
    findings = check_experimental_design(protocol_with(allocations, randomization_seed=11))
    assert codes(findings) == []


def test_all_rounds_same_treatment_is_no_replication():
    allocations = [alloc(i, 1 + (i - 1) // 2, "high") for i in range(1, 5)]
    findings = check_experimental_design(protocol_with(allocations))
    assert "no_replication" in codes(findings, blocking=True)


def test_single_run_per_treatment_is_no_replication():
    allocations = [alloc(1, 1, "control"), alloc(2, 1, "high")]
    assert "no_replication" in codes(check_experimental_design(protocol_with(allocations)))


def test_all_of_a_then_all_of_b_is_confounded_with_time():
    allocations = [
        alloc(1, 1, "control"),
        alloc(2, 1, "control"),
        alloc(3, 2, "high"),
        alloc(4, 2, "high"),
    ]
    findings = check_experimental_design(protocol_with(allocations))
    assert "confounded_with_time" in codes(findings, blocking=True)


def test_alternating_order_is_not_confounded():
    allocations = [
        alloc(1, 1, "control"),
        alloc(2, 1, "high"),
        alloc(3, 2, "control"),
        alloc(4, 2, "high"),
    ]
    findings = check_experimental_design(protocol_with(allocations))
    assert "confounded_with_time" not in codes(findings)


def test_parallel_tents_in_same_round_are_not_confounded_with_time():
    allocations = randomize_tents(("control", "high"), ("t1", "t2"), rounds=3, seed=2)
    findings = check_experimental_design(protocol_with(allocations))
    assert codes(findings, blocking=True) == []


def test_block_missing_a_treatment_is_unbalanced():
    allocations = [
        alloc(1, 1, "control"),
        alloc(2, 1, "control"),
        alloc(3, 2, "high"),
        alloc(4, 2, "control"),
        alloc(5, 3, "high"),
        alloc(6, 3, "control"),
        alloc(7, 4, "control"),
        alloc(8, 4, "high"),
    ]
    findings = check_experimental_design(protocol_with(allocations))
    unbalanced = [f for f in findings if f.code == "unbalanced_block"]
    assert unbalanced
    assert unbalanced[0].blocking
    assert "block 1" in unbalanced[0].message


def test_unknown_treatment_in_allocation_blocks():
    allocations = [*make_protocol().allocations, alloc(5, 3, "ghost")]
    findings = check_experimental_design(protocol_with(allocations))
    assert "unknown_treatment" in codes(findings, blocking=True)


def test_control_not_among_treatments_is_missing_control():
    protocol = make_protocol(control_treatment_id="placebo")
    assert "missing_control" in codes(check_experimental_design(protocol), blocking=True)


def test_control_never_allocated_is_missing_control():
    treatments = (*make_protocol().treatments, Treatment(id="extra", name="x"))
    protocol = make_protocol(treatments=treatments, control_treatment_id="extra")
    assert "missing_control" in codes(check_experimental_design(protocol), blocking=True)


def test_seed_mismatch_is_reported_when_allocations_do_not_follow_the_seed():
    allocations = randomize_series(("control", "high"), blocks=12, seed=11)
    findings = check_experimental_design(protocol_with(allocations, randomization_seed=12))
    assert codes(findings).count("seed_mismatch") == 1


def test_seed_check_ignores_make_up_rounds():
    base = protocol_with(
        randomize_series(("control", "high"), blocks=3, seed=11), randomization_seed=11
    )
    extra = (*base.allocations, make_up_allocation(base, 2))
    protocol = base.model_copy(update={"allocations": extra})
    assert "seed_mismatch" not in codes(check_experimental_design(protocol))


# --- estimate_sample_size -----------------------------------------------------------------------


def test_sample_size_paired_adds_small_sample_correction():
    z = NormalDist().inv_cdf(0.975)
    expected = math.ceil(paired_n(0.5, 1.0) + z**2 / 2)
    assert estimate_sample_size(effect=0.5, sd=1.0) == expected == 34


@pytest.mark.parametrize("design", ["paired_block", "two_group"])
def test_sample_size_never_falls_below_what_the_test_needs_to_conclude(design):
    assert estimate_sample_size(100.0, 0.1, design=design) == 6
    assert estimate_sample_size(100.0, 0.1, alpha=0.01, design=design) == 8


@pytest.mark.parametrize("effect", [0.5, 1.5, 100.0])
def test_two_groups_are_counted_as_pairs_with_the_sd_of_a_difference(effect):
    two_group = estimate_sample_size(effect, 1.0, design="two_group")
    assert two_group == estimate_sample_size(effect, math.sqrt(2), design="paired_block")


@pytest.mark.parametrize(
    ("design", "effect", "sd", "blocks"),
    [
        ("paired_block", 0.15, 0.05, 6),  # the least that can conclude
        ("paired_block", 1.9, 1.0, 6),
        ("paired_block", 1.7, 1.0, 7),
        ("paired_block", 1.4, 1.0, 7),
        ("paired_block", 1.3, 1.0, 8),
        ("paired_block", 1.2, 1.0, 9),
        ("paired_block", 1.0, 1.0, 11),
        ("paired_block", 0.9, 1.0, 13),
        ("paired_block", 0.8, 1.0, 15),
        ("paired_block", 0.5, 1.0, 34),
        ("paired_block", 1.0, 4.9, 191),
        ("paired_block", 1.0, 5.1, 207),
        ("two_group", 100.0, 0.1, 6),
        ("two_group", 2.0, 1.0, 7),
        ("two_group", 1.5, 1.0, 10),
        ("two_group", 1.0, 1.0, 18),
        ("two_group", 0.5, 1.0, 65),
        ("two_group", 0.4, 1.0, 101),
    ],
)
def test_sample_size_worked_examples(design, effect, sd, blocks):
    assert estimate_sample_size(effect, sd, design=design) == blocks


@pytest.mark.parametrize(
    ("alpha", "power", "effect", "blocks"),
    [
        (0.01, 0.8, 1.9, 9),
        (0.01, 0.8, 1.95, 8),
        (0.05, 0.9, 2.1, 7),
        (0.05, 0.9, 2.2, 6),
        (0.1, 0.8, 1.7, 6),
        (0.1, 0.8, 1.75, 5),
    ],
)
def test_sample_size_worked_examples_at_other_levels(alpha, power, effect, blocks):
    assert estimate_sample_size(effect, 1.0, alpha=alpha, power=power) == blocks


def _former_size(effect, sd, alpha, power, design):
    """The count before the correction near the minimum."""
    n = paired_n(effect, sd, alpha, power)
    if design == "two_group":
        return max(2, math.ceil(2 * n))
    n += NormalDist().inv_cdf(1 - alpha / 2) ** 2 / 2
    return max(_fewest_blocks(alpha), math.ceil(n))


def _fewest_blocks(alpha):
    """The fewest blocks whose smallest possible p-value, 2 / 2^n, is not above ``alpha``."""
    return next(n for n in range(2, 60) if 2 / 2**n <= alpha)


@pytest.mark.parametrize("design", ["paired_block", "two_group"])
@pytest.mark.parametrize("alpha", [0.3, 0.2, 0.1, 0.05, 0.02, 0.01, 0.005, 0.001])
@pytest.mark.parametrize("power", [0.05, 0.5, 0.8, 0.9, 0.99])
def test_sample_size_is_never_below_the_former_count_and_falls_with_the_effect(
    design, alpha, power
):
    effects = [0.1 + 0.0137 * step for step in range(285)]  # up to 4 sd, off the exact boundaries
    sizes = [estimate_sample_size(e, 1.0, alpha, power, design) for e in effects]
    assert sizes == sorted(sizes, reverse=True)
    assert min(sizes) >= _fewest_blocks(alpha)
    for effect, size in zip(effects, sizes, strict=True):
        assert size >= _former_size(effect, 1.0, alpha, power, design)


def test_sample_size_monotone_in_effect_and_sd():
    sizes = [estimate_sample_size(e, 1.0) for e in (0.2, 0.4, 0.8, 1.6, 3.2)]
    assert sizes == sorted(sizes, reverse=True)
    sizes = [estimate_sample_size(1.0, s) for s in (0.1, 0.3, 0.6, 1.0, 2.0)]
    assert sizes == sorted(sizes)


def test_sample_size_monotonic_in_inputs():
    base = estimate_sample_size(0.5, 1.0)
    assert estimate_sample_size(0.5, 2.0) > base
    assert estimate_sample_size(0.5, 1.0, power=0.9) > base
    assert estimate_sample_size(1.0, 1.0) < base
    assert estimate_sample_size(0.5, 1.0, alpha=0.01) > base


@pytest.mark.parametrize(
    "kwargs",
    [
        {"effect": 0, "sd": 1},
        {"effect": -1, "sd": 1},
        {"effect": 1, "sd": 0},
        {"effect": 1, "sd": 1, "alpha": 0},
        {"effect": 1, "sd": 1, "alpha": 1},
        {"effect": 1, "sd": 1, "power": 1},
        {"effect": 1, "sd": 1, "power": 0},
    ],
)
def test_sample_size_rejects_invalid_inputs(kwargs):
    with pytest.raises(ValueError):
        estimate_sample_size(**kwargs)


# --- the power of the counted blocks in the report's own test -------------------------------------


def _p_value(differences):
    values = {(block, "low"): 0.0 for block in range(len(differences))}
    values |= {(block, "high"): value for block, value in enumerate(differences)}
    return paired_block_estimate(values, "low", "high").p_value


def test_four_blocks_can_never_reach_five_percent():
    assert _p_value([1.0] * 4) == 0.125


def test_six_blocks_conclude_only_when_every_difference_has_the_same_sign():
    assert _p_value([0.1, 1.0, 1.1, 1.2, 1.3, 1.4]) == 0.03125
    assert _p_value([-0.1, 1.0, 1.1, 1.2, 1.3, 1.4]) == 0.0625


def test_six_blocks_are_given_only_when_that_is_likely_enough():
    same_sign = NormalDist().cdf
    assert same_sign(1.8) ** 6 >= 0.8 and estimate_sample_size(1.8, 1.0) == 6
    assert same_sign(1.79) ** 6 < 0.8 and estimate_sample_size(1.79, 1.0) == 7


def _simulated_power(rounds, tents, shared, effect=1.2, runs=600, sd=1.0):
    """How often the report's own test finds ``effect`` when one tent against one tent differs
    with ``sd`` between rounds. ``shared`` is the part of that variance all tents of a treatment
    share in a round, which averaging over ``tents`` cannot remove."""
    rng = random.Random(20261224)
    shared_sd, tent_sd = sd * math.sqrt(shared / 2), sd * math.sqrt((1 - shared) / 2)

    def cell(mean):
        in_round = rng.gauss(mean, shared_sd)
        return sum(rng.gauss(in_round, tent_sd) for _ in range(tents)) / tents

    found = 0
    for _ in range(runs):
        values = {}
        for block in range(rounds):
            values[(block, "low")] = cell(0.0)
            values[(block, "high")] = cell(effect)
        found += paired_block_estimate(values, "low", "high").p_value < 0.05
    return found / runs


@pytest.mark.parametrize("shared", [0.0, 0.5, 1.0])
@pytest.mark.parametrize("tents", [1, 2, 4])
def test_counted_rounds_keep_their_power_however_many_tents(tents, shared):
    rounds = estimate_sample_size(1.2, 1.0)
    assert rounds == 9
    assert _simulated_power(rounds, tents, shared) >= 0.8


@pytest.mark.parametrize(
    ("design", "effect", "sd_of_difference"),
    [
        ("paired_block", 1.15, 1.0),
        ("paired_block", 1.25, 1.0),
        ("paired_block", 1.39, 1.0),
        ("paired_block", 1.5, 1.0),
        ("paired_block", 1.7, 1.0),
        ("two_group", 1.5, math.sqrt(2)),  # the two treatments vary independently with sd 1
        ("two_group", 2.0, math.sqrt(2)),
    ],
)
def test_counted_blocks_reach_the_stated_power_near_the_minimum(design, effect, sd_of_difference):
    blocks = estimate_sample_size(effect, 1.0, design=design)
    power = _simulated_power(blocks, 1, 1.0, effect=effect, runs=3000, sd=sd_of_difference)
    assert power >= 0.8


# --- failed rounds ------------------------------------------------------------------------------


def _with_make_up():
    base = make_protocol()
    extra = (*base.allocations, make_up_allocation(base, 2))
    return base.model_copy(update={"allocations": extra, "rounds": 5})


def test_make_up_without_declaring_failed_round_is_unbalanced():
    assert "unbalanced_block" in codes(check_experimental_design(_with_make_up()), blocking=True)


def test_make_up_with_failed_round_declared_has_no_blocking_finding():
    findings = check_experimental_design(_with_make_up(), failed_rounds=[2])
    assert codes(findings, blocking=True) == []
    assert "seed_mismatch" not in codes(findings)


def test_failed_round_is_ignored_for_replication():
    allocations = [alloc(1, 1, "control"), alloc(2, 1, "high"), alloc(3, 1, "high")]
    findings = check_experimental_design(protocol_with(allocations), failed_rounds={3})
    assert "no_replication" in codes(findings)
