# The tick never waits on network I/O: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan one task at a time. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The executor's once-a-second tick never waits on a notification channel, the external
heartbeat, the compute backend or a password hash, and a signal stop runs `runtime.stop()`.

**Architecture:** Slow I/O steps become single-flight background jobs (the backup pattern), each
run through `Runtime._guarded` under a time limit; remote calls get their own limits so a stuck
call is recorded and the work behind it moves on. scrypt runs in a two-thread pool; the database
stays on the loop. Shutdown moves into the app lifespan.

**Tech Stack:** Python 3.11+ asyncio, FastAPI/uvicorn, httpx, SQLite, pytest-asyncio (auto mode).

**Spec:** `docs/superpowers/specs/2026-11-23-tick-background-io-design.md`

## Global Constraints

- Python 3.11 and 3.13 on Ubuntu and macOS (CI matrix); `asyncio.timeout` is available.
- `src/growbridge/runtime.py` stays at or under 800 lines (`tests/test_runtime_size.py`).
- No new alert codes or i18n strings: background failures reuse `tick_step` with `{"step": name}`.
- Limits: job `outbox` 300 s, job `compute` 300 s, job `heartbeat` 60 s; each notification send
  30 s; each FirecREST control call 60 s; upload and download unlimited; at most 2 concurrent
  key derivations.
- Commit messages and the PR text are public: say what changed and why, never how to trigger it.
- Run tests with `.venv/bin/python -m pytest` from the worktree root; `ruff check` and
  `ruff format` must be clean before each commit.

## Review Focus

1. A tick while the previous job of the same name still runs must not start a second one (no
   double sends) — test in Task 1.
2. `runtime.stop()` with a job stuck mid-send returns promptly and the notification stays queued
   for the next start — test in Task 1.
3. A job that failed and later succeeds clears its `tick_step` alert — test in Task 1.
4. A correct login racing wrong ones from the same source still succeeds below the lockout — test
   in Task 4.
5. A slow but progressing download is not cut by the per-call limit — test in Task 3.

---

### Task 1: Background jobs for outbox, compute and heartbeat

**Files:**
- Create: `src/growbridge/runtime_background.py`
- Modify: `src/growbridge/runtime.py` (`Runtime` fields, `tick`, `stop`, new `settle`,
  `_check_health`; remove `_beat_due`, `_monitor_alerts`)
- Modify: `src/growbridge/runtime_heartbeat.py` (receives the heartbeat helpers)
- Modify: `tests/e2e/e2e_support.py` (`World.beat` settles), `tests/e2e/test_e2e_assembly.py`
  (step-order test), other tests that check a job's effect right after `runtime.tick()`
- Test: `tests/e2e/test_e2e_tick_io.py` (new), `tests/compute/test_compute_runtime.py`

**Interfaces:**
- Produces, in `runtime_background.py`:
  - `JOB_LIMITS: dict[str, float] = {"outbox": 300.0, "compute": 300.0, "heartbeat": 60.0}`
  - `async def within(limit: float, work: Awaitable[None]) -> None` — raises
    `TimeoutError(f"did not finish within {limit:g} s")` when the limit is reached.
  - `class Background` with `start(name: str, job: Callable[[], Awaitable[None]]) -> bool`
    (False while that name still runs), `running(name: str) -> bool`, `async settle() -> None`
    (waits for running jobs), `async close() -> None` (cancels, then waits).
- Produces on `Runtime`: field `background: Background`; `async def settle(self) -> None`;
  `def _in_background(self, name: str, step: Step) -> None` — starts
  `self._guarded(name, lambda: within(JOB_LIMITS[name], step()))` as job `name`.
- Produces in `runtime_heartbeat.py`: `beat_due(runtime, ok: bool) -> bool`,
  `async def send_beat(runtime, health: RunHealth) -> None` (beat, then the alerts that
  `_monitor_alerts` raised).
- `tick()` keeps its step table; a step whose name is in `JOB_LIMITS` is started with
  `_in_background` instead of awaited through `_guarded` (so a starter never resolves the job's
  alert). `_check_health` becomes synchronous and starts job `heartbeat`. `stop()` awaits
  `self.background.close()` before anything else.

- [ ] **Step 1: Write the failing tests** in `tests/e2e/test_e2e_tick_io.py` (use `world`; a
  `HangingChannel` whose `send` counts calls and awaits an `asyncio.Event` that is never set):
  - `test_a_channel_that_never_answers_does_not_hold_up_the_tick`: queue one notification;
    `await asyncio.wait_for(runtime.tick(), 2)` three times with an executor-tick counter wrapped
    on `runtime.executor.tick`; assert the counter is 3 and `channel.calls == 1` (Review Focus 1).
  - `test_a_heartbeat_that_never_answers_does_not_hold_up_the_tick`: `heartbeats_from_env` with an
    httpx `MockTransport` whose async handler never returns; `wait_for(runtime.tick(), 2)` returns.
  - `test_a_job_past_its_limit_raises_the_tick_step_alert_and_a_later_success_clears_it`:
    `monkeypatch.setitem(JOB_LIMITS, "outbox", 0.05)`; tick + settle → an open alert with
    `kind == "tick_step"` and `key == "outbox"`; release the channel's event, tick + settle → that
    alert is no longer open (Review Focus 3).
  - `test_stop_cancels_a_stuck_job_and_the_notification_stays_queued`: tick with a hanging
    channel, `await asyncio.wait_for(runtime.stop(), 2)`, then `runtime.outbox.status(...)` is
    `"pending"` (Review Focus 2; read the status before the databases close, or reopen).
  - In `tests/compute/test_compute_runtime.py`, `test_a_compute_call_that_never_answers_does_not_hold_up_the_tick`:
    the probe's setup (`FakeBackend.hold("status")`, submit, `clock.advance(120)`), then
    `await asyncio.wait_for(runtime.tick(), 2)` returns.
- [ ] **Step 2: Run them; expect failures** (`ImportError` for `JOB_LIMITS`, `TimeoutError` for
  the tick tests): `.venv/bin/python -m pytest tests/e2e/test_e2e_tick_io.py tests/compute/test_compute_runtime.py -q`
- [ ] **Step 3: Implement** `runtime_background.py`, the `Runtime` changes and the heartbeat move.
- [ ] **Step 4: Update callers:** `World.beat` awaits `runtime.settle()` after the tick; the
  step-order test expects `outbox` among the recorded calls only after `settle`; any other test
  that checks delivery, heartbeat requests or compute state straight after `runtime.tick()` awaits
  `runtime.settle()` first. Do not weaken any assertion.
- [ ] **Step 5: Run the full suite; expect all green** and `tests/test_runtime_size.py` passing.
- [ ] **Step 6: Commit** `fix: run notification delivery, the external heartbeat and compute recovery outside the tick`

### Task 2: A time limit on each notification send

**Files:** Modify `src/growbridge/observer/outbox.py` (`Outbox.deliver`, module docstring);
Test `tests/observer/test_observer_outbox.py`

**Interfaces:** Produces `SEND_LIMIT_SECONDS = 30.0` in `observer/outbox.py`, read at call time.

- [ ] **Step 1: Write the failing test** `test_a_send_that_does_not_answer_in_time_is_unknown_and_the_next_is_still_tried`:
  limit patched to 0.05; queue `e1` on a hanging channel and `e2` on a recording channel; after
  `await asyncio.wait_for(outbox.deliver(...), 2)`: `outbox.results("e1", ...) == ("unknown",)`
  and `outbox.status("e2", ...) == "accepted"`.
- [ ] **Step 2: Run it; expect `TimeoutError`** from the outer `wait_for`.
- [ ] **Step 3: Implement:** wrap each `send` in `asyncio.wait_for(..., SEND_LIMIT_SECONDS)`; a
  timeout is logged by type only and recorded `unknown` like any other raised error.
- [ ] **Step 4: Run the outbox and e2e notification tests; expect green.**
- [ ] **Step 5: Commit** `fix: give each notification send a time limit`

### Task 3: A time limit on FirecREST control calls

**Files:** Modify `src/growbridge/compute/firecrest.py` (`_call`, the upload and download call
sites); Test `tests/compute/test_compute_firecrest_backend.py`

**Interfaces:** Produces `CALL_LIMIT_SECONDS = 60.0`;
`_call(operation, call, failure=BackendError, *, transfer: bool = False)` — no limit when
`transfer`, else the module constant read at call time; on timeout raises
`failure(f"FirecREST {operation} did not answer within {limit:g} s")`.

- [ ] **Step 1: Write the failing tests:**
  - `test_a_control_call_that_never_answers_fails_at_its_limit`: limit patched to 0.05;
    `client.job_info` replaced by a coroutine that never returns;
    `pytest.raises(BackendError, match="did not answer")` around
    `asyncio.wait_for(backend.status("1001"), 2)`.
  - `test_a_slow_download_is_not_cut_by_the_call_limit` (Review Focus 5): limit 0.01,
    `client.chunk_size` and `client.chunk_delay` set so the download takes about 0.1 s; it
    completes with the expected file.
- [ ] **Step 2: Run them; expect the first to fail** with `TimeoutError` from the outer `wait_for`.
- [ ] **Step 3: Implement** the limit in `_call` and pass `transfer=True` for upload and download.
- [ ] **Step 4: Run `tests/compute`; expect green.**
- [ ] **Step 5: Commit** `fix: give FirecREST control calls a time limit`

### Task 4: Password hashing off the event loop

**Files:** Modify `src/growbridge/workbench/auth.py`, `src/growbridge/workbench/api.py`
(`login`, `reauth` routes), `src/growbridge/workbench/admin.py` (`add`, `secret` routes);
Test `tests/workbench/test_workbench_auth.py`, `tests/workbench/test_workbench_accounts.py`

**Interfaces:**
- `MAX_DERIVATIONS = 2`; a module-level `ThreadPoolExecutor(max_workers=MAX_DERIVATIONS,
  thread_name_prefix="growbridge-scrypt")` used through `loop.run_in_executor` (not the default
  executor, which backups and e-mail use).
- New async methods with the same parameters and results as their sync twins:
  `login_async`, `reauthenticate_async`, `add_async`, `reset_secret_async`. The sync methods stay.
- `_verify` splits into `_prepare(...)` (lock check, then the attempt is recorded in
  `login_failures`, then the row is read) and `_conclude(prepared, derived)` (compare; on success
  delete the pair's failures as today). Sync and async paths share both.

- [ ] **Step 1: Write the failing tests:**
  - `test_the_web_routes_derive_keys_off_the_event_loop` (HTTP, `bench`): patch
    `Operators._derive` with a wrapper that records whether `asyncio.get_running_loop()` succeeds
    in its thread; log in, re-authenticate, add an operator and reset a secret through the routes;
    every record is "no running loop".
  - `test_at_most_two_keys_are_derived_at_once`: wrapper sleeps 0.05 s and tracks the peak
    concurrency under a `threading.Lock`; six concurrent `login_async` calls with distinct names
    and sources; peak is 2.
  - `test_concurrent_wrong_attempts_never_exceed_the_lockout_count`: ten concurrent wrong
    `login_async` for `alice` from one source; exactly `MAX_FAILURES` are `bad_credentials`, the
    rest `login_locked`.
  - `test_a_correct_login_racing_wrong_ones_still_succeeds` (Review Focus 4): four wrong and one
    right, concurrent, one source; the right one returns a token.
- [ ] **Step 2: Run them; expect failures** (`AttributeError` for the async methods, the first
  test seeing a running loop).
- [ ] **Step 3: Implement** the split, the pool, the async methods and the route changes.
- [ ] **Step 4: Run `tests/workbench` and `tests/e2e`; expect green.**
- [ ] **Step 5: Commit** `fix: derive login keys off the event loop and count each attempt when it starts`

### Task 5: The pump hold records its measured length

**Files:** Modify `src/growbridge/control/service.py` (`_hold`); Test
`tests/control/test_control_planned_irrigation.py`

**Interfaces:** `_hold` returns `ran_seconds = max(seconds, elapsed)` when the wait times out and
`elapsed` when the cycle ends early, `elapsed` measured on the loop clock.

- [ ] **Step 1: Write the failing test** `test_a_hold_delayed_by_a_stalled_loop_records_the_longer_time`:
  wrap `rig.service.device.write` so that after the pump-on write it schedules
  `loop.call_later(PUMP_SECONDS / 2, time.sleep, 0.3)`; irrigate; assert
  `record.ran_seconds >= 0.3`. Change `test_a_full_run_records_the_seconds_it_ran` to
  `PUMP_SECONDS <= record.ran_seconds < PUMP_SECONDS + 1.0`.
- [ ] **Step 2: Run them; expect the new test to fail** (`ran_seconds == 0.02`).
- [ ] **Step 3: Implement** the measured length in `_hold` and its docstring.
- [ ] **Step 4: Run `tests/control`; expect green.**
- [ ] **Step 5: Commit** `fix: record how long a pump hold actually lasted`

### Task 6: `runtime.stop()` runs on SIGTERM and Ctrl-C

**Files:** Modify `src/growbridge/api.py` (`create_app`), `src/growbridge/cli.py`
(`_serve_auto_research`); Create `tests/serve_signal_child.py`; Test `tests/test_serve_signals.py`

**Interfaces:** `create_app(settings, bridge=None, workbench=None, on_shutdown:
Callable[[], Awaitable[None]] | None = None)`; the lifespan awaits `on_shutdown()` before
`bridge.stop()`. In `cli.py`, `async def _shutdown(runtime, tasks: list[asyncio.Task]) -> None`
cancels and gathers the tasks, then awaits `runtime.stop()`; passed as `on_shutdown` and called
again from the existing `finally`.

- [ ] **Step 1: Write the failing test** `test_a_signal_stop_runs_runtime_stop`, parametrised over
  SIGTERM and SIGINT: the child (`python -I tests/serve_signal_child.py <port> <marks>`) patches
  `growbridge.runtime.build_runtime` to return a stand-in runtime (`compute = None`, a bridge
  with async `start`/`stop`, `workbench()` returning an `APIRouter`, async `start`, `tick` and a
  `stop` that appends `stopped` to the marks file) and runs `cli._serve_auto_research` on a free
  loopback port; the parent waits for the port, sends the signal, and asserts `stopped` is in the
  marks within 20 s.
- [ ] **Step 2: Run it; expect both cases to fail** (no `stopped` mark).
- [ ] **Step 3: Implement** `on_shutdown` and `_shutdown`.
- [ ] **Step 4: Run it and `tests/compute/test_compute_serve.py`; expect green.**
- [ ] **Step 5: Commit** `fix: stop the runtime when the daemon is stopped by a signal`

### Task 7: Comments, full check, wiki impact

**Files:** docstrings and comments that describe the old behaviour (at least
`compute/service.py` `tick`, `runtime.py` tick section, `cli.py` `_tick_forever`,
`workbench/auth.py` module docstring); no edits under `docs/wiki/`.

- [ ] **Step 1:** `grep -rn` for sentences that say the tick awaits delivery, heartbeat or compute,
  or that the backend wait "does not block"; correct them.
- [ ] **Step 2:** Full suite, `ruff check`, `ruff format --check`; expect green.
- [ ] **Step 3:** Read (never edit) the local branch `docs/wiki-internals` with `git show` and list
  each Internals statement this change makes untrue, for the hand-over note.
- [ ] **Step 4: Commit** `docs: describe the tick's background jobs in code comments`
