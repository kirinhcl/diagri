"""The tick step ``rights``: compares the valid write rights with the ones the workflow names.

An operation hands old rights back, grants new ones and then saves their numbers: separate writes
in two databases. One that fails in between (a locked control ledger, a cancelled request) can
leave a valid right nobody names, which refuses later starts, or a stage that names a dead right
and so writes nothing. This step takes the first back and moves the second to a state a person
sees. It only compares while ``ControlPort.rights_at_rest`` says that no operation is on its way,
never grants a right and never touches the protection right. Whatever cannot be read raises:
unreadable is not unnamed.
"""

from typing import Any

from growbridge.ports import Denied
from growbridge.workflow.store import held

UNNAMED = "no one holds this right"


class SettleRights:
    def __init__(self) -> None:
        self._seen: dict[str, int] = {}  # stage id -> its revision when last seen with a dead right

    async def step(self, flow: Any) -> None:
        """``flow`` is the ``WorkflowService``."""
        await self._lost(flow)
        await _unnamed(flow)

    async def _lost(self, flow: Any) -> None:
        """A stage that names a dead right on two ticks in a row, unchanged. The tick between is
        for the executor: it reports an event again whose save failed after the hand-over (an
        outage's pause), and that reason lets the stage resume by itself."""
        before, self._seen = self._seen, {}
        rights = flow.control.rights_at_rest()
        if rights is None:
            return
        valid = {right.number for right in rights}
        for stage in flow.store.stages_naming_rights():
            named = held(stage.right_number, stage.care_right, stage.manual_right)
            lost = [number for number in named if number not in valid]
            if not lost:
                continue
            self._seen[stage.stage_id] = stage.rev
            if before.get(stage.stage_id) == stage.rev:
                await flow.give_up_lost_rights(stage, lost)  # awaits nothing, so still at rest


async def _unnamed(flow: Any) -> None:
    """Hand back each valid right nobody names. A right's number is never used again, so nobody
    names it later either; but another operation may start during a hand-over, so the rights are
    looked at again before each. A locked ledger leaves the rest to a later tick."""
    tried: set[int] = set()
    while rights := flow.control.rights_at_rest():
        named = _named(flow) | tried
        number = next((right.number for right in rights if right.number not in named), None)
        if number is None:
            return
        tried.add(number)
        try:
            await flow.control.handover(number, UNNAMED)
        except Denied as error:
            if error.reason != "ledger_locked":
                raise
            return


def _named(flow: Any) -> set[int]:
    """Every right somebody holds: the stages, idle care, the open hand sessions and the device
    tests this process is running."""
    named: set[int] = set()
    for stage in flow.store.stages_naming_rights():
        named.update(held(stage.right_number, stage.care_right, stage.manual_right))
    if flow.idle_care is not None:
        named.update(held(flow.idle_care.right))
    for holder in (flow.hand_control, flow.device_tests):
        if holder is not None:
            named.update(holder.rights_in_use())
    return named
