"""A hand-control rig over the device-test rig: the same locks, access, idle care and tests."""

from device_test_support import make_rig

from growbridge.archive.models import LEVEL_RANGES, Channel
from growbridge.ports import Capabilities
from growbridge.workflow.hand_control import HandControl

# the production tent: O1 light power (switched with the light), O2 exhaust, O3 fan, O4 pump
CAPABILITIES = Capabilities(
    version="v",
    sensors={},
    level_ranges=dict(LEVEL_RANGES),
    outlets={Channel.LIGHT: 1, Channel.EXHAUST: 2, Channel.FAN: 3, Channel.PUMP: 4},
    light_power_outlet=1,
)


def make_hand_rig(world):
    rig = make_rig(world)
    world.control.capabilities = lambda: CAPABILITIES
    people = rig.people
    hand = HandControl(
        world.db,
        world.clock,
        world.control,
        people.locks,
        people.access,
        world.svc.store,
        rig.idle,
    )
    hand.tests = rig.tests
    rig.hand = hand
    return rig
