from pathlib import Path

from growbridge.workflow.service import WorkflowService

SERVICE = Path(__file__).resolve().parents[2] / "src" / "growbridge" / "workflow" / "service.py"


def test_workflow_service_stays_within_800_lines():
    assert len(SERVICE.read_text().splitlines()) <= 800


def test_the_moved_steps_are_still_methods_of_the_workflow_service():
    for name in (
        "create_project",
        "save_protocol",
        "create_round",
        "submit_run_sheet",
        "_check_experiment_owner",
        "_findings",
        "_add_stage",
        "_replace_run_sheet",
        "revalidate",
        "approve",
        "_approval_for",
        "revoke_approval",
        "_voider",
        "_approval_problem",
        "current_approval",
        "renewable_approval",
        "_check_approval",
        "choose_after_stop",
        "abort_round",
        "mark_snapshot_frozen",
        "mark_report_published",
        "start_stage",
        "_check_still_free",
        "_require_device_free",
        "_check_startable",
        "_release_care",
        "_drop_dead_care",
    ):
        assert callable(getattr(WorkflowService, name))


def test_the_start_path_lives_in_its_own_module():
    from growbridge.workflow.service_start import StartSteps

    assert WorkflowService.start_stage is StartSteps.start_stage
    assert WorkflowService._check_startable is StartSteps._check_startable


def test_moved_names_stay_importable_from_the_service_module():
    from growbridge.workflow import service, service_design, service_rounds

    assert service.DESIGNERS is service_design.DESIGNERS
    assert service.DRAFTERS is service_design.DRAFTERS
    assert service.MODEL_DRAFTER is service_design.MODEL_DRAFTER
    assert service.Choice is service_rounds.Choice
