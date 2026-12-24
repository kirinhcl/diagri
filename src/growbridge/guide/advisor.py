"""The only place the guide calls a model: one synchronous, budgeted, time-limited call.

The order follows ``run_agent``: reserve a call, ask, price the tokens, charge the cost. The
guide never runs inside the dispatcher, so the call has no role of its own in ``ROLES``.
"""

import asyncio
import logging
import time
from typing import Any

from growbridge.agents.budget import CallBudget, PatientBudget
from growbridge.agents.dispatch import role_price
from growbridge.agents.llm import ModelClient
from growbridge.archive.models import Model
from growbridge.config import RoleModel
from growbridge.guide.draft_prompt import SYSTEM_PROMPT
from growbridge.guide.draft_tool import TOOL_NAME
from growbridge.ports import Denied

log = logging.getLogger(__name__)

GUIDE_CALL_SECONDS = 90.0
GUIDE_ROLE = RoleModel(effort="low", max_tokens=8192)
REASON_TIMEOUT = "guide_model_timeout"
REASON_ERROR = "guide_model_error"
REASON_INVALID = "guide_model_invalid"
STOP_AT_LIMIT = "max_tokens"


class Asked(Model):
    """What one model call came to; ``tool_input`` is the raw, still unchecked draft (also on a
    reply cut at the token limit, which is not ok)."""

    ok: bool
    reason: str | None = None
    tool_input: dict[str, Any] | None = None
    model: str
    stop_reason: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    ms: int = 0


class GuideAdvisor:
    def __init__(
        self,
        client: ModelClient,
        budget: CallBudget,
        role: RoleModel = GUIDE_ROLE,
        *,
        timeout: float = GUIDE_CALL_SECONDS,
    ):
        self.client = client
        self.budget = budget
        self.role = role
        self.timeout = timeout

    async def ask(self, project_id: str, user: str, tool: dict[str, Any]) -> Asked:
        try:
            self.budget.reserve(project_id, calls=1)
        except Denied as denied:
            return self._failed(denied.reason or denied.code)
        started = time.monotonic()
        try:
            reply = await asyncio.wait_for(self._create(user, tool), self.timeout)
        except TimeoutError:
            return self._failed(REASON_TIMEOUT, started)
        except Exception as error:  # the message may hold request content: log the type only
            log.warning("guide model call failed: %s", type(error).__name__)
            return self._failed(REASON_ERROR, started)
        cost = role_price(self.role).cost(
            reply.input_tokens,
            reply.output_tokens,
            reply.cache_write_tokens,
            reply.cache_read_tokens,
        )
        # paid: the cost waits for a program that holds the database; the reservation above did not
        await PatientBudget(self.budget).charge(project_id, cost)
        drafts = [call for call in reply.tool_calls if call.name == TOOL_NAME]
        one = len(drafts) == 1
        # A reply stopped at the token limit may hold a draft cut short: not used, kept to trace.
        ok = one and reply.stop_reason != STOP_AT_LIMIT
        return Asked(
            ok=ok,
            reason=None if ok else REASON_INVALID,
            tool_input=dict(drafts[0].input) if one else None,
            model=self.role.model,
            stop_reason=reply.stop_reason,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            cost=cost,
            ms=_since(started),
        )

    async def _create(self, user: str, tool: dict[str, Any]) -> Any:
        return await self.client.create(
            model=self.role.model,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user}],
            tools=[tool],
            max_tokens=self.role.max_tokens,
            effort=self.role.effort,
        )

    def _failed(self, reason: str, started: float | None = None) -> Asked:
        ms = 0 if started is None else _since(started)
        return Asked(ok=False, reason=reason, model=self.role.model, ms=ms)


def _since(started: float) -> int:
    return round((time.monotonic() - started) * 1000)
