"""Local alert rules and the durable alert book (architecture doc sections 8.1 and 8.3).

Threshold rules measure "for N seconds" on the monotonic clock and only ever look at a fresh, valid
reading. When the data is missing, stale or invalid, the rule loses its continuity and the sensor
is reported as a ``data_gap`` instead; an old reading never keeps an alert running or raises one.
"""

import errno
import json
import logging
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import Any, Literal, Protocol

from pydantic import Field

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database, cannot_write
from growbridge.archive.ids import new_id
from growbridge.archive.models import Condition, Model
from growbridge.codes import checked
from growbridge.observer.late_alerts import WriteGate
from growbridge.ports import Actor, Denied, Reading

Severity = Literal["info", "warning", "critical"]
DEFAULT_MAX_AGE_SECONDS = 120.0
REASK_SECONDS = 24 * 3600.0  # a persistent alert read earlier is asked about again after this
NAMESPACE = "observer_alerts"
STEPS = (
    "CREATE TABLE observer_alerts("
    "event_id TEXT PRIMARY KEY, kind TEXT NOT NULL, key TEXT NOT NULL, severity TEXT NOT NULL, "
    "message TEXT NOT NULL, count INTEGER NOT NULL, first_at REAL NOT NULL, "
    "last_at REAL NOT NULL, resolved_at REAL, read_by TEXT, read_at REAL)",
    "CREATE INDEX observer_alerts_open ON observer_alerts(kind, key, resolved_at)",
    # The severity an operator read; NULL for a read recorded before this column existed.
    "ALTER TABLE observer_alerts ADD COLUMN read_severity TEXT",
    # The stable message code and its params (JSON); NULL for an alert stored before codes.
    "ALTER TABLE observer_alerts ADD COLUMN code TEXT",
    "ALTER TABLE observer_alerts ADD COLUMN params TEXT",
    # Who the alert belongs to (multi-user): a stage, a project or a device; NULL for the
    # system's own alerts and for every alert stored before this existed.
    "ALTER TABLE observer_alerts ADD COLUMN scope_kind TEXT",
    "ALTER TABLE observer_alerts ADD COLUMN scope_id TEXT",
    "CREATE INDEX observer_alerts_scoped ON observer_alerts(kind, key, scope_kind, scope_id)",
    # memory: every reason an operator gave when marking an alert read (an alert is read again
    # each day and when it gets worse, so one column would lose the earlier reasons)
    "CREATE TABLE alert_notes(id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL,"
    " actor TEXT NOT NULL, at REAL NOT NULL, note TEXT NOT NULL)",
    "CREATE INDEX alert_notes_event ON alert_notes(event_id)",
)
Scope = tuple[str, str]  # ("stage" | "project" | "device", id)
# Kinds about the device this process controls; they belong to it unless a scope is given.
DEVICE_KINDS = frozenset(
    {
        "frozen_reading",
        "light_dark",
        "data_gap",
        "threshold",
        "pump_unreadable",
        "pump_unexpected",
        "pump_watchdog",
    }
)
SEVERITY_ORDER: tuple[Severity, ...] = ("info", "warning", "critical")  # mildest first
# Failures of the system itself that may come and go with a disk: the same one coming back this
# soon is the same event. Every other alert is a new event, and is announced, every time: a pump's,
# and the run health's, which may be a second outage of the device.
REOPENED = frozenset({"tick_step", "ledger_unwritable"})
REOPEN_SECONDS = 1800.0
# kind, key, scope (or two None), params (JSON) and message (``_same_failure``) an event opened with
Identity = tuple[str, str, tuple[str | None, str | None], str, str]
_DISK_ERRORS = "|".join(str(n) for n in (errno.EIO, errno.ENOSPC, errno.EROFS, errno.EDQUOT))
# Everything after the error counts as the file's name, so a ``tick_step`` message has to end with
# its error: a cause appended after it would not be seen as another failure.
_FILE_OF_DISK_ERROR = re.compile(rf"(\[Errno (?:{_DISK_ERRORS})\] [^:]*): .*", re.DOTALL)
log = logging.getLogger(__name__)


def _same_failure(message: str) -> str:
    """``message`` without what varies while one disk fails: the file at which the system met it
    (SQLite names none). Any other difference, a number or an id too, is another failure: telling
    a person once more is better than hiding it."""
    return _FILE_OF_DISK_ERROR.sub(r"\1", message)


class AlertHook(Protocol):
    """The hook a component raises alerts through (``Runtime._alert``); True when stored, or kept
    in memory until the alert database can be written. So True is no evidence that the alert is on
    disk, and no safety action may take it for that."""

    def __call__(
        self,
        kind: str,
        key: str,
        message: str,
        severity: Severity = ...,
        scope: Scope | None = None,
        *,
        code: str | None = None,
        params: Mapping[str, object] | None = None,
    ) -> bool: ...


class AlertRule(Model):
    name: str
    sensor: str
    condition: Condition
    duration_seconds: float
    severity: Severity = "warning"
    pause_stage: bool = False
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS


class RuleState(Model):
    since_mono: float | None = None  # the condition has held without interruption since then
    active: bool = False  # the alert for this rule is currently raised


class AlertEvaluation(Model):
    states: dict[str, RuleState]
    fired: tuple[AlertRule, ...] = ()
    cleared: tuple[str, ...] = ()  # rule names
    data_gaps: tuple[str, ...] = ()  # sensors without usable data


def _fresh(rule: AlertRule, readings: Sequence[Reading], now_mono: float) -> float | None:
    """The newest reading's value if it is usable for a threshold decision."""
    matching = [r for r in readings if r.sensor == rule.sensor]
    if not matching:
        return None
    latest = max(matching, key=lambda r: r.mono)
    if latest.value is None or latest.quality != "ok":
        return None
    if now_mono - latest.mono > rule.max_age_seconds:
        return None
    return latest.value


def _step(
    rule: AlertRule, value: float, state: RuleState, now_mono: float
) -> tuple[RuleState, bool, bool]:
    """Returns (new state, fired, cleared) for one rule with usable data."""
    if not rule.condition.holds(value):
        return RuleState(), False, state.active
    since = state.since_mono if state.since_mono is not None else now_mono
    ripe = now_mono - since >= rule.duration_seconds
    fired = ripe and not state.active
    return RuleState(since_mono=since, active=state.active or ripe), fired, False


def evaluate_alert_rules(
    rules: Sequence[AlertRule],
    readings: Sequence[Reading],
    states: Mapping[str, RuleState],
    now_mono: float,
) -> AlertEvaluation:
    new_states: dict[str, RuleState] = {}
    fired: list[AlertRule] = []
    cleared: list[str] = []
    gaps: list[str] = []
    for rule in rules:
        state = states.get(rule.name, RuleState())
        value = _fresh(rule, readings, now_mono)
        if value is None:
            new_states[rule.name] = state.model_copy(update={"since_mono": None})
            if rule.sensor not in gaps:
                gaps.append(rule.sensor)
            continue
        new_states[rule.name], did_fire, did_clear = _step(rule, value, state, now_mono)
        if did_fire:
            fired.append(rule)
        if did_clear:
            cleared.append(rule.name)
    return AlertEvaluation(
        states=new_states, fired=tuple(fired), cleared=tuple(cleared), data_gaps=tuple(gaps)
    )


class Alert(Model):
    event_id: str
    kind: str
    key: str
    severity: Severity
    message: str
    count: int
    first_at: float
    last_at: float
    resolved_at: float | None = None
    read_by: str | None = None
    read_at: float | None = None
    read_severity: Severity | None = None
    code: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    scope_kind: str | None = None
    scope_id: str | None = None

    @property
    def scope(self) -> Scope | None:
        if self.scope_kind is None or self.scope_id is None:
            return None
        return (self.scope_kind, self.scope_id)


class AlertNote(Model):
    """A reason given when an alert was marked read, with the span of that alert."""

    event_id: str
    at: float
    actor: str
    note: str
    first_at: float
    resolved_at: float | None = None


def _from_row(row) -> Alert:
    values = {name: row[name] for name in Alert.model_fields}
    values["params"] = json.loads(values["params"]) if values["params"] else {}
    return Alert(**values)


def _rank(severity: Severity) -> int:
    return SEVERITY_ORDER.index(severity)


def awaits_reading(alert: Alert, now: float, trusted: bool) -> bool:
    """An alert waits for an operator until it is read, again once it gets worse than the severity
    it was read at, and again once a day by the clock (``now``) however it was raised since. It
    fails closed on time: with a clock that is not trusted (``trusted`` False), or one that is
    behind the reading or the last raise, the alert waits. A read recorded without its severity
    (before that was kept) waits once more."""
    if alert.read_at is None or alert.read_severity is None:
        return True
    if _rank(alert.severity) > _rank(alert.read_severity):
        return True
    if not trusted or now < max(alert.read_at, alert.last_at):
        return True
    return now - alert.read_at > REASK_SECONDS


def _values(alert: Alert) -> dict[str, Any]:
    """The alert's row, column by column."""
    return {**alert.model_dump(), "params": json.dumps(alert.params, sort_keys=True)}


def _check_storable(alert: Alert) -> None:
    """Raise what storing ``alert`` would raise. One that can never be stored must fail alone:
    kept in memory, it would fail every try to store those that wait with it."""
    Alert.model_validate(alert.model_dump(warnings=False))
    for value in _values(alert).values():
        if isinstance(value, str):
            value.encode()


def _closed(alert: Alert, now: float) -> Alert:
    return alert.model_copy(update={"resolved_at": now})


def _open_with(stored: Iterable[Alert], late: Iterable[Alert]) -> tuple[Alert, ...]:
    """The open alerts, oldest first: the ``stored`` ones, each replaced by its state in memory."""
    found = {alert.event_id: alert for alert in (*stored, *late)}
    still_open = [alert for alert in found.values() if alert.resolved_at is None]
    return tuple(sorted(still_open, key=lambda alert: (alert.first_at, alert.event_id)))


class AlertBook:
    """``gate`` is shared with the outbox on the same database (``late_alerts.py``)."""

    def __init__(
        self,
        db: Database,
        clock: Clock,
        device_id: str | None = None,
        gate: WriteGate | None = None,
    ):
        self.db = db
        self.clock = clock
        self.device_id = device_id  # owner of the device kinds raised without a scope
        self.gate = gate or WriteGate(db, clock)
        # Alerts not stored yet because the file could not be written: event id -> the whole
        # alert as it is now, in the order they first changed. Every reader and every change here
        # goes by them first; a crash forgets them.
        self.late: dict[str, Alert] = {}
        self._unstored: set[str] = set()  # those in ``late`` the database certainly never held
        # the open alerts the database held when it was last read or written
        self._known: dict[str, Alert] = {}
        # ``REOPENED`` kinds: what each event opened with, and the closed ones by that
        self._opened_with: dict[str, Identity] = {}
        self._closed: dict[Identity, tuple[Alert, float]] = {}
        db.migrate(NAMESPACE, STEPS)
        self.open()  # now it can be read, perhaps not later

    def _scope(self, kind: str, scope: Scope | None) -> tuple[str | None, str | None]:
        if scope is None and kind in DEVICE_KINDS and self.device_id is not None:
            scope = ("device", self.device_id)
        return (None, None) if scope is None else scope

    def raise_alert(
        self,
        kind: str,
        key: str,
        severity: Severity,
        message: str,
        scope: Scope | None = None,
        *,
        code: str | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Alert:
        """Merge into the open event of the same kind, key and scope, or start a new one. Without
        a code the alert is stored under its kind and no params.

        An event of a kind in ``REOPENED`` that opened with the same params and message, so with
        what was announced, and closed at most ``REOPEN_SECONDS`` ago opens again
        and waits for a reader again; the outbox announces an event once per severity, so a
        failure that comes and goes does not flood anyone."""
        now = self.clock.now()
        owner = self._scope(kind, scope)
        if code is None:
            code, stored = kind, {}
        else:
            stored = checked("alert", code, params or {})
        # a value that is not JSON is stored as its text: the params never stop an alert
        params_json = json.dumps(stored, sort_keys=True, default=str)
        written = {
            "severity": severity,
            "message": message,
            "last_at": now,
            "code": code,
            "params": json.loads(params_json),
        }

        def change(found: Sequence[Alert]) -> tuple[Alert, ...]:
            for previous in found:
                if (previous.scope_kind, previous.scope_id) != owner:
                    continue
                read = previous.read_severity
                if read is not None and _rank(severity) < _rank(read):
                    read = severity  # re-arm: a later rise waits for a reader again
                again = {"count": previous.count + 1, "read_severity": read, **written}
                return (previous.model_copy(update=again),)
            # an event of this kind and key left open from before scopes goes on under its scope:
            # close the old one (never hand it to anyone) instead of keeping two open events for
            # one condition
            old = tuple(_closed(alert, now) for alert in found if alert.scope is None)
            if recent is not None:
                again = {"count": recent.count + 1, "resolved_at": None, "read_severity": None}
                return (*old, recent.model_copy(update={**again, **written}))
            event = {"event_id": new_id("alert"), "kind": kind, "key": key}
            scoped = {"scope_kind": owner[0], "scope_id": owner[1]}
            return (*old, Alert(**event, count=1, first_at=now, **scoped, **written))

        with self.db.lock:
            identity = None
            if kind in REOPENED:
                identity = (kind, key, owner, params_json, _same_failure(message))
            recent = None if identity is None else self._closed_recently(identity)
            alert = self._change(kind, key, change)[-1]
            if identity is not None:
                if alert.count == 1:
                    self._opened_with[alert.event_id] = identity
                elif recent is not None and alert.event_id == recent.event_id:
                    del self._closed[identity]
            return alert

    def _closed_recently(self, identity: Identity) -> Alert | None:
        """The event that opened with ``identity`` and closed a short while ago."""
        limit = self.clock.monotonic() - REOPEN_SECONDS
        for old, (alert, closed_at) in tuple(self._closed.items()):
            if closed_at < limit:
                del self._closed[old]
                self._opened_with.pop(alert.event_id, None)
        found = self._closed.get(identity)
        return None if found is None else found[0]

    def _change(
        self, kind: str, key: str, change: Callable[[Sequence[Alert]], tuple[Alert, ...]]
    ) -> tuple[Alert, ...]:
        """Apply ``change`` to the open alerts of ``kind`` and ``key``: it returns those it made
        or changed, as they are now. They are stored, after what waits in ``late``; while the file
        cannot be written they join it, and look the same to every caller. A mistake of the
        program (``cannot_write`` is None) refuses them, unless only an older alert met it.

        What is returned is what was written, not read again after the commit: a read that fails
        there must not lose the notification for a stored alert."""
        with self.db.lock:
            older = bool(self.late)  # what is being written: those that waited, or the new ones
            try:
                with self.gate.transaction(wait=not self.late):
                    self.write_late()
                    older = False
                    changed = change(self._open_of(kind, key))
                    self.gate.check()  # reading them may have shown that the file is damaged
                    self._write(changed)
                    final = self.db.depth == 1
            except Exception as error:
                if cannot_write(error) is None:
                    if not older:
                        raise
                    self.gate.stuck()  # ``LockedAlerts`` raises it at every tick
                    log.warning("an alert kept in memory is refused: %s", type(error).__name__)
                return self._keep(kind, key, change)
            if final:
                self.stored(changed)
            else:  # in an outer transaction that may still be rolled back
                self.late.update({alert.event_id: alert for alert in changed})
                self._unstored.clear()
            return changed

    def _keep(
        self, kind: str, key: str, change: Callable[[Sequence[Alert]], tuple[Alert, ...]]
    ) -> tuple[Alert, ...]:
        """``_change`` in memory alone."""
        found = self._open_of(kind, key)
        changed = change(found)
        for alert in changed:
            _check_storable(alert)
        before = {alert.event_id for alert in found}
        new = (a.event_id for a in changed if a.count == 1 and a.event_id not in before)
        self._unstored.update(new)
        self.late.update({alert.event_id: alert for alert in changed})
        return changed

    def write_late(self) -> None:
        """Write what waits, inside the caller's transaction, which calls ``stored`` once that is
        committed; writing the same again would change nothing."""
        self._write(self.late.values())

    def stored(self, more: Iterable[Alert] = ()) -> None:
        """The database holds what waited, and ``more``."""
        for alert in (*self.late.values(), *more):
            if alert.resolved_at is None:
                self._known[alert.event_id] = alert
            else:
                self._known.pop(alert.event_id, None)
        self.late.clear()
        self._unstored.clear()

    def closed_unstored(self) -> tuple[Alert, ...]:
        """The closed alerts that exist in memory alone."""
        waiting = (self.late[event_id] for event_id in self._unstored)
        return tuple(alert for alert in waiting if alert.resolved_at is not None)

    def forget(self, event_id: str) -> None:
        """Drop an alert of ``closed_unstored``."""
        self._unstored.remove(event_id)
        del self.late[event_id]

    def _write(self, alerts: Iterable[Alert]) -> None:
        """Store whole alerts, new or changed. Who read an alert and when is ``mark_read``'s."""
        for alert in alerts:
            values = _values(alert)
            self.db.execute(
                f"INSERT INTO observer_alerts({', '.join(values)})"
                f" VALUES ({', '.join('?' * len(values))})"
                " ON CONFLICT(event_id) DO UPDATE SET severity = excluded.severity,"
                " message = excluded.message, count = excluded.count,"
                " last_at = excluded.last_at, resolved_at = excluded.resolved_at,"
                " read_severity = excluded.read_severity, code = excluded.code,"
                " params = excluded.params",
                tuple(values.values()),
            )

    def _open_of(self, kind: str, key: str) -> tuple[Alert, ...]:
        rows = self.gate.rows(
            "SELECT * FROM observer_alerts WHERE kind = ? AND key = ? AND resolved_at IS NULL",
            (kind, key),
        )
        stored = self._known.values() if rows is None else map(_from_row, rows)
        alerts = (a for a in (*stored, *self.late.values()) if (a.kind, a.key) == (kind, key))
        return _open_with(alerts, ())

    def get(self, event_id: str) -> Alert:
        with self.db.lock:
            if event_id in self.late:
                return self.late[event_id]
            sql = "SELECT * FROM observer_alerts WHERE event_id = ?"
            rows = self.gate.rows(sql, (event_id,))
            if rows is None:
                if event_id in self._known:
                    return self._known[event_id]
                self.gate.check(now=True)
                rows = self.db.query(sql, (event_id,))  # raises why it cannot be read
        if not rows:
            raise Denied(
                "state",
                f"unknown alert {event_id}",
                reason="record_not_found",
                params={"record_kind": "alert", "record_id": event_id},
            )
        return _from_row(rows[0])

    def resolve(self, kind: str, key: str, scope: Scope | None = None) -> bool:
        """Close the open event of this kind, key and scope, and any unscoped one stored before
        scopes existed (closing never hands that old event to anyone). Nothing is written, and no
        lock needed, when none is open."""
        now = self.clock.now()
        owner = self._scope(kind, scope)

        def change(found: Sequence[Alert]) -> tuple[Alert, ...]:
            return tuple(
                _closed(alert, now)
                for alert in found
                if alert.scope is None or (alert.scope_kind, alert.scope_id) == owner
            )

        with self.db.lock:
            if not change(self._open_of(kind, key)):
                return False
            closed = self._change(kind, key, change)
            for alert in closed:
                identity = self._opened_with.get(alert.event_id)
                if identity is not None:
                    self._closed[identity] = (alert, self.clock.monotonic())
            return bool(closed)

    def open_for_scope(self, kinds: Collection[str], scope: Scope) -> tuple[Alert, ...]:
        """The open alerts of ``kinds`` that belong to ``scope``."""
        return tuple(a for a in self.open() if a.kind in kinds and a.scope == tuple(scope))

    def open(self) -> tuple[Alert, ...]:
        """The open alerts, oldest first. While the database cannot be read, those it held when it
        last could: an alert that is open is never missing."""
        with self.db.lock:
            rows = self.gate.rows("SELECT * FROM observer_alerts WHERE resolved_at IS NULL")
            if rows is not None:
                self._known = {row["event_id"]: _from_row(row) for row in rows}
            return _open_with(self._known.values(), self.late.values())

    def mark_read(self, event_id: str, actor: Actor, note: str | None = None) -> None:
        """Record the read; a non-blank ``note`` (why it happened, what was done) is kept too.
        It never waits in memory: while the file cannot be written this raises, and nothing is
        recorded."""
        if actor.kind != "operator":
            raise Denied(
                "not_operator",
                "only an operator can mark an alert as read",
                reason="not_operator",
            )
        now, reason = self.clock.now(), (note or "").strip()
        with self.db.lock:
            # the severity read is the one stored at this moment
            with self.gate.transaction(now=True):
                self.write_late()
                current = self.get(event_id)
                self.db.execute(
                    "UPDATE observer_alerts SET read_by = ?, read_at = ?, read_severity = ? "
                    "WHERE event_id = ?",
                    (actor.id, now, current.severity, event_id),
                )
                if reason:
                    self.db.execute(
                        "INSERT INTO alert_notes(event_id, actor, at, note) VALUES (?, ?, ?, ?)",
                        (event_id, actor.id, now, reason),
                    )
            read = {"read_by": actor.id, "read_at": now, "read_severity": current.severity}
            self.stored([current.model_copy(update=read)])

    def notes_of(self, kind: str, key: str, scope: Scope | None = None) -> tuple[AlertNote, ...]:
        """Every read note of the alerts of this kind and key (optionally for one scope)."""
        if scope is None:
            rows = self.db.query(
                "SELECT n.event_id, n.at, n.actor, n.note, a.first_at, a.resolved_at"
                " FROM alert_notes n JOIN observer_alerts a ON a.event_id = n.event_id"
                " WHERE a.kind = ? AND a.key = ? ORDER BY n.at, n.id",
                (kind, key),
            )
        else:
            rows = self.db.query(
                "SELECT n.event_id, n.at, n.actor, n.note, a.first_at, a.resolved_at"
                " FROM alert_notes n JOIN observer_alerts a ON a.event_id = n.event_id"
                " WHERE a.kind = ? AND a.key = ? AND a.scope_kind = ? AND a.scope_id = ?"
                " ORDER BY n.at, n.id",
                (kind, key, scope[0], scope[1]),
            )
        return tuple(AlertNote(**dict(row)) for row in rows)
