"""What the runtime copies into the archive (split out of ``runtime``): each workflow intervention,
and the tick step that writes the action records whose copy failed and tells of them."""

import hashlib
import json
import logging
from typing import Any

from growbridge.archive.db import Database
from growbridge.archive.store import Archive
from growbridge.observer.alerts import AlertHook

log = logging.getLogger(__name__)

MIRROR_NAMESPACE = "runtime_mirror"
MIRROR_STEPS = ("CREATE TABLE intervention_mirror(key TEXT PRIMARY KEY, record_id TEXT NOT NULL)",)


class InterventionMirror:
    """Copies each workflow intervention into the archive exactly once.

    The key is a digest of the intervention's content, kept in a table of the archive database
    so the copy and its key are saved together; a repeat (restart, replay) finds the key.
    """

    def __init__(self, db: Database, archive: Archive):
        self.db = db
        self.archive = archive
        self.alert: AlertHook | None = None
        db.migrate(MIRROR_NAMESPACE, MIRROR_STEPS)

    def __call__(self, item: dict) -> None:
        try:
            self._mirror(item)
        except Exception as error:
            log.exception("intervention could not be copied to the archive")
            if self.alert is not None:
                message = f"{item.get('kind')} not copied to the archive: {error}"
                params = {"intervention_kind": item.get("kind")}
                self.alert(
                    "intervention_mirror",
                    "archive",
                    message,
                    code="intervention_mirror",
                    params=params,
                )

    def _mirror(self, item: dict) -> None:
        key = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
        with self.db.transaction():
            if self.db.one("SELECT 1 FROM intervention_mirror WHERE key = ?", (key,)):
                return
            record_id = self.archive.record_intervention(
                item["experiment_id"],
                item["stage_id"],
                item["kind"],
                item["detail"],
                item["operator"],
            )
            # when it happened: one that waited for a locked workflow database is copied later
            at = (item["at"], record_id)
            self.db.execute("UPDATE interventions SET at = ? WHERE id = ?", at)
            self.db.execute("INSERT INTO intervention_mirror VALUES (?, ?)", (key, record_id))


ACTION_KIND = "action_archive"
WAITING, REFUSED = "waiting", "refused"  # the keys of its alerts; the codes are kind_key
MAX_NAMED = 20  # request ids an alert names
ACTION_MESSAGES = {
    WAITING: "{count} device action records could not be written to the archive in time. Device "
    "control is not affected; the system writes them again by itself.",
    REFUSED: "The archive refused {count} device action records. Device control is not affected, "
    "but the research data lacks them.",
}


class ActionCopies:
    """The tick step that completes the archive's action records (``control/action_archive.py``),
    and its alerts: one for copies that failed, one for records the archive refuses. Both close
    only once the whole ledger was checked, so a restart does not close what still holds."""

    def __init__(self) -> None:
        # what each alert last said; None: closed; no entry: unknown, the last process may have
        # left one open
        self.told: dict[str, dict[str, Any] | None] = {}

    def step(self, runtime: Any, cell: Any = None) -> None:
        control = runtime.control if cell is None else cell.control
        scope = (
            ("device", cell.device_id)
            if cell is not None and getattr(runtime, "is_multi_device", False)
            else None
        )
        copies = control.action_archive
        try:
            copies.step()
        finally:  # also when the ledger could not be read: a failed copy is told all the same
            late = copies.missed | (copies.waiting.keys() if copies.stuck else set())
            if self._tell(runtime, WAITING, len(late), {"error": copies.error}, scope):
                copies.missed.clear()
                if copies.checked and not copies.waiting:
                    self._close(runtime, WAITING, scope)
            if copies.refused:
                named = sorted(copies.refused)[:MAX_NAMED]
                facts = {"request_ids": named, "error": copies.refused[named[0]].error}
                self._tell(runtime, REFUSED, len(copies.refused), facts, scope)
            elif copies.checked:
                self._close(runtime, REFUSED, scope)

    def _tell(
        self,
        runtime: Any,
        key: str,
        count: int,
        facts: dict[str, Any],
        scope: tuple[str, str] | None = None,
    ) -> bool:
        """Raise the alert when it has something new to say. False when it could not be stored;
        the next tick tries again."""
        params = {"count": count, **facts}
        if count == 0 or self.told.get(key) == params:
            return True
        # ``_alert``, since ``alert`` does not tell whether it was stored
        message, code = ACTION_MESSAGES[key].format(count=count), f"{ACTION_KIND}_{key}"
        stored = runtime._alert(
            ACTION_KIND, key, message, "warning", scope, code=code, params=params
        )
        if stored:
            self.told[key] = params
        return stored

    def _close(self, runtime: Any, key: str, scope: tuple[str, str] | None = None) -> None:
        if self.told.get(key, {}) is not None and runtime.resolve_alert(ACTION_KIND, key, scope):
            self.told[key] = None
