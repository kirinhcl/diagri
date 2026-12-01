"""The light, its outlets and the PPFD of stored samples, read for the light-dark check."""

import pytest

from growbridge.archive.models import SampleRecord

LIT = {"light": {"on": 1, "level": 50}, "outlet": {"O1": {"on": 1}}, "sensor": {"ppfd": 0}}


def sample(id, at, data, experiment_id="e1"):
    return SampleRecord(
        id=id,
        experiment_id=experiment_id,
        stage_id=None,
        device_id="d",
        captured_at=at,
        received_at=at,
        clock_synced=True,
        data=data,
    )


def test_light_points_carry_the_light_outlet_and_ppfd_in_time_order(archive):
    archive.append_sample(sample("s2", 20.0, LIT, experiment_id=None))
    archive.append_sample(sample("s1", 10.0, LIT))
    archive.append_sample(sample("s0", 1.0, LIT))

    points = archive.light_points(5.0)

    assert [at for at, _ in points] == [10.0, 20.0]
    assert points[0][1] == {
        "light": {"on": 1, "level": 50},
        "outlet": {"O1": {"on": 1}},
        "ppfd": 0,
    }


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({}, {"light": None, "outlet": None, "ppfd": None}),
        (
            {"light": "x", "outlet": [1], "sensor": {"ppfd": "0"}},
            {"light": None, "outlet": None, "ppfd": None},
        ),
        ({"sensor": {"ppfd": True}}, {"light": None, "outlet": None, "ppfd": None}),
        ({"sensor": "x"}, {"light": None, "outlet": None, "ppfd": None}),
        ({"sensor": {"ppfd": 271.5}}, {"light": None, "outlet": None, "ppfd": 271.5}),
    ],
)
def test_light_points_leave_out_values_of_the_wrong_shape(archive, data, expected):
    archive.append_sample(sample("a", 10.0, data))

    assert archive.light_points(0.0) == ((10.0, expected),)
