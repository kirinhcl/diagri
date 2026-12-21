from test_dispatch_researcher import RecordingSandbox, _experiment, _payload

from growbridge.archive.models import EvidenceCard
from growbridge.research.sandbox import SandboxResult

# --- evidence and local analysis -------------------------------------------------------------


async def test_query_evidence_filters_cards_from_the_archive(env):
    for number, claim in enumerate(("lettuce likes 200 umol light", "basil likes warmth")):
        env.archive.add_evidence(
            EvidenceCard(id=f"card-{number}", source_class="handbook", citation="H", claim=claim)
        )

    body = _payload(await env.invoke("researcher", "query_evidence", text="lettuce"))

    assert [card["id"] for card in body["cards"]] == ["card-0"]


async def test_local_analysis_runs_only_through_the_sandbox_and_is_exploratory(env):
    task = env.task("researcher")
    snapshot_id = _experiment(env, 1, 5.0)
    sandbox = RecordingSandbox()
    deps = env.make_deps(sandbox=sandbox)

    outcome = await env.invoke(
        "researcher",
        "run_local_analysis",
        deps,
        task_id=task.id,
        snapshot_id=snapshot_id,
        script="print(1)",
    )

    body = _payload(outcome)
    assert body["label"] == "exploratory" and body["exit_code"] == 0
    script, snapshot_dir, _out, _timeout = sandbox.calls[0]
    assert snapshot_dir == env.archive.root / "snapshots" / snapshot_id
    assert script.read_text() == "print(1)" and script.is_relative_to(env.work_root)
    assert body["files"] == ["result.txt"]
    assert body["files_total"] == 1 and body["files_truncated"] is False
    assert body["stopped_by"] is None


async def test_local_analysis_caps_the_files_list_and_says_it_cut_it(env):
    from growbridge.agents.handlers_researcher import MAX_LISTED_FILES

    task = env.task("researcher")
    snapshot_id = _experiment(env, 1, 5.0)
    total = MAX_LISTED_FILES + 5

    class ManyFilesSandbox:
        def run(self, script, snapshot_dir, out_dir, timeout):
            for n in reversed(range(total)):
                (out_dir / f"f{n:05d}.txt").write_text("x")
            return SandboxResult(0, "", "", False)

    deps = env.make_deps(sandbox=ManyFilesSandbox())

    body = _payload(
        await env.invoke(
            "researcher",
            "run_local_analysis",
            deps,
            task_id=task.id,
            snapshot_id=snapshot_id,
            script="print(1)",
        )
    )

    assert body["files"] == [f"f{n:05d}.txt" for n in range(MAX_LISTED_FILES)]
    assert body["files_total"] == total and body["files_truncated"] is True


async def test_local_analysis_names_the_limit_that_stopped_the_script(env):
    task = env.task("researcher")
    snapshot_id = _experiment(env, 1, 5.0)

    class StoppedSandbox:
        def run(self, script, snapshot_dir, out_dir, timeout):
            return SandboxResult(-1, "", "[sandbox] stopped: memory", False, "memory")

    deps = env.make_deps(sandbox=StoppedSandbox())

    body = _payload(
        await env.invoke(
            "researcher",
            "run_local_analysis",
            deps,
            task_id=task.id,
            snapshot_id=snapshot_id,
            script="print(1)",
        )
    )

    assert (body["exit_code"], body["timed_out"], body["stopped_by"]) == (-1, False, "memory")


async def test_local_analysis_without_a_sandbox_is_an_error_result(env):
    task = env.task("researcher")
    snapshot_id = _experiment(env, 1, 5.0)

    outcome = await env.invoke(
        "researcher",
        "run_local_analysis",
        task_id=task.id,
        snapshot_id=snapshot_id,
        script="print(1)",
    )

    assert outcome.is_error and "sandbox" in outcome.content


async def test_local_analysis_refuses_an_unknown_snapshot(env):
    task = env.task("researcher")
    sandbox = RecordingSandbox()
    deps = env.make_deps(sandbox=sandbox)

    outcome = await env.invoke(
        "researcher",
        "run_local_analysis",
        deps,
        task_id=task.id,
        snapshot_id="snap-none",
        script="print(1)",
    )

    assert outcome.is_error and not sandbox.calls
