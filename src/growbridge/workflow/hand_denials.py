"""The refusals of devices by hand (design 2026-12-07), each with its registered reason and params.

One function per reason, so the reason stays a literal at the ``Denied(...)`` call (the AST test
in tests/workbench/test_denial_codes.py reads it there). The caller raises what these return.
"""

from growbridge.ports import Denied


def not_local(greenhouse_id: str) -> Denied:
    return Denied(
        "state",
        f"this installation does not drive the device of greenhouse {greenhouse_id}",
        reason="devices_not_local",
        params={"greenhouse_id": greenhouse_id},
    )


def stage_running(greenhouse_id: str, stage_id: str) -> Denied:
    return Denied(
        "state",
        f"stage {stage_id} runs greenhouse {greenhouse_id}: take it over by hand on its page",
        reason="devices_stage_running",
        params={"greenhouse_id": greenhouse_id, "stage_id": stage_id},
    )


def not_idle(greenhouse_id: str) -> Denied:
    return Denied(
        "state",
        f"greenhouse {greenhouse_id} has a round that is not released",
        reason="devices_not_idle",
        params={"greenhouse_id": greenhouse_id},
    )


def not_taken(greenhouse_id: str) -> Denied:
    return Denied(
        "state",
        f"you have not taken the devices of greenhouse {greenhouse_id} by hand",
        reason="hand_not_taken",
        params={"greenhouse_id": greenhouse_id},
    )


def taken(greenhouse_id: str) -> Denied:
    return Denied(
        "state",
        f"someone else has the devices of greenhouse {greenhouse_id} by hand",
        reason="hand_taken",
        params={"greenhouse_id": greenhouse_id},
    )


def protected(greenhouse_id: str, channel: str) -> Denied:
    return Denied(
        "state",
        f"a protection rule holds {channel} on greenhouse {greenhouse_id}",
        reason="devices_protected",
        params={"greenhouse_id": greenhouse_id, "channel": channel},
    )


def hand_open(greenhouse_id: str) -> Denied:
    return Denied(
        "state",
        f"the devices of greenhouse {greenhouse_id} are controlled by hand: hand them back first",
        reason="hand_open",
        params={"greenhouse_id": greenhouse_id},
    )
