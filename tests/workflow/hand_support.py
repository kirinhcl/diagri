"""A hand-control rig over the device-test rig: the same locks, access, idle care and tests."""

from device_test_support import make_rig

from growbridge.workflow.hand_control import HandControl


def make_hand_rig(world):
    rig = make_rig(world)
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
