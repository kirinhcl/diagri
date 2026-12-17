"""Append-only record of which rulebook version checked each saved protocol, submitted run sheet
and approval, with the findings (tagged with the rules behind them) it produced.

A record only describes a check; it never changes what the workflow decides.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any, Literal

from growbridge.archive.db import Database
from growbridge.archive.models import Model, ResearchProtocol, RunSheet
from growbridge.planning.design import check_experimental_design
from growbridge.planning.rule_links import with_rules
from growbridge.planning.rulebook import Rulebook, packaged_rulebook
from growbridge.ports import Finding
from growbridge.workflow import denials

NAMESPACE = "design_checks"
STEPS = (
    "CREATE TABLE dc_records(id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL, "
    "subject_id TEXT NOT NULL, subject_version INTEGER NOT NULL, subject_digest TEXT NOT NULL, "
    "rulebook_version INTEGER NOT NULL, rulebook_sha256 TEXT NOT NULL, findings TEXT NOT NULL, "
    "at REAL NOT NULL)",
    "CREATE UNIQUE INDEX dc_records_once ON dc_records(event, subject_id, subject_version) "
    "WHERE event != 'run_sheet_approved'",
)

Event = Literal["protocol_saved", "run_sheet_submitted", "run_sheet_approved"]


class DesignCheck(Model):
    event: Event
    subject_id: str
    subject_version: int
    subject_digest: str
    rulebook_version: int
    rulebook_sha256: str
    findings: tuple[Finding, ...]
    at: float


class DesignCheckStore:
    def __init__(self, db: Database) -> None:
        self.db = db
        db.migrate(NAMESPACE, STEPS)

    def record(self, check: DesignCheck) -> bool:
        """Add the record; a repeat of a once-only event is ignored. Whether a row was added."""
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO dc_records(event, subject_id, subject_version, subject_digest,"
            " rulebook_version, rulebook_sha256, findings, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                check.event,
                check.subject_id,
                check.subject_version,
                check.subject_digest,
                check.rulebook_version,
                check.rulebook_sha256,
                json.dumps([f.model_dump(mode="json") for f in check.findings], sort_keys=True),
                check.at,
            ),
        )
        return cursor.rowcount > 0

    def latest(self, event: Event, subject_id: str, subject_version: int) -> DesignCheck | None:
        row = self.db.one(
            "SELECT * FROM dc_records WHERE event = ? AND subject_id = ? AND subject_version = ?"
            " ORDER BY id DESC LIMIT 1",
            (event, subject_id, subject_version),
        )
        return None if row is None else _check(row)

    def count(self, event: Event, subject_id: str) -> int:
        row = self.db.one(
            "SELECT COUNT(*) AS n FROM dc_records WHERE event = ? AND subject_id = ?",
            (event, subject_id),
        )
        return 0 if row is None else row["n"]


def _check(row) -> DesignCheck:
    findings = tuple(Finding.model_validate(f) for f in json.loads(row["findings"]))
    return DesignCheck(
        event=row["event"],
        subject_id=row["subject_id"],
        subject_version=row["subject_version"],
        subject_digest=row["subject_digest"],
        rulebook_version=row["rulebook_version"],
        rulebook_sha256=row["rulebook_sha256"],
        findings=findings,
        at=row["at"],
    )


def make_check(
    event: Event,
    subject: ResearchProtocol | RunSheet,
    findings: Iterable[Finding],
    book: Rulebook,
    at: float,
) -> DesignCheck:
    """The record of ``subject`` checked against ``book``, findings tagged with their rules."""
    return DesignCheck(
        event=event,
        subject_id=subject.id,
        subject_version=subject.version,
        subject_digest=subject.digest(),
        rulebook_version=book.version,
        rulebook_sha256=book.digest,
        findings=with_rules(findings, book),
        at=at,
    )


def check_json(check: DesignCheck | None) -> dict | None:
    if check is None:
        return None
    return {
        "event": check.event,
        "rulebook_version": check.rulebook_version,
        "findings": [f.model_dump(mode="json") for f in check.findings],
        "at": check.at,
    }


class DesignCheckRecorder:
    """Mixin for the workflow service: writes a record from its clock, rulebook and store.

    The service sets ``checks`` when it is built; ``rulebook`` is the packaged one unless an
    assembly or a test sets another."""

    checks: DesignCheckStore
    clock: object
    db: Database
    store: Any
    _rulebook: Rulebook | None = None

    @property
    def rulebook(self) -> Rulebook:
        return packaged_rulebook() if self._rulebook is None else self._rulebook

    @rulebook.setter
    def rulebook(self, book: Rulebook) -> None:
        self._rulebook = book

    def _approval_findings(self, sheet: RunSheet, stage_id: str, round_id: str) -> tuple:
        """The sheet's findings at approval; any blocking one refuses the approval."""
        found = tuple(self._findings(sheet, round_id))  # type: ignore[attr-defined]
        if blocking := [f for f in found if f.blocking]:
            message = "the run sheet has blocking findings"
            raise denials.approval_blocking_findings(stage_id, message, len(blocking))
        return found

    def _add_approval_checked(self, approval: Any, sheet: RunSheet, found: Iterable[Finding]):
        """Store an approval with the record of the check it passed (inside the caller's
        transaction, so both are kept or neither)."""
        self.store.add_approval(approval)
        self._record_check("run_sheet_approved", sheet, found)

    def _record_check(
        self,
        event: Event,
        subject: ResearchProtocol | RunSheet,
        findings: Iterable[Finding] | None = None,
    ) -> None:
        """A protocol with no findings given is checked for design problems here."""
        if findings is None and isinstance(subject, ResearchProtocol):
            findings = check_experimental_design(subject)
        at = self.clock.now()  # type: ignore[attr-defined]
        self.checks.record(make_check(event, subject, findings or (), self.rulebook, at))

    def _put_protocol_checked(self, protocol: ResearchProtocol) -> None:
        """Store a new protocol version and its record together, or neither."""
        with self.db.transaction():
            self.store.put_protocol(protocol, self.clock.now())  # type: ignore[attr-defined]
            self._record_check("protocol_saved", protocol)
