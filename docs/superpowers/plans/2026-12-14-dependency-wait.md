# Dependency Wait Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A task's status and the workbench name the dependencies it still waits for, and a literature task that never ends is handed to a person by a deadline.

**Architecture:** `TaskBoard.waiting_for` is the one definition of "still waiting", shared by `ready_tasks`, `get_task_status` and the workbench project route. Literature tasks get `deadline = now + literature cap + 50 min` at creation, so the existing `TaskBoard.expire` / `task_deadline` alert path hands a stuck one to a person.

**Tech Stack:** Python 3.11/3.13, pytest, ruff; workbench ES modules tested with `node --test tests/web/*.test.mjs`.

**Spec:** `docs/superpowers/specs/2026-12-14-dependency-wait-design.md`

## Global Constraints

- Branch `feat/dependency-wait-visible` (from main 829d9503). Never push without the researcher's word.
- Tests: `PYTHONPATH=src ../../../.venv/bin/pytest <paths>` (bare pytest, no xdist); `node --test tests/web/*.test.mjs`; lint `../../../.venv/bin/ruff check --no-cache src tests` and `ruff format --check --no-cache src tests`.
- CI runs Python 3.11 and 3.13: no 3.12+ syntax.
- Queue allowance: 50 minutes (3000 s). Deadline = literature `max_seconds` + 3000 s; no deadline when the cap is unset or literature search is off.
- `waiting_for` entries carry ids, enums and a time only: never a dependency's question, reply or label.
- Commit messages: `<type>: <description>` ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. A repeated `delegate_task` with the same trigger returns the stored task with its first deadline, not a new one (Task 2 test).
2. A dependency in an active state that is not `in_progress` (e.g. `computing`) is still waited for and listed (Task 1 test).
3. `[roles.literature] max_seconds` set explicitly unset (null) gives no deadline rather than a crash (Task 2 test).
4. A task no longer `in_progress` (ended by a person while its dependency is open) shows `waiting_for: []` (Task 3 test).
5. A dependency id that no longer exists shows its id with no role or state, and the page still renders (Task 1 and Task 4 tests).

---

### Task 1: `TaskBoard.waiting_for`

**Files:**
- Modify: `src/growbridge/workflow/tasks.py` (`ready_tasks` ~:189-199; the `RETRY_DEADLINE_SECONDS` comment ~:50)
- Test: `tests/tasks/test_tasks_ready.py`

**Interfaces:**
- Produces: `Waiting` (frozen dataclass in `tasks.py`: `task_id: str`, `owner_role: str | None`, `state: str | None`, `deadline: float | None`; role and state None for an id with no task).
- Produces: `TaskBoard.waiting_for(self, tasks: Sequence[ResearchTask]) -> dict[str, tuple[Waiting, ...]]`: one entry per given task id; for an `in_progress` task, its dependencies not in `ENDED_STATES`, in `depends_on` order; `()` for any other task. One query for all dependency ids.
- `ready_tasks` keeps its signature and returns the open tasks whose `waiting_for` entry is empty.

- [ ] **Step 1: Write the failing tests:**
  - `test_waiting_for_lists_unended_dependencies_in_order`: deps `a` (in progress, `deadline=1000.0`), `b` (done), `c` (computing); `plan` depends on `("c", "a", "b")`; `waiting_for([plan])[plan.id]` equals `(Waiting("c", "literature", "computing", None), Waiting("a", "literature", "in_progress", 1000.0))`.
  - `test_waiting_for_names_a_missing_dependency_by_id_only`: a task depending on `"gone"` gives `(Waiting("gone", None, None, None),)`.
  - `test_a_task_that_is_not_in_progress_waits_for_nothing`: `plan` moved to needs attention while `a` is open gives `()`.
  - `test_ready_tasks_and_waiting_for_agree`: for a mix of tasks, `ready_tasks(roles)` equals the open tasks with an empty `waiting_for` entry.
- [ ] **Step 2: Run, expect FAIL** (`waiting_for` undefined). Run: `PYTHONPATH=src ../../../.venv/bin/pytest tests/tasks -q`
- [ ] **Step 3: Implement** `Waiting`, `waiting_for` and the `ready_tasks` change; rewrite the retry comment to say audits and literature tasks have deadlines.
- [ ] **Step 4: Run `tests/tasks tests/dispatch/test_dispatch_dependencies.py`, expect PASS.**
- [ ] **Step 5: Lint and commit** `feat: the task board says which dependencies a task still waits for`.

### Task 2: A deadline on literature tasks

**Files:**
- Modify: `src/growbridge/agents/handlers_common.py:34-54` (`Deps`)
- Modify: `src/growbridge/agents/handlers_orchestrator.py` (`create_task` ~:232, `delegate` ~:250)
- Modify: `src/growbridge/runtime_agents.py` (constants ~:41-44, `role_tools` Deps ~:74-92)
- Test: `tests/dispatch/test_dispatch_dependencies.py`, `tests/test_runtime_task_deadline.py`, `tests/agents/test_runtime_literature.py`
- Docs: `docs/wiki/en/The-Five-Agents.md:41` and `docs/wiki/zh-CN/The-Five-Agents.md:41`

**Interfaces:**
- Produces: `Deps.literature_deadline_seconds: float | None = None` (how long a literature task may stay open before a person is asked; None: no deadline).
- Produces: `runtime_agents.LITERATURE_QUEUE_SECONDS = 3000.0` and `literature_deadline_seconds(settings: Settings) -> float | None` (`literature_role(settings).max_seconds + LITERATURE_QUEUE_SECONDS`, None when that cap is None).
- `role_tools` passes `literature_deadline_seconds(settings) if settings.literature_search else None`.
- In the orchestrator handlers, a task whose owner role is `literature` gets `deadline = deps.clock.now() + deps.literature_deadline_seconds` when the allowance is set; every other task keeps `deadline=None`.

- [ ] **Step 1: Write the failing tests:**
  - `test_a_delegated_literature_task_gets_a_deadline_from_the_cap`: `literature_deps(env, tmp_path, literature_deadline_seconds=3600.0)`; the stored task's `deadline == env.clock.now() + 3600.0`. Same for `create_research_task` (`test_a_created_literature_task_gets_a_deadline_too`).
  - `test_a_planner_task_gets_no_deadline` and `test_no_allowance_means_no_deadline` (`literature_deadline_seconds=None`).
  - `test_a_repeated_request_keeps_the_first_deadline`: delegate, advance the clock 60 s, delegate again with the same trigger; the returned task's deadline is the first one.
  - In `tests/agents/test_runtime_literature.py`: `literature_deadline_seconds(settings)` is `3600.0` by default (600 + 3000), `6600.0` with `max_seconds = 3600`, and None with `max_seconds` explicitly null.
  - In `tests/test_runtime_task_deadline.py`: `test_a_stuck_literature_task_is_handed_to_a_person_and_frees_its_dependent`: a claimed literature task with a deadline and a planner task depending on it; advance past the deadline; `expire_tasks(runtime)` moves the literature task to `needs_attention`, raises one `task_deadline` alert for it, and `ready_tasks({"planner"})` now holds the planner task.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** the field, the constant and function, the wiring, and the deadline in both handlers (one private helper shared by `create_task` and `delegate`).
- [ ] **Step 4: Run the files above plus `tests/dispatch tests/agents`, expect PASS.**
- [ ] **Step 5: Docs.** Replace the sentence "A dependency that never ends holds the task until its own deadline, with no alert of its own." (en) and its zh-CN twin with: a literature task has a deadline of its run cap plus 50 minutes (one hour by default); a task it holds back shows the dependencies it waits for in `get_task_status` and on the project page; at the deadline the literature task goes to a person (`needs_attention`, `task_deadline` alert) and the task it held back then runs, told so.
- [ ] **Step 6: Lint and commit** `feat: a literature task that never ends is handed to a person at its deadline`.

### Task 3: `get_task_status` names what a task waits for

**Files:**
- Modify: `src/growbridge/agents/handlers_orchestrator.py` (`task_status` ~:275)
- Test: `tests/dispatch/test_dispatch_dependencies.py`
- Docs: `docs/wiki/en/API-Reference.md:327` and `docs/wiki/zh-CN/API-Reference.md:327`

**Interfaces:**
- Consumes: `TaskBoard.waiting_for`, `Waiting` (Task 1); `handlers_common.local_time(epoch, timezone)`.
- Produces: `get_task_status` result gains `"waiting_for": [{"task_id", "owner_role", "state", "deadline"}]` with `deadline` as `local_time(w.deadline, deps.timezone)` (None stays None).

- [ ] **Step 1: Write the failing tests:**
  - `test_task_status_names_the_dependencies_still_open`: a literature task with a deadline and a planner task depending on it, delegated below the running orchestrator task; `waiting_for == [{"task_id": lit.id, "owner_role": "literature", "state": "in_progress", "deadline": local_time(lit.deadline, "UTC")}]`.
  - `test_task_status_waits_for_nothing_once_the_dependency_ended`: after the literature task is done, `waiting_for == []`.
  - `test_task_status_never_shows_a_dependency_question`: the dependency's question text does not occur anywhere in the result's `waiting_for`.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** in `task_status`.
- [ ] **Step 4: Run `tests/dispatch`, expect PASS.**
- [ ] **Step 5: Docs.** The `get_task_status` rows (en, zh-CN) add "and, while it waits, the dependencies it waits for (id, role, state, deadline)".
- [ ] **Step 6: Lint and commit** `feat: get_task_status names the dependencies a task waits for`.

### Task 4: The project page shows the wait

**Files:**
- Modify: `src/growbridge/workbench/reads.py` (project route ~:415-420)
- Modify: `src/growbridge/web/workbench/pages/project.js` (`tasksTable` ~:71-79)
- Modify: `src/growbridge/web/workbench/i18n/en.js`, `src/growbridge/web/workbench/i18n/zh.js` (near `project.tasks.owner` :206)
- Modify: `tests/web/fixtures/project.json` (give a task a `waiting_for`)
- Test: `tests/workbench/test_workbench_reads.py`, `tests/web/project-page.test.mjs`

**Interfaces:**
- Consumes: `TaskBoard.waiting_for`, `Waiting` (Task 1).
- Produces: each task in `GET /wb/projects/{id}` gains `"waiting_for": [{"task_id", "owner_role", "state", "deadline"}]`, `deadline` as epoch seconds or null.
- Produces: i18n keys `project.tasks.waiting` ("Waiting for" / "等待") and `project.tasks.handedAt` ("to a person at {time}" / "{time} 交给人").

- [ ] **Step 1: Write the failing tests:**
  - `test_project_detail_names_what_each_task_waits_for` (Python): a project with a literature task (deadline set) and a planner task depending on it; the planner's `waiting_for == [{"task_id": lit.id, "owner_role": "literature", "state": "in_progress", "deadline": lit.deadline}]`; the literature task's is `[]`.
  - `"the task table shows what a task waits for"` (node): with the fixture's waiting task, the fourth cell of its row contains the zh role label, the zh state label and `"交给人"`; a task without a wait shows `"—"`.
  - `"a dependency with no task shows its id"` (node): a `waiting_for` entry with `owner_role` and `state` null renders the id in the tech details and does not throw.
- [ ] **Step 2: Run, expect FAIL.** Run: `PYTHONPATH=src ../../../.venv/bin/pytest tests/workbench/test_workbench_reads.py -q` and `node --test tests/web/project-page.test.mjs`
- [ ] **Step 3: Implement** the route (one `waiting_for` call for the listed tasks), the column (role label, state pill, `handedAt` with `timeText(ctx, deadline)` when there is one, ids in `techDetails`; `"—"` when empty) and both i18n files.
- [ ] **Step 4: Run both, plus `node --check` on the changed JS, expect PASS.**
- [ ] **Step 5: Full suite, lint, commit** `feat: the project page shows which dependencies a task waits for`.
  Run: `PYTHONPATH=src ../../../.venv/bin/pytest -q -p no:cacheprovider` and `node --test tests/web/*.test.mjs`
