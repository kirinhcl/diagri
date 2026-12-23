"""Row models of the workflow store: one stage, one round, and the duplicate-event signal.

Re-exported from ``growbridge.workflow.store``; import them from there.
"""

from growbridge.archive.models import Model
from growbridge.workflow.states import RoundState, StageState


class DuplicateEvent(Exception):
    """The event id was already recorded; the transaction that tried again rolls back."""


class StageRow(Model):
    stage_id: str
    round_id: str
    project_id: str
    experiment_id: str
    device_id: str
    run_sheet_id: str
    run_sheet_version: int
    state: StageState
    prior_state: StageState | None = None
    right_number: int | None = None
    care_right: int | None = None
    manual_right: int | None = None
    manual_operator: str | None = None
    started_at: float | None = None
    paused_at: float | None = None
    state_at: float
    end_pending: bool = False
    onsite_checked: bool = False
    recovery_number: int
    rev: int = 0
    care_released: bool = False  # a greenhouse release took this stage's care away for good
    protocol_stage: int | None = None  # its place in the protocol, from 1; None: not known


class RoundRow(Model):
    id: str
    project_id: str
    protocol_id: str
    protocol_version: int
    state: RoundState
    stages_done: int = 0
    awaiting_choice: str | None = None
    snapshot_id: str | None = None
    report_artifact_id: str | None = None
