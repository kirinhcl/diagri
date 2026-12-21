"""The researcher's remote compute tools: submission, and reads scoped to the task's project."""

import json

import pytest
from dispatch_helpers import call, result_blocks, script_calls

from growbridge.compute import refusals as compute_refusals
from growbridge.compute.backend import JobTemplate
from growbridge.compute.service import ComputeService
from growbridge.ports import Denied
from growbridge.sim.compute import FakeBackend
from growbridge.sim.llm import ScriptedClient
from growbridge.workflow.states import TaskState

COMPUTE_READS = ["get_compute_job", "fetch_compute_artifacts"]
UNKNOWN = ("state", "record_not_found")


def _payload(outcome) -> dict:
    assert not outcome.is_error, outcome.content
    return json.loads(outcome.content)


class FakeCompute:
    def __init__(self):
        self.submitted = []

    async def submit_compute_job(self, task_id, submitter, template_id, params, inputs):
        self.submitted.append((task_id, submitter, template_id, dict(params), dict(inputs)))

        class Attempt:
            id, phase, task_state, error = "att-1", "queued", TaskState.REMOTE_QUEUED, ""

        return Attempt()


async def test_missing_compute_yields_error_results_and_the_loop_continues(env):
    task = env.task("researcher")
    client = ScriptedClient(
        script_calls(
            call("submit_compute_job", task_id=task.id, template_id="t1", params=[], inputs=[]),
            call("get_compute_job", call_id="c2", task_id=task.id, attempt_id="att-1"),
            call("fetch_compute_artifacts", call_id="c3", task_id=task.id, attempt_id="att-1"),
        )
    )

    run = await env.dispatcher(client).run_task(task.id)

    assert run is not None and run.stop_reason == "end_turn"
    assert all(block["is_error"] for block in result_blocks(client))
    assert env.tasks.get(task.id).state is TaskState.NEEDS_ATTENTION  # nothing published


async def test_compute_submission_for_another_roles_task_is_refused(env):
    task = env.task("planner")
    compute = FakeCompute()
    deps = env.make_deps(compute=compute)

    outcome = await env.invoke(
        "researcher",
        "submit_compute_job",
        deps,
        task_id=task.id,
        template_id="phenotype",
        params=[],
        inputs=[],
    )

    assert outcome.is_error and not compute.submitted


async def test_compute_submission_is_made_as_the_researcher_role(env):
    task = env.task("researcher")
    compute = FakeCompute()
    deps = env.make_deps(compute=compute)

    body = _payload(
        await env.invoke(
            "researcher",
            "submit_compute_job",
            deps,
            task_id=task.id,
            template_id="phenotype",
            params=[{"name": "threads", "value": 4}, {"name": "mode", "value": "fast"}],
            inputs=[{"name": "snapshot", "ref": "snap-1"}],
        )
    )

    assert body["attempt_id"] == "att-1"
    expected = (task.id, "researcher", "phenotype", {"threads": 4, "mode": "fast"})
    assert compute.submitted == [(*expected, {"snapshot": "snap-1"})]


async def test_compute_input_claiming_another_submitter_is_rejected(env):
    compute = FakeCompute()
    deps = env.make_deps(compute=compute)

    outcome = await env.invoke(
        "researcher",
        "submit_compute_job",
        deps,
        task_id="t",
        template_id="x",
        params=[],
        inputs=[],
        submitter="operator",
    )

    assert outcome.is_error and not compute.submitted


class ScopedCompute(FakeCompute):
    """Attempts by id, each made under a task; records every read that reached the service."""

    def __init__(self, owners: dict[str, str]):
        super().__init__()
        self.owners = owners
        self.reads = []

    def attempt_task(self, attempt_id, submitter):
        if attempt_id not in self.owners:
            raise compute_refusals.attempt_not_found(attempt_id)
        return self.owners[attempt_id]

    async def get_compute_job(self, attempt_id, submitter):
        self.reads.append(("get", attempt_id, submitter))

        class Attempt:
            id, phase, task_state, error = attempt_id, "queued", TaskState.REMOTE_QUEUED, ""

        return Attempt()

    async def fetch_compute_artifacts(self, attempt_id, submitter, out_dir):
        self.reads.append(("fetch", attempt_id, submitter))
        return {"result.txt": "sha"}


@pytest.mark.parametrize("tool", COMPUTE_READS)
async def test_a_compute_job_of_another_project_reads_as_unknown(env, tool):
    """Also one whose task is gone: neither reaches the service or writes a folder."""
    own = env.task("researcher")
    other_project, _ = env.other_project()
    foreign = env.task_in(other_project, "researcher", "ev-b")
    compute = ScopedCompute({"att-foreign": foreign.id, "att-dangling": "removed-1"})
    deps = env.make_deps(compute=compute)

    async def refusal(attempt_id: str):
        return await env.refusal("researcher", tool, deps, task_id=own.id, attempt_id=attempt_id)

    unknown = await refusal("att-none")
    for attempt_id in ("att-foreign", "att-dangling"):
        refused = await refusal(attempt_id)
        assert (refused.code, refused.reason) == (unknown.code, unknown.reason) == UNKNOWN
        assert refused.params == {"record_kind": "attempt", "record_id": attempt_id}
        assert not (env.work_root / "compute" / attempt_id).exists()
    assert compute.reads == []


@pytest.mark.parametrize("tool", COMPUTE_READS)
async def test_a_compute_job_of_the_tasks_project_is_read(env, tool):
    own = env.task("researcher")
    earlier = env.task("researcher", "ev-earlier")  # another task, same project
    compute = ScopedCompute({"att-1": earlier.id})
    deps = env.make_deps(compute=compute)

    body = _payload(await env.invoke("researcher", tool, deps, task_id=own.id, attempt_id="att-1"))

    assert body["attempt_id"] == "att-1"
    assert [(kind, submitter) for kind, _, submitter in compute.reads] == [
        (tool.split("_")[0], "researcher")
    ]


class CountingBackend(FakeBackend):
    def __init__(self):
        super().__init__()
        self.balance_value = 100.0
        self.calls = []

    async def status(self, job_id):
        self.calls.append(("status", job_id))
        return await super().status(job_id)

    async def fetch(self, job_id, out_dir, max_bytes):
        self.calls.append(("fetch", job_id))
        return await super().fetch(job_id, out_dir, max_bytes)


async def _service_with_a_job(env, task_id: str):
    """The real compute service, with one job submitted under ``task_id``."""
    backend = CountingBackend()
    template = JobTemplate(
        id="segment", version=1, script="s.sh", parameters={}, max_cpu_hours=1, max_storage_gb=1
    )
    members = {"researcher": "csc_researcher"}
    service = ComputeService(env.db, env.clock, backend, [template], members, 10.0, 10.0)
    service.input_guard = lambda task, ref: None
    service.set_task_budget(task_id, 1.0, 1.0)
    await service.refresh_balance()
    attempt = await service.submit_compute_job(task_id, "researcher", "segment", {}, {})
    return service, backend, attempt.id


@pytest.mark.parametrize("tool", COMPUTE_READS)
async def test_the_compute_service_names_the_task_of_an_attempt_without_a_backend_call(env, tool):
    own = env.task("researcher")
    other_project, _ = env.other_project()
    foreign = env.task_in(other_project, "researcher", "ev-b")
    service, backend, attempt_id = await _service_with_a_job(env, foreign.id)
    deps = env.make_deps(compute=service)

    assert service.attempt_task(attempt_id, "researcher") == foreign.id
    refused = await env.refusal("researcher", tool, deps, task_id=own.id, attempt_id=attempt_id)

    assert (refused.code, refused.reason) == UNKNOWN
    assert backend.calls == [] and not (env.work_root / "compute" / attempt_id).exists()
    with pytest.raises(Denied) as unknown:
        service.attempt_task("att-none", "researcher")
    assert (unknown.value.code, unknown.value.reason) == UNKNOWN


async def test_a_job_of_the_tasks_project_is_read_through_the_real_service(env):
    own = env.task("researcher")
    earlier = env.task("researcher", "ev-earlier")
    service, backend, attempt_id = await _service_with_a_job(env, earlier.id)
    deps = env.make_deps(compute=service)

    body = _payload(
        await env.invoke(
            "researcher", "get_compute_job", deps, task_id=own.id, attempt_id=attempt_id
        )
    )

    assert body["attempt_id"] == attempt_id and backend.calls == [("status", "job-1")]


class ManyArtifactsCompute(ScopedCompute):
    """Fetches return ``count`` artifacts, named in reverse order."""

    def __init__(self, owners: dict[str, str], count: int):
        super().__init__(owners)
        self.count = count

    async def fetch_compute_artifacts(self, attempt_id, submitter, out_dir):
        return {f"f{n:05d}.txt": "sha" for n in reversed(range(self.count))}


async def _fetch_body(env, count: int) -> dict:
    own = env.task("researcher")
    deps = env.make_deps(compute=ManyArtifactsCompute({"att-1": own.id}, count))
    return _payload(
        await env.invoke(
            "researcher", "fetch_compute_artifacts", deps, task_id=own.id, attempt_id="att-1"
        )
    )


async def test_fetched_artifacts_list_is_capped_and_says_it_was_cut(env):
    from growbridge.agents.handlers_researcher import MAX_LISTED_FILES

    total = MAX_LISTED_FILES + 5

    body = await _fetch_body(env, total)

    assert body["files"] == [f"f{n:05d}.txt" for n in range(MAX_LISTED_FILES)]
    assert body["files_total"] == total and body["files_truncated"] is True


async def test_a_few_fetched_artifacts_are_all_listed(env):
    body = await _fetch_body(env, 3)

    assert body["files"] == ["f00000.txt", "f00001.txt", "f00002.txt"]
    assert body["files_total"] == 3 and body["files_truncated"] is False
