"""Strip operators' free-text notes from action triggers, keeping only known categories."""

from __future__ import annotations

import re
from typing import NamedTuple

_ID = r"[A-Za-z0-9_.-]+"
_KINDS = "rule|protect|end|experiment_action|care|protection"
# ``operator``: an operator's pump-off outside a takeover and a hand session; it carries no note.
_BARE = re.compile(r"(manual|operator|interlock|watchdog)")
_WITH_NOTE = re.compile(rf"(manual|planned irrigation {_ID}): .*", re.DOTALL)
# Since #24 a care write's cause is `care:<care id>/<step id>`; older records keep `care:<step id>`.
_PLAIN = re.compile(rf"planned irrigation {_ID}|(?:{_KINDS}):{_ID}|care:{_ID}/{_ID}")


class CleanedTrigger(NamedTuple):
    value: str
    note_dropped: bool
    other: bool


def clean_trigger(trigger: str) -> CleanedTrigger:
    if _BARE.fullmatch(trigger) or _PLAIN.fullmatch(trigger):
        return CleanedTrigger(trigger, False, False)
    noted = _WITH_NOTE.fullmatch(trigger)
    if noted:
        return CleanedTrigger(noted.group(1), True, False)
    return CleanedTrigger("other", False, True)
