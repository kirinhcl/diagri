"""The catalog desk: proposals are made, confirmed, rejected or withdrawn here, and a confirmed
entry takes effect at once.

Every state check and the confirm itself run inside one database transaction, so two concurrent
confirms cannot both pass. The merged catalog is installed only after that transaction commits.
"""

from collections.abc import Callable, Mapping
from typing import Any, Literal

from growbridge.vocab.catalog import Catalog, EntryProblem, Variable
from growbridge.vocab.merge import CatalogConflict, MergeResult, merged_catalog
from growbridge.vocab.proposal_checks import ENTRY_FIELDS, proposal_problems, proposed_entry
from growbridge.vocab.proposals import CatalogProposals, ProposalOrigin, ProposalRecord

ShownState = Literal["pending", "confirmed", "released", "conflict", "rejected", "withdrawn"]


class ProposalRefused(Exception):
    def __init__(self, reason: str, message: str, params: dict[str, Any] | None = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.params = params or {}


def _entry_fields(entry: Variable) -> dict[str, Any]:
    dumped = entry.model_dump(mode="json")
    applies = dumped.get("applies") or {}
    flat = {**dumped, **{f"applies_{k}": v for k, v in applies.items()}}
    return {name: flat[name] for name in ENTRY_FIELDS if name in flat}


def _unfit(entry: Variable, conflict: CatalogConflict | None) -> ProposalRefused:
    """The refusal of an entry that passed the field checks but that the merge did not take."""
    summary = f"{entry.id} does not fit the catalog and was not confirmed"
    detail = conflict.detail if conflict is not None else ""
    problem = EntryProblem(
        field="id",
        code=conflict.clash if conflict is not None else "invalid",
        message=detail or summary,
    )
    return ProposalRefused(
        "catalog_proposal_invalid",
        f"{summary}: {detail}" if detail else summary,
        {"problems": [problem.model_dump()]},
    )


class CatalogDesk:
    def __init__(
        self, proposals: CatalogProposals, base: Catalog, install: Callable[[Catalog], None]
    ):
        self.proposals = proposals
        self.base = base
        self._install = install

    def merged(self) -> MergeResult:
        return merged_catalog(self.base, self.proposals.confirmed_entries())

    def propose(
        self,
        fields: Mapping[str, Any],
        proposed_by: str,
        origin: ProposalOrigin,
        current: Catalog,
    ) -> ProposalRecord:
        with self.proposals.db.transaction():
            problems = proposal_problems(fields, current, taken=self._confirmed_ids())
            if problems:
                raise ProposalRefused(
                    "catalog_proposal_invalid",
                    "the proposed entry has problems: " + "; ".join(p.message for p in problems),
                    {"problems": [p.model_dump() for p in problems]},
                )
            return self.proposals.propose(proposed_entry(fields), proposed_by, origin)

    def confirm(self, proposal_id: str, reviewer: str, note: str = "") -> ProposalRecord:
        with self.proposals.db.transaction():
            record = self._pending(proposal_id)
            entry = record.proposal.entry
            problems = proposal_problems(
                _entry_fields(entry), self.base, taken=self._confirmed_ids()
            )
            if problems:
                taken = next((p for p in problems if p.code == "id_taken"), None)
                if taken is not None:
                    raise ProposalRefused(
                        "catalog_id_taken",
                        taken.message,
                        {"variable_id": entry.id},
                    )
                raise ProposalRefused(
                    "catalog_proposal_invalid",
                    "the proposed entry has problems: " + "; ".join(p.message for p in problems),
                    {"problems": [p.model_dump() for p in problems]},
                )
            reviewed = self.proposals.review(proposal_id, "confirmed", reviewer, note)
            merged = self.merged()
            if merged.catalog.get(entry.id) != entry or entry.id not in merged.catalog.local_ids:
                raise _unfit(entry, self.conflict_of(reviewed, merged))
        self._install(merged.catalog)
        return reviewed

    def reject(self, proposal_id: str, reviewer: str, note: str = "") -> ProposalRecord:
        with self.proposals.db.transaction():
            self._pending(proposal_id)
            return self.proposals.review(proposal_id, "rejected", reviewer, note)

    def withdraw(self, proposal_id: str, actor: str, reason: str) -> ProposalRecord:
        with self.proposals.db.transaction():
            self._pending(proposal_id)
            return self.proposals.withdraw(proposal_id, actor, reason)

    @staticmethod
    def shown_state(record: ProposalRecord, merge: MergeResult) -> ShownState:
        state = record.state
        if state != "confirmed":
            return state
        entry_id = record.proposal.entry.id
        if entry_id in merge.released:
            return "released"
        if CatalogDesk.conflict_of(record, merge) is not None:
            return "conflict"
        return "confirmed"

    @staticmethod
    def conflict_of(record: ProposalRecord, merge: MergeResult) -> CatalogConflict | None:
        """The merge's conflict for a confirmed proposal's entry, or None. An ``invalid`` clash
        left the entry out of the catalog; an ``id`` or ``alias`` clash kept it in effect."""
        if record.state != "confirmed":
            return None
        entry = record.proposal.entry
        mine = (entry.id, entry.defining_digest())
        return next((c for c in merge.conflicts if (c.variable_id, c.local_digest) == mine), None)

    def _confirmed_ids(self) -> frozenset[str]:
        return frozenset(e.id for e in self.proposals.confirmed_entries())

    def _pending(self, proposal_id: str) -> ProposalRecord:
        record = self.proposals.record(proposal_id)
        if record is None:
            raise ProposalRefused(
                "record_not_found",
                f"no catalog proposal {proposal_id}",
                {"record_kind": "catalog_proposal", "record_id": proposal_id},
            )
        if record.state != "pending":
            raise ProposalRefused(
                "catalog_proposal_not_pending",
                f"proposal {proposal_id} is {record.state}, not pending",
                {"proposal_id": proposal_id, "state": record.state},
            )
        return record
