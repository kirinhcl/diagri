# Turn Time Limit Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Once a run's `max_seconds` has passed, every further tool call of the run is refused with `time_limit`, traced, and replayed from the record.

**Architecture:** One `RunDeadline` per run, made in `Dispatcher._run`, feeds both the loop's existing check between turns and a new `TimeLimitedToolset` wrapper placed inside the trace wrapper. `ReplayToolset` returns a recorded `time_limit` refusal without calling the inner toolset.

**Tech Stack:** Python 3.11/3.13, pytest (asyncio auto mode), ruff.

**Spec:** `docs/superpowers/specs/2026-12-14-turn-time-limit-design.md`

## Global Constraints

- Branch `feat/turn-time-limit` (from main 829d9503). Never push without the researcher's word.
- Tests: `PYTHONPATH=src ../../../.venv/bin/pytest <paths>` (bare pytest, no xdist); lint `../../../.venv/bin/ruff check --no-cache src tests` and `ruff format --check --no-cache src tests`.
- CI runs Python 3.11 and 3.13: no 3.12+ syntax.
- Refusal content starts `Error: denied (time_limit): ` so `replay.DENIED_PATTERN` reads `time_limit` (`loop.TIME_LIMIT`).
- No handler runs for a refused call, live or in replay. The call already under way is never cancelled.
- Commit messages: `<type>: <description>` ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. The model reply itself arrives after the deadline: every call of that turn is refused, not just the second onward (Task 1 test).
2. A refused web-reading call must not restrict the run (`reads_web` + error result leaves write tools visible) (Task 1 test).
3. A recorded refusal of an external tool (`fetch_source`) replays without the handler and without a `GATE_OPENED` note (Task 2 test).
4. An old trace without refusals replays exactly as before; the existing `test_dispatch_time_limit.py` tests stay green unchanged (Task 2 run).
5. A role without `max_seconds`, and every replay, gets no wrapper at all (Task 1 test asserts every call runs).

---

### Task 1: The deadline gate in live runs

**Files:**
- Create: `src/growbridge/agents/time_limit.py`
- Modify: `src/growbridge/agents/dispatch.py` (`_run` ~:393-436, `_out_of_time` ~:438-446)
- Modify: `tests/dispatch/test_replay.py:316-320` (add the wrapper to the API test)
- Test: `tests/dispatch/test_dispatch_time_limit.py`
- Docs: `docs/wiki/en/Configuration-Reference.md:89`, `docs/wiki/zh-CN/Configuration-Reference.md:89`, `docs/wiki/en/The-Five-Agents.md:151` and its zh-CN row

**Interfaces:**
- Produces: `RunDeadline` (frozen dataclass: `clock: Any`, `at: float` monotonic, `seconds: float`; `@classmethod start(cls, clock, seconds: float) -> RunDeadline`; `passed(self) -> bool` is `clock.monotonic() >= at`).
- Produces: `time_limit_refusal(name: str, seconds: float) -> ToolOutcome` with content `f"Error: denied (time_limit): the run's {seconds:g} s time limit has passed; this call was not made"`, `is_error=True`.
- Produces: `TimeLimitedToolset(inner, deadline: RunDeadline)` with `names`, `schemas`, `reads_web`, `external` delegated; `gate` and `call` return `time_limit_refusal` once `deadline.passed()`, else delegate.

- [ ] **Step 1: Write the failing tests** in `tests/dispatch/test_dispatch_time_limit.py`, reusing `slow_validate`, `capped` and `record`:
  - `test_the_rest_of_a_turn_is_refused_once_the_time_limit_has_passed`: one `tool_reply` with three `validate_run_sheet` calls (ids c1, c2, c3), `slow_validate(env, 61)`, `capped(env)` (60 s). Assert the trace has three tool lines; line 1 `is_error` False; lines 2 and 3 `is_error` True and content starts `"Error: denied (time_limit): "`; the handler ran once (count calls in a wrapped handler); `trace.end["stop_reason"] == "time_limit"`; `len(client.requests) == 1`.
  - `test_a_reply_that_arrives_after_the_time_limit_has_every_call_refused`: a client whose `create` advances `env.clock` by 61 s before returning a reply with two calls; both tool lines are `time_limit` refusals and no handler ran.
  - `test_a_refused_web_call_leaves_the_write_tools_offered`: literature role capped, `literature_deps`; the first call advances the clock past the cap, the second is `fetch_source`; the refused `fetch_source` outcome is an error and the run's `web_restricted` is False.
  - `test_a_role_without_max_seconds_runs_every_call`: same three-call reply, roles without `max_seconds`; all three lines succeed.
- [ ] **Step 2: Run them, expect FAIL** (lines 2 and 3 currently succeed).
  Run: `PYTHONPATH=src ../../../.venv/bin/pytest tests/dispatch/test_dispatch_time_limit.py -q`
- [ ] **Step 3: Implement `time_limit.py`** as in Interfaces; import `TIME_LIMIT` from `growbridge.agents.loop` for the code in the message.
- [ ] **Step 4: Wire it in `Dispatcher._run`.** Replace `_out_of_time(config, model_calls, replaying)` with `_deadline(config, model_calls, replaying) -> RunDeadline | None` (None when `model_calls is not None`, `replaying`, or `config.max_seconds is None`) and `_out_of_time(model_calls, deadline) -> Callable[[int], bool] | None` (`turn > model_calls` when replaying by count, `deadline.passed()` when a deadline exists, else None). Build the toolset as `wrap(TimeLimitedToolset(inner, deadline) if deadline else inner)`, the deadline made once before both uses.
- [ ] **Step 5: Add `TimeLimitedToolset` to the tuple in `test_toolset_wrappers_offer_the_whole_toolset_api`.**
- [ ] **Step 6: Run the time-limit, replay and agent tests, expect PASS.**
  Run: `PYTHONPATH=src ../../../.venv/bin/pytest tests/dispatch/test_dispatch_time_limit.py tests/dispatch/test_replay.py tests/agents -q`
- [ ] **Step 7: Docs.** In the `max_seconds` row (en, zh-CN) say that once the cap has passed the run's remaining tool calls are refused with `time_limit` (the call under way finishes) and no further model call is made; same sentence in the The-Five-Agents limits row (en, zh-CN).
- [ ] **Step 8: Lint and commit** `feat: once a run's time limit has passed its remaining tool calls are refused`.

### Task 2: Replay refuses what the record refused

**Files:**
- Modify: `src/growbridge/agents/replay.py` (`ReplayToolset.call` ~:293-326)
- Test: `tests/dispatch/test_dispatch_time_limit.py`
- Docs: `docs/wiki/en/Configuration-Reference.md:89` (the replay sentence) and zh-CN, `docs/wiki/en/CLI-Reference.md:73` and zh-CN

**Interfaces:**
- Consumes: `TIME_LIMIT` from `loop`; the existing `_denied_code(content) -> str | None` in `replay.py`.

- [ ] **Step 1: Write the failing tests:**
  - `test_a_turn_cut_by_the_time_limit_replays_clean`: record the three-call run of Task 1, replay it with `make_for(fresh)` on `fresh_env`; assert `report.stopped is None`, every step `same`, `report.warnings == ()`, the handler counter in the replay's tools stayed at 1, `report.replayed_end.params == {"stop_reason": "time_limit"}`.
  - `test_a_refused_external_call_replays_without_its_handler`: a literature run whose `search_papers` (FakePapers) advances the clock past the cap and whose second call is `fetch_source`; replay with `ExplodingPapers` and a fetcher that raises if called; assert both steps `same`, no step note equals `GATE_OPENED`, exit code 0.
- [ ] **Step 2: Run them, expect FAIL** (the internal step runs its handler in replay and differs).
- [ ] **Step 3: Implement in `ReplayToolset.call`:** after the name matches, when the recorded line `is_error` and `_denied_code(line["content"]) == TIME_LIMIT`, the outcome is the recorded refusal (`ToolOutcome(name=name, content=line["content"], is_error=True)`), `ran` is that outcome, note is empty, external is as recorded; the inner toolset and its gate are not called; the step is appended and compared as any other.
- [ ] **Step 4: Run, expect PASS**, plus the whole `tests/dispatch` and `tests/e2e/test_e2e_trace_replay.py tests/e2e/test_e2e_literature_replay.py tests/test_trace_cli.py`.
- [ ] **Step 5: Docs.** The replay sentence (Configuration-Reference en/zh-CN, CLI-Reference en/zh-CN) adds: a tool call the record shows refused for `time_limit` is refused again without running.
- [ ] **Step 6: Full suite, lint, commit** `feat: a replay refuses the calls the record refused for the time limit`.
  Run: `PYTHONPATH=src ../../../.venv/bin/pytest -q -p no:cacheprovider`
