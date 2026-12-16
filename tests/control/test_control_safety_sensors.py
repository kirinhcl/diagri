"""Approving a safety configuration checks that each protection rule reads a sensor the device
reports, in the unit the device reports it in, as the run-sheet check does: a rule on another
name or unit never gets a reading it can use, so it would never act. A configuration stored
before this check still loads and still protects."""

import pytest

from growbridge.archive.models import STORED, FrozenCheck, SafetyConfig
from growbridge.control.device import SENSORS
from growbridge.ports import Denied
from growbridge.sim.fixtures import make_safety


def refused(call) -> Denied:
    with pytest.raises(Denied) as caught:
        call()
    return caught.value


def with_rule(**fields) -> SafetyConfig:
    """The fixture's overheat rule (``temp`` in ``C``) with ``fields`` changed."""
    rule = make_safety().rules[0]
    return make_safety(rules=(rule.model_copy(update=fields),))


def nothing_approved(rig) -> bool:
    stored = rig.db.query("SELECT COUNT(*) AS n FROM control_safety")[0]["n"]
    return stored == 0 and rig.service.safety() is None and rig.service.protection_right() is None


async def test_a_rule_on_a_sensor_the_device_lacks_is_refused_and_nothing_is_stored(rig):
    error = refused(lambda: rig.service.approve_safety(with_rule(sensor="temperature"), "alice"))

    assert (error.code, error.reason) == ("approval_invalid", "safety_unknown_sensors")
    assert error.params == {"sensors": ["temperature"]}
    assert nothing_approved(rig)


async def test_a_rule_in_another_unit_than_the_device_reports_is_refused(rig):
    error = refused(lambda: rig.service.approve_safety(with_rule(unit="F"), "alice"))

    assert (error.code, error.reason) == ("approval_invalid", "safety_unit_mismatch")
    assert error.params == {
        "rule": "overheat-light-off",
        "sensor": "temp",
        "device_unit": "C",
        "rule_unit": "F",
    }
    assert "overheat-light-off" in str(error) and "'F'" in str(error)
    assert nothing_approved(rig)


async def test_unknown_names_from_the_rules_and_the_frozen_thresholds_come_in_one_refusal(rig):
    rule = make_safety().rules[0]
    config = make_safety(
        rules=(
            rule.model_copy(update={"id": "a", "sensor": "soil"}),
            rule.model_copy(update={"id": "b", "sensor": "co2", "unit": "%"}),
            rule.model_copy(update={"id": "c", "sensor": "leaf"}),
        ),
        frozen=FrozenCheck(minutes={"rh": 30.0, "soil": 60.0}),
    )

    error = refused(lambda: rig.service.approve_safety(config, "alice"))

    assert error.reason == "safety_unknown_sensors"
    # each name once, sorted; rule b's unit is checked once every name is the device's
    assert error.params == {"sensors": ["leaf", "rh", "soil"]}
    assert nothing_approved(rig)


@pytest.mark.parametrize(("sensor", "unit"), sorted(SENSORS.items()))
async def test_a_rule_on_any_device_sensor_in_its_unit_is_approved(rig, sensor, unit):
    number = rig.service.approve_safety(with_rule(sensor=sensor, unit=unit), "alice")

    assert rig.service.safety().rules[0].sensor == sensor
    assert rig.service.protection_right() == number


async def test_a_stored_config_with_a_rule_the_device_cannot_read_still_loads_and_protects(
    rig, restart
):
    """Stored before the check: read back as stored, and a restart still issues its right."""
    stored = with_rule(sensor="temperature", unit="F")
    stored = SafetyConfig.model_validate(stored.model_dump(mode="json"), context=STORED)
    rig.service.ledger.save_safety(stored, rig.service.recovery_number(), "alice", 1.0)

    again = restart()
    await again.startup()

    assert again.safety() == stored
    assert again.protection_right() is not None
