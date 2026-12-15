"""Append-only storage for catalog proposals, their reviews and their withdrawals.

A proposed catalog entry is never edited: the review that confirms or rejects it and the
withdrawal that ends it are each their own appended row. The first review and the first
withdrawal stay (``INSERT OR IGNORE``). Which transitions are allowed is the desk's business,
not the ledger's. Times are epoch seconds.

A row that cannot be read (its entry is not a catalog entry any more, say) is skipped with a
warning naming the proposal: the service starts, lists and exports without it (spec 5.6: local
entries never stop the start).
"""

import json
import logging
from typing import Literal

from pydantic import Field

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.archive.ids import canonical_json, new_id
from growbridge.archive.models import Model
from growbridge.vocab.catalog import Variable

NAMESPACE = "catalog_proposals"
STEPS = (
    "CREATE TABLE catalog_proposals(id TEXT PRIMARY KEY, seq INTEGER NOT NULL UNIQUE,"
    " entry TEXT NOT NULL, proposed_by TEXT NOT NULL, drafted_by TEXT,"
    " guide_session_id TEXT, draft_id TEXT, project_id TEXT, at REAL NOT NULL)",
    "CREATE TABLE catalog_proposal_reviews(proposal_id TEXT PRIMARY KEY,"
    " decision TEXT NOT NULL CHECK (decision IN ('confirmed','rejected')),"
    " reviewer TEXT NOT NULL, note TEXT NOT NULL, at REAL NOT NULL)",
    "CREATE TABLE catalog_proposal_withdrawals(proposal_id TEXT PRIMARY KEY,"
    " actor TEXT NOT NULL, reason TEXT NOT NULL, at REAL NOT NULL)",
)

Decision = Literal["confirmed", "rejected"]
ProposalState = Literal["pending", "confirmed", "rejected", "withdrawn"]

_COLUMNS = "id, seq, entry, proposed_by, drafted_by, guide_session_id, draft_id, project_id, at"
_UNREADABLE = (ValueError, TypeError)  # bad JSON, a failed model check, JSON of the wrong shape
_log = logging.getLogger(__name__)


def _skipped(proposal_id: str, error: Exception) -> None:
    _log.warning("catalog proposal %s cannot be read and is skipped: %s", proposal_id, error)


def _entry_of(text: str) -> Variable:
    return Variable(**json.loads(text))


class ProposalOrigin(Model):
    drafted_by: Literal["model:guide"] | None = None
    guide_session_id: str | None = None
    draft_id: str | None = None
    project_id: str | None = None


NO_ORIGIN = ProposalOrigin()


class CatalogProposal(Model):
    id: str
    seq: int
    entry: Variable
    proposed_by: str
    origin: ProposalOrigin
    at: float


class ProposalReview(Model):
    proposal_id: str
    decision: Decision
    reviewer: str = Field(min_length=1)
    note: str = ""
    at: float


class ProposalWithdrawal(Model):
    proposal_id: str
    actor: str = Field(min_length=1)
    reason: str
    at: float


class ProposalRecord(Model):
    proposal: CatalogProposal
    review: ProposalReview | None
    withdrawal: ProposalWithdrawal | None

    @property
    def state(self) -> ProposalState:
        if self.withdrawal is not None:
            return "withdrawn"
        return self.review.decision if self.review is not None else "pending"


class CatalogProposals:
    def __init__(self, db: Database, clock: Clock):
        self.db = db
        self.clock = clock
        db.migrate(NAMESPACE, STEPS)

    def propose(
        self, entry: Variable, proposed_by: str, origin: ProposalOrigin = NO_ORIGIN
    ) -> ProposalRecord:
        proposal_id = new_id("cprop")
        with self.db.transaction():
            seq = self.db.one("SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM catalog_proposals")["n"]
            self.db.execute(
                f"INSERT INTO catalog_proposals({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    proposal_id,
                    seq,
                    canonical_json(entry.model_dump(mode="json")),
                    proposed_by,
                    origin.drafted_by,
                    origin.guide_session_id,
                    origin.draft_id,
                    origin.project_id,
                    self.clock.now(),
                ),
            )
        return self._required(proposal_id)

    def review(
        self, proposal_id: str, decision: Decision, reviewer: str, note: str = ""
    ) -> ProposalRecord:
        """Append the review of a proposal; repeating it keeps the first one."""
        with self.db.transaction():
            self._required(proposal_id)
            # The model validates first: OR IGNORE would also swallow CHECK violations.
            review = ProposalReview(
                proposal_id=proposal_id,
                decision=decision,
                reviewer=reviewer,
                note=note,
                at=self.clock.now(),
            )
            self.db.execute(
                "INSERT OR IGNORE INTO catalog_proposal_reviews VALUES (?, ?, ?, ?, ?)",
                (review.proposal_id, review.decision, review.reviewer, review.note, review.at),
            )
        return self._required(proposal_id)

    def withdraw(self, proposal_id: str, actor: str, reason: str) -> ProposalRecord:
        """Append the withdrawal of a proposal; repeating it keeps the first one."""
        with self.db.transaction():
            self._required(proposal_id)
            withdrawal = ProposalWithdrawal(
                proposal_id=proposal_id, actor=actor, reason=reason, at=self.clock.now()
            )
            self.db.execute(
                "INSERT OR IGNORE INTO catalog_proposal_withdrawals VALUES (?, ?, ?, ?)",
                (withdrawal.proposal_id, withdrawal.actor, withdrawal.reason, withdrawal.at),
            )
        return self._required(proposal_id)

    def record(self, proposal_id: str) -> ProposalRecord | None:
        """The proposal, or None when there is none or its row cannot be read."""
        row = self.db.one(f"SELECT {_COLUMNS} FROM catalog_proposals WHERE id = ?", (proposal_id,))
        return self._readable(row) if row else None

    def records(self) -> tuple[ProposalRecord, ...]:
        """Every proposal in order; a row that cannot be read is left out, with a warning."""
        rows = self.db.query(f"SELECT {_COLUMNS} FROM catalog_proposals ORDER BY seq")
        return tuple(r for r in (self._readable(row) for row in rows) if r is not None)

    def confirmed_entries(self) -> tuple[Variable, ...]:
        return _confirmed_entries(self.db)

    def _required(self, proposal_id: str) -> ProposalRecord:
        found = self.record(proposal_id)
        if found is None:
            raise KeyError(proposal_id)
        return found

    def _readable(self, row) -> ProposalRecord | None:
        try:
            return self._assemble(row)
        except _UNREADABLE as error:
            _skipped(row["id"], error)
            return None

    def _assemble(self, row) -> ProposalRecord:
        proposal = CatalogProposal(
            id=row["id"],
            seq=row["seq"],
            entry=_entry_of(row["entry"]),
            proposed_by=row["proposed_by"],
            origin=ProposalOrigin(
                drafted_by=row["drafted_by"],
                guide_session_id=row["guide_session_id"],
                draft_id=row["draft_id"],
                project_id=row["project_id"],
            ),
            at=row["at"],
        )
        review = self.db.one(
            "SELECT * FROM catalog_proposal_reviews WHERE proposal_id = ?", (proposal.id,)
        )
        withdrawal = self.db.one(
            "SELECT * FROM catalog_proposal_withdrawals WHERE proposal_id = ?", (proposal.id,)
        )
        return ProposalRecord(
            proposal=proposal,
            review=ProposalReview(**dict(review)) if review else None,
            withdrawal=ProposalWithdrawal(**dict(withdrawal)) if withdrawal else None,
        )


def read_confirmed_entries(db: Database) -> tuple[Variable, ...]:
    """The confirmed, not withdrawn entries of a database that may never have run this ledger.
    Reads only: it neither migrates nor creates a table."""
    if db.one("SELECT name FROM sqlite_master WHERE name = 'catalog_proposals'") is None:
        return ()
    return _confirmed_entries(db)


def _confirmed_entries(db: Database) -> tuple[Variable, ...]:
    rows = db.query(
        "SELECT p.id, p.entry FROM catalog_proposals p"
        " JOIN catalog_proposal_reviews r ON r.proposal_id = p.id"
        " WHERE r.decision = 'confirmed'"
        " AND NOT EXISTS (SELECT 1 FROM catalog_proposal_withdrawals w WHERE w.proposal_id = p.id)"
        " ORDER BY p.seq"
    )
    entries: list[Variable] = []
    for row in rows:
        try:
            entries.append(_entry_of(row["entry"]))
        except _UNREADABLE as error:
            _skipped(row["id"], error)
    return tuple(entries)
