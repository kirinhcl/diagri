"""Orders that go on when their request is cancelled.

A service stop cancels the requests still open after their drain time. A pause, stop or takeover
lost that way would let the stage go on by itself after the restart, and an on-site check would
have cleared the interlock without its record. Not for an order that gives a stage's writing back
to the system (start, resume, hand-back): that one is cut off with its request.

The stop does not wait for the order itself, but it does wait for a call to the edge the order has
under way: closing the link needs the lock that call holds. So an order does its edge calls, which
it can do without, through ``at_edge``: they end as soon as the request is gone, and the order goes
on to be saved. What it may still wait for then is the receipt of an action already on its way,
which holds no such lock and ends with the link.

A write by hand and a device test do not use ``at_edge``: a write, its read-back and the restore
after a test are never cut short because the request is gone. The stop waits for a write under way
within the shutdown hook's time (``runtime_auto.SHUTDOWN_HOOK_SECONDS``). One call to an edge that
does not answer can take twice ``remote_ble.RPC_SECONDS``, but the stop does not wait that long: it
cuts the link off (``Bridge.close_within``), and the result of the write stays unknown.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, Generic, TypeVar

from growbridge.workflow.recovery import EdgeStep

log = logging.getLogger(__name__)
Answer = TypeVar("Answer")


class _Order(Generic[Answer]):
    def __init__(self, give: Callable[[EdgeStep], Coroutine[Any, Any, Answer]]):
        self._gone = False  # the request was cancelled
        self._waits = False  # the order is in an edge step
        self.task = asyncio.ensure_future(give(self._at_edge))

    def request_gone(self) -> None:
        self._gone = True
        if self._waits:
            self.task.cancel()

    async def _at_edge(self, step: Awaitable[Any]) -> None:
        """Await ``step``; once the request is gone it ends at its next wait, and the order goes
        on. What the step does before its first wait is always done."""
        if self._gone:
            self.task.cancel()  # takes effect at the first wait
        self._waits = True
        try:
            await step
            if self._gone:
                await asyncio.sleep(0)  # the step never waited: the cancel ends here, not later
        except asyncio.CancelledError:
            if not self._gone or self.task.cancelling() > 1:
                raise  # not only ours: the event loop ends
        finally:
            self._waits = False
        if self._gone:
            self.task.uncancel()


async def kept(give: Callable[[EdgeStep], Coroutine[Any, Any, Answer]], name: str) -> Answer:
    """The answer of the order ``give`` returns, which goes on when its request is cancelled.
    ``give`` gets the function the order does its edge steps through."""
    order = _Order(give)
    try:
        await asyncio.wait({order.task})  # not shield: before 3.14 it drops a later error unsaid
    except asyncio.CancelledError:
        order.request_gone()
        order.task.add_done_callback(lambda done: _log_unheard(done, name))
        raise
    return order.task.result()


def _log_unheard(done: "asyncio.Task[Any]", name: str) -> None:
    if done.cancelled():
        log.error("the %s whose request was cancelled was cut off before it ended", name)
    elif error := done.exception():
        log.error("the %s whose request was cancelled then failed", name, exc_info=error)
