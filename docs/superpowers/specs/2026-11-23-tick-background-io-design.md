# The tick never waits on network I/O (design, 2026-11-23)

> **Note (as built).** Two parts of this design moved to follow-ups, each in its own pull request:
> the pump-hold measurement (its goal, the "Pump hold" section and its test) and the stop by
> signal (its goal, the "Shutdown" section and its test). The heartbeat is a tick step of its own,
> `heartbeat`, right after `health`, not a job started by the health step. `Runtime.stop()` closes
> the background jobs, and it runs only after the shutdown hook has waited for a running
> irrigation's pump-off.

## Why

`Runtime.tick` runs once a second and carries the device-safety work: the executor's protection
rules, the pump watchdog and stage recovery. The same tick also delivered notifications, sent the
external heartbeat and polled the compute backend, one step after another, so a slow or
unreachable remote service delayed the next executor tick by as long as it took to give up, and a
remote call with no time limit could stop it altogether. Separately, the password hash of a web
login ran on the event loop that also times the pump hold, and a stop by signal skipped the
runtime's own shutdown.

## Goals

- The executor's tick never waits for a notification channel, the external heartbeat or the
  compute backend.
- Every remote call made on the runtime's behalf has a time limit, and a call that hits it is
  recorded the way a failed call already is, so the work behind it still makes progress.
- The password hash of a login, re-authentication or admin secret change runs off the event loop.
- A pump hold records how long it actually lasted.
- `runtime.stop()` runs when the daemon is stopped by SIGTERM or Ctrl-C.

Non-goals: no change to what gets sent, retried or alerted; no new alert codes; no change to the
compute submit, upload or download paths that an operator starts from the web console.

## Approaches considered

1. **A time limit on each tick step.** Smallest change, but while a channel is down the executor
   still waits up to the sum of the limits on every tick, and a limit shorter than one send
   cancels it before its outcome is recorded, so that message never backs off.
2. **Slow I/O out of the tick (chosen).** The tick starts these jobs and returns; at most one of
   each runs at a time. This is the pattern `runtime_backup.py` already uses for backups.
3. **Two loops** (device steps and the rest). Protects the executor, but a stuck channel still
   delays the heartbeat and compute recovery behind it.

## Design

**Background jobs** (`runtime_background.py`, new). A job has a name, a coroutine factory and a
time limit. `start` does nothing while the previous job of that name is still running. A job runs
inside `Runtime._guarded`, so a failure raises the same `tick_step` alert as a failing step does
today and a later success resolves it; reaching the limit cancels the job and counts as a failure
(`TimeoutError`, "did not finish within N s"). `Runtime.settle()` waits for running jobs (tests,
diagnostics); `Runtime.stop()` cancels them before closing anything else.

| Job | Started by the tick step | Limit of the whole job | Limit of each remote call |
| --- | --- | --- | --- |
| `outbox` | `outbox` | 300 s | each send 30 s; a send that hits it is recorded `unknown` and backs off |
| `compute` | `compute` | 300 s | FirecREST control calls 60 s, raised as `BackendError` and recorded on the attempt; upload and download keep no limit |
| `heartbeat` | `health` (the health check itself stays in the tick) | 60 s | the channel's own 10 s request timeout |

The order of the remaining tick steps is unchanged. Because one `tick()` no longer delivers by
itself, tests that check delivery call `runtime.settle()` after the tick.

**Login hashing** (`workbench/auth.py`). The key derivation runs in a worker thread, at most two
at once; reading and writing the database stays on the event loop, because the SQLite connection
is shared without a lock. The four web routes use new async methods; the synchronous methods stay
for the CLI, scripts and tests. With the hash off the loop, concurrent attempts could all pass the
lockout check before any records its failure, so an attempt is counted as a failure when it
starts, and a success clears the failures of that name and source as it does now.

**Pump hold** (`control/service.py` `_hold`). `ran_seconds` is the time measured on the event
loop's clock in every case, also when the hold ran its full length.

**Shutdown** (`cli.py`, `api.py`). `create_app` takes an optional shutdown callback that the
lifespan awaits before it stops the bridge; uvicorn runs the lifespan shutdown before it re-raises
the signal. `_serve_auto_research` passes a callback that cancels the tick and model-role tasks and
then calls `runtime.stop()`; the existing `finally` calls the same idempotent callback for other
exits. This also stops the tick before the bridge closes.

**Size.** `runtime.py` is capped at 800 lines by a test, so the heartbeat helpers move to
`runtime_heartbeat.py`.

## Tests (each fails on the code before this change)

- A channel whose send never returns: `runtime.tick()` returns and the executor ticks; the job
  later raises its `tick_step` alert (limits shortened in the test).
- A heartbeat that never answers: same.
- The outbox records a send that hits its limit as `unknown` and still tries the next message.
- A compute backend call that never answers: `runtime.tick()` returns; a FirecREST control call
  raises `BackendError` at its limit.
- Login, re-authentication and admin secret changes derive the key off the event-loop thread, at
  most two at once; concurrent wrong attempts for one name never exceed the lockout count.
- A pump hold delayed by a stalled loop records the longer, measured time.
- In a child process, SIGTERM and SIGINT both reach `runtime.stop()`.

## Left to the builder

Names of constants and helpers, how the tests shorten limits, and test fixtures.
