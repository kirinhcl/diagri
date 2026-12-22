"""The checks before an analysis read frozen measurements whole, whatever characters they hold."""

import pytest
from vocab_support import TEST_CATALOG

from growbridge.archive import snapshot as snapshots
from growbridge.archive.models import ManualMeasurement
from growbridge.ports import Denied
from growbridge.research.holdout import HoldoutRegistry, refuse_holdout_rows
from growbridge.research.preregistration import require_measurements_after
from growbridge.sim.clock import START

LINE_BREAKING = ["\u2028", "\u2029", "\u0085"]


@pytest.fixture(params=LINE_BREAKING, ids=ascii)
def measurements(request, archive, clock):
    """The frozen measurements file of two records whose text holds the character."""
    for ident, batch in (("m1", "b1"), ("m2", "b3")):
        archive.add_measurement(
            ManualMeasurement(
                id=ident,
                experiment_id="exp-1",
                batch=batch,
                plant_id="p1",
                layout_version="v1",
                measured_at=START + 1,
                position=f"top{request.param}shelf",
                method="scale",
                metric="yield_g",
                value=1.0,
                unit="g",
                operator="op-1",
            )
        )
    frozen = snapshots.freeze(archive, "exp-1", clock, START, START + 10, 1, 2)
    path = archive.root / "snapshots" / frozen.id / "measurements.jsonl"
    assert request.param in path.read_text(encoding="utf-8")
    return path


def _registry(db, clock, held: str) -> HoldoutRegistry:
    registry = HoldoutRegistry(db, clock, catalog=TEST_CATALOG)
    registry.register("project-1", "hold-1", (held,), ("yield_g",), ("dev-1", "dev-2"))
    return registry


def test_the_holdout_check_passes_rows_of_other_batches(measurements, db, clock):
    refuse_holdout_rows(_registry(db, clock, "b9"), "project-1", "snap-1", measurements)


def test_the_holdout_check_still_refuses_a_held_out_row(measurements, db, clock):
    with pytest.raises(Denied) as caught:
        refuse_holdout_rows(_registry(db, clock, "b3"), "project-1", "snap-1", measurements)

    assert caught.value.reason == "holdout_rows"


def test_the_preregistration_check_sees_every_measurement(measurements):
    asked = []

    def recorded_at(ids):
        asked.extend(ids)
        return dict.fromkeys(ids, 200.0)

    require_measurements_after(100.0, "snap-1", measurements, recorded_at)

    assert asked == ["m1", "m2"]
