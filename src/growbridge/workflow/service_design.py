"""The design steps of the workflow service: projects, protocols, rounds and run sheets.

``WorkflowService`` inherits them; they read its store, clock, control, access rules, catalog
and design-check recorder.
"""

import logging

from growbridge.archive.ids import new_id
from growbridge.archive.models import ResearchProtocol, RunSheet
from growbridge.planning.measurement_tasks import check_measurement_tasks
from growbridge.planning.treatment import check_treatment
from growbridge.ports import Actor, Finding
from growbridge.vocab.checks import check_protocol
from growbridge.vocab.curie import taxon_problems
from growbridge.workflow import denials
from growbridge.workflow.access import guard_project, guard_round, guard_sheet
from growbridge.workflow.permissions import require_kind
from growbridge.workflow.stage_places import place_of_new_stage
from growbridge.workflow.states import STAGE_TERMINAL, RoundState, StageState
from growbridge.workflow.store import RoundRow, StageRow

log = logging.getLogger(__name__)

S = StageState

DESIGNERS = ("operator", "workflow")
DRAFTERS = ("operator", "workflow", "model")
MODEL_DRAFTER = "planner"  # the one model role that files run sheets (``agents/roles.py``)


class DesignSteps:
    def create_project(self, name: str, actor: Actor) -> str:
        require_kind(actor, DESIGNERS)
        if not name.strip():
            raise denials.project_name_required()
        project_id = new_id("project")
        owner = actor.id if actor.kind == "operator" else None
        self.store.add_project(project_id, name, self.clock.now(), owner)
        return project_id

    def save_protocol(self, protocol: ResearchProtocol, actor: Actor) -> ResearchProtocol:
        require_kind(actor, DESIGNERS)
        if not self.store.has_project(protocol.project_id):
            message = f"unknown project {protocol.project_id}"
            raise denials.record_not_found("project", protocol.project_id, message)
        # a project the caller may not see answers exactly as one that does not exist
        unknown = denials.record_not_found(
            "project", protocol.project_id, f"unknown project {protocol.project_id}"
        )
        guard_project(self.access, actor, protocol.project_id, lambda: unknown)
        saved = self.store.protocol(protocol.id, protocol.version)
        if saved is None:
            before = self.store.protocol_variables_before(protocol.id, protocol.version)
            problems = check_protocol(protocol, self.catalog, before)
            if problems:
                raise denials.protocol_variables_invalid(protocol.id, protocol.version, problems)
            if problems := taxon_problems(protocol.crop_taxon, protocol.cultivar):
                raise denials.protocol_crop_taxon_invalid(protocol.id, protocol.version, problems)
            self._put_protocol_checked(protocol)
            return protocol
        if saved.digest() != protocol.digest():
            raise denials.protocol_version_exists(protocol.id, protocol.version)
        return saved

    def create_round(self, project_id: str, protocol_id: str, actor: Actor) -> str:
        require_kind(actor, DESIGNERS)
        guard_project(
            self.access, actor, project_id, lambda: denials.unknown("project", project_id)
        )
        protocol = self.store.latest_protocol(protocol_id, project_id)
        if protocol is None:
            raise denials.protocol_not_found(protocol_id, project_id)
        round_id = new_id("round")
        row = RoundRow(
            id=round_id,
            project_id=project_id,
            protocol_id=protocol.id,
            protocol_version=protocol.version,
            state=RoundState.DESIGNING,
        )
        self.store.add_round(row, self.clock.now())
        return round_id

    def submit_run_sheet(
        self, round_id: str, run_sheet: RunSheet, actor: Actor
    ) -> tuple[Finding, ...]:
        require_kind(actor, DRAFTERS)
        if actor.kind == "model" and actor.id != MODEL_DRAFTER:
            raise denials.drafter_only(MODEL_DRAFTER)
        rnd = self.store.round(round_id)
        guard_round(self.access, actor, self.store, round_id)
        if rnd.state not in (RoundState.DESIGNING, RoundState.STAGE_REVIEW) or rnd.awaiting_choice:
            raise denials.round_not_accepting_run_sheets(rnd)
        owner = (run_sheet.project_id, run_sheet.protocol_id, run_sheet.protocol_version)
        if owner != (rnd.project_id, rnd.protocol_id, rnd.protocol_version):
            kind = "project" if run_sheet.project_id != rnd.project_id else "protocol"
            message = "run sheet does not belong to this round's project and protocol"
            raise denials.run_sheet_mismatch(run_sheet.id, kind, message)
        self._check_experiment_owner(run_sheet)
        findings = self._findings(run_sheet, round_id)
        if any(finding.blocking for finding in findings):
            return findings
        stage = self.store.find_stage(run_sheet.stage_id)
        with self.db.transaction():  # the lock check and the stage insert are one step
            guard_sheet(self.access, run_sheet.project_id, run_sheet.device_id)
            if stage is None:
                self._add_stage(rnd, run_sheet)
            else:
                self._replace_run_sheet(rnd, stage, run_sheet)
            if rnd.state is RoundState.DESIGNING:
                self.store.update_round(round_id, state=RoundState.STAGE_REVIEW)
            self._record_check("run_sheet_submitted", run_sheet, findings)
        return findings

    def _check_experiment_owner(self, sheet: RunSheet) -> None:
        """An experiment id belongs to one project; its data is scoped by that ownership."""
        for stage in self.store.stages_in(S):
            if stage.experiment_id == sheet.experiment_id and stage.project_id != sheet.project_id:
                raise denials.not_this_project(sheet.project_id, sheet.experiment_id)

    def _findings(self, run_sheet: RunSheet, round_id: str) -> tuple[Finding, ...]:
        """The program checks, whether the sheet applies the treatment of ``round_id``, and
        whether it has a measurement task for the protocol's hand-measured variables (a hint)."""
        own = tuple(self.validate(run_sheet)) if self.validate else ()
        if not self.check_treatments:
            return own
        rnd = self.store.round(round_id)  # the round's protocol, whatever the sheet names
        protocol = self.store.protocol(rnd.protocol_id, rnd.protocol_version)
        if protocol is None:  # a round is only created for a saved protocol
            message = f"protocol {rnd.protocol_id} is not saved"
            raise denials.record_not_found("protocol", rnd.protocol_id, message)
        number = self.store.round_number(round_id)
        measured = check_measurement_tasks(run_sheet, protocol, self.catalog)
        return (*own, *check_treatment(run_sheet, protocol, number, self.catalog), *measured)

    def _check_experiment_round(self, rnd: RoundRow, sheet: RunSheet) -> None:
        """An experiment runs in one round, an aborted one included: its data could not be told
        apart otherwise. Only a new stage is checked: a stored stage keeps its experiment, so a
        stage an earlier version stored in this state can still get a corrected sheet."""
        for round_id in self.store.round_ids_of_experiment(sheet.experiment_id):
            if round_id != rnd.id:
                raise denials.experiment_of_another_round(sheet.experiment_id, round_id)

    def _check_stage_places(self, rnd: RoundRow) -> None:
        """A round takes one run sheet for each stage it has left. A stopped stage gives its
        place back; ``stages_done`` counts the ended and the skipped ones. A protocol without
        stages counts as one, as when a stage ends."""
        total = max(self.store.stage_total(rnd), 1)
        stages = self.store.stages_of_round(rnd.id)
        waiting = [stage.stage_id for stage in stages if stage.state not in STAGE_TERMINAL]
        if len(waiting) >= total - rnd.stages_done:
            raise denials.round_stages_full(rnd.id, total, waiting)

    def _add_stage(self, rnd: RoundRow, sheet: RunSheet) -> None:
        self._check_experiment_round(rnd, sheet)
        if self.store.run_sheet_digest(sheet.id, sheet.version) is not None:
            raise denials.run_sheet_version_in_use(sheet.id, sheet.version)
        self._check_stage_places(rnd)
        place = place_of_new_stage(self.store, rnd)
        if place is None:
            text = "the records of round %s do not say which protocol stage %s stands for"
            log.warning(text, rnd.id, sheet.stage_id)
        now = self.clock.now()
        self.store.put_run_sheet(sheet, rnd.id, now)
        self.store.add_stage(
            StageRow(
                stage_id=sheet.stage_id,
                round_id=rnd.id,
                project_id=sheet.project_id,
                experiment_id=sheet.experiment_id,
                device_id=sheet.device_id,
                run_sheet_id=sheet.id,
                run_sheet_version=sheet.version,
                state=S.PENDING_REVIEW,
                state_at=now,
                recovery_number=self.control_for(sheet.device_id).recovery_number(),
                protocol_stage=place,
            )
        )

    def _replace_run_sheet(self, rnd: RoundRow, stage: StageRow, sheet: RunSheet) -> None:
        """A new version while waiting for review voids the approval of the old one (App. B)."""
        if stage.round_id != rnd.id:  # another round's stage: say nothing about it
            raise denials.stage_id_in_use(stage.stage_id)
        if stage.state is not S.PENDING_REVIEW:
            raise denials.run_sheet_needs_switch(stage)
        bound = (stage.project_id, stage.experiment_id, stage.device_id)
        if (sheet.project_id, sheet.experiment_id, sheet.device_id) != bound:
            # rights follow the sheet's device while checks read the stage row: keep them equal
            raise denials.run_sheet_rebinds_stage(stage.stage_id)
        current = self._sheet(stage)
        if sheet.version == current.version:
            if sheet.digest() != current.digest():
                raise denials.run_sheet_version_conflict(sheet.id, sheet.version)
            return
        if sheet.version < current.version:
            message = f"run sheet v{sheet.version} is older than v{current.version}"
            raise denials.run_sheet_too_old(sheet.id, sheet.version, current.version, message)
        if self.store.run_sheet_digest(sheet.id, sheet.version) is not None:
            raise denials.run_sheet_version_in_use(sheet.id, sheet.version)
        now = self.clock.now()
        self.store.put_run_sheet(sheet, rnd.id, now)
        self.store.void_approvals(stage.stage_id, now)
        self.store.update_stage(stage, run_sheet_id=sheet.id, run_sheet_version=sheet.version)

    def revalidate(self, stage_id: str) -> tuple[Finding, ...]:
        """Re-check a stage waiting for review; an approval that no longer fits is voided."""
        stage = self.store.stage(stage_id)
        if stage.state is not S.PENDING_REVIEW:
            message = f"stage {stage_id} is {stage.state.value}"
            raise denials.stage_not_awaiting_approval(stage, message)
        sheet = self._sheet(stage)
        findings = self._findings(sheet, stage.round_id)
        approval = self.store.valid_approval(stage_id)
        broken = any(finding.blocking for finding in findings)
        if approval is not None and (broken or self._approval_problem(approval, stage, sheet)):
            self.store.void_approvals(stage_id, self.clock.now())
        return findings
