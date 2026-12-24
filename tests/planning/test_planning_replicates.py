"""A replicate is a round in which the treatment ran: the tents of one round share its batch,
season and handling, so more tents in it never add a replicate."""

import pytest
from vocab_support import TEST_CATALOG

from growbridge.archive.models import Allocation, ManualMeasurement, ResearchProtocol
from growbridge.guide.compose import review
from growbridge.guide.draft import Chosen, carried_answers
from growbridge.planning.design import (
    check_experimental_design,
    make_up_allocation,
    randomize_series,
    randomize_tents,
)
from growbridge.research.stats import unit_table
from growbridge.sim.fixtures import make_protocol

PAIR = ("control", "high")
FOUR_TENTS = ("t1", "t2", "t3", "t4")
SEED = 7
ENDPOINT = "canopy_area_growth"


def protocol_with(allocations: tuple[Allocation, ...]) -> ResearchProtocol:
    return make_protocol(
        allocations=allocations,
        rounds=len({a.round for a in allocations}),
        blocks=len({a.block for a in allocations}),
        randomization_seed=SEED,
    )


def side_by_side(rounds: int, units: tuple[str, ...] = FOUR_TENTS) -> ResearchProtocol:
    return protocol_with(randomize_tents(PAIR, units, rounds, SEED))


def thin(protocol: ResearchProtocol, failed_rounds: tuple[int, ...] = ()) -> list[str]:
    """The treatments the check finds without replication."""
    findings = check_experimental_design(protocol, failed_rounds)
    return [t for f in findings if f.code == "no_replication" for t in f.params["treatment_ids"]]


def measurement(round_number: int) -> ManualMeasurement:
    return ManualMeasurement(
        id=f"m{round_number}",
        experiment_id=f"e{round_number}",
        batch="batch-1",
        plant_id="p1",
        layout_version="v1",
        measured_at=1.0,
        position="tent-1",
        method="ruler",
        metric=ENDPOINT,
        value=1.0,
        unit="cm2",
        operator="op-1",
    )


@pytest.mark.parametrize("tents", [2, 4, 8])
def test_one_round_is_one_replicate_however_many_tents(tents):
    units = tuple(f"t{i}" for i in range(tents))
    assert thin(side_by_side(1, units)) == ["control", "high"]


def test_the_finding_blocks_and_speaks_of_rounds():
    (found,) = check_experimental_design(side_by_side(1))
    assert (found.code, found.blocking) == ("no_replication", True)
    assert found.message == "treatments that run in fewer than two rounds: ['control', 'high']"


@pytest.mark.parametrize("units", [("t1", "t2"), FOUR_TENTS])
def test_a_pilot_of_two_rounds_side_by_side_passes(units):
    assert check_experimental_design(side_by_side(2, units)) == ()


def test_a_failed_round_leaves_one_replicate_whatever_its_tents():
    assert thin(side_by_side(2), failed_rounds=(2,)) == ["control", "high"]


def test_only_the_treatment_that_ran_in_one_round_is_named():
    allocations = (
        Allocation(round=1, block=1, unit="t1", treatment_id="control"),
        Allocation(round=1, block=1, unit="t2", treatment_id="high"),
        Allocation(round=1, block=1, unit="t3", treatment_id="high"),
        Allocation(round=2, block=2, unit="t1", treatment_id="control"),
    )
    assert thin(protocol_with(allocations)) == ["high"]


@pytest.mark.parametrize("blocks", [1, 2, 3])
def test_a_one_tent_series_has_a_replicate_per_block(blocks):
    """There each round holds one treatment, and the analysis pairs one round of each treatment
    per block: rounds per treatment, blocks and pairs are the same number."""
    protocol = protocol_with(randomize_series(PAIR, blocks, SEED))
    rounds = range(1, protocol.rounds + 1)
    table = unit_table(
        [measurement(r) for r in rounds],
        protocol.allocations,
        ENDPOINT,
        {f"e{r}": r for r in rounds},
        catalog=TEST_CATALOG,
    )
    for treatment in PAIR:
        ran = {a.round for a in protocol.allocations if a.treatment_id == treatment}
        paired = {block for block, name in table.values if name == treatment}
        assert len(ran) == len(paired) == blocks
    assert thin(protocol) == ([] if blocks >= 2 else ["control", "high"])


def test_a_made_up_round_of_a_series_replaces_the_failed_one():
    base = make_protocol()
    made_up = (*base.allocations, make_up_allocation(base, 2))
    protocol = base.model_copy(update={"allocations": made_up, "rounds": 5})
    assert thin(protocol, failed_rounds=(2,)) == []
    assert thin(protocol, failed_rounds=(2, 5)) == ["control"]


@pytest.mark.parametrize("rounds,ready", [(1, False), (2, True)])
def test_the_guided_setup_offers_to_save_only_a_replicated_design(rounds, ready):
    protocol = side_by_side(rounds)
    answers = {
        step: Chosen(step=step, answer=answer, source="carried", option_ids=(), seq=seq)
        for seq, (step, answer) in enumerate(carried_answers(protocol).items(), start=1)
    }
    found = review(
        answers,
        project_id=protocol.project_id,
        protocol_id=protocol.id,
        version=2,
        seed=SEED,
        catalog=TEST_CATALOG,
        declared_before=frozenset(),
    )
    assert found.problems == ()
    assert [f.code for f in found.design] == ([] if ready else ["no_replication"])
    assert found.ready is ready
