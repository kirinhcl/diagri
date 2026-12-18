from pathlib import Path

from growbridge.control.service import ControlService

SERVICE = Path(__file__).resolve().parents[2] / "src" / "growbridge" / "control" / "service.py"


def test_control_service_stays_within_800_lines():
    assert len(SERVICE.read_text().splitlines()) <= 800


def test_the_request_checks_are_still_methods_of_the_control_service():
    for name in (
        "_check_irrigation",
        "_check_cooldown",
        "_known",
        "_authorize",
        "_check_minimum",
        "_check_gate_state",
        "_check_link",
        "_recheck",
    ):
        assert callable(getattr(ControlService, name))
