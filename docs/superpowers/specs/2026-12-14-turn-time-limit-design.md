# A run's time limit also stops the rest of a turn's tool calls

Date: 2026-12-14. Status: approved by the researcher, 2026-12-14; amended the same day (see
**Deliverables after the cap**).
Follow-up M1 of the literature agent (ledger ruling R30, `.local/handover/2026-12-11-literature-agent-ledger.md`).

## Why

A role with `max_seconds` (today only the literature role, 600 s by default) is meant to stop
within its cap. The cap is checked only before a model call (`run_agent`, `out_of_time(turn)`),
but one model reply can carry many tool calls, which `_run_tools` runs one after another. Each
`fetch_source` is bounded on its own (`fetch_timeout_seconds`, 30 s by default; PDF text
extraction up to 60 s), yet nothing bounds how many a turn holds: fifteen fetches started at
9 min 59 s can carry a ten-minute run past thirty minutes. The researcher wants the cap to mean
what it says, and every stop to be traceable and replayable.

## Goals

- Once a run's deadline has passed, every further tool call of the run is refused with
  `time_limit` without running its handler, and the run then ends as a time-limited run does
  today.
- Each refusal is written to the trace, and a replay refuses exactly the calls the record
  refused, without running their handlers.

## Non-goals

- Cutting the model call or the tool call already under way when the deadline passes.
- A time limit on the in-process HTML parse (ledger M10, its own follow-up).
- Changing how a time-limited run ends (`end_of_run`: finished when it delivered, otherwise
  needs attention) or which roles have a cap.

## Anti-goals

- Half-done work: a handler cancelled midway (a source archived without its card, a transaction
  cut short) or a trace missing its last line.
- A replay that runs a handler the recorded run never ran, or reports a mismatch for a refusal
  the record holds.

## Approaches

- **A. A deadline gate in the toolset (chosen).** A thin wrapper around the role's toolset,
  inside the trace wrapper, refuses each call once the deadline has passed. Refusals are traced;
  replay can reproduce them from the record.
- **B. The same check in the loop.** `_run_tools` would skip calls itself; the refused calls never
  pass through the trace wrapper, so the trace lacks lines the model asked for and the replay
  cannot tell them apart.
- **C. Cancel the call in flight at the deadline.** A hard cap, but it produces exactly the
  half-done work and missing trace lines named under anti-goals.

## Design

**One deadline, two checks.** `Dispatcher._run` computes the run's deadline once from
`config.max_seconds` (as `_out_of_time` does now) and gives it to both the loop's check between
turns (unchanged) and a deadline wrapper around the toolset `_toolset` builds. The order is
`wrap(deadline_wrapper(self._toolset(...)))`, so `TracingToolset` records each refusal as an
ordinary tool line. Without a cap, or while replaying, there is no deadline and no wrapper.

**The refusal.** Before each call, once the clock has reached the deadline, the wrapper returns
the error result `Error: denied (time_limit): ...` with a reason naming the cap, the way
`Toolset` words any refusal, so `DENIED_PATTERN` reads the code `time_limit`. No handler runs.
The check also applies to the first call of a turn whose model call ended after the deadline: a
cap means nothing new starts once it has passed, except a deliverable (below). The refused call is an error, so it does not
count as a delivery and does not restrict web tools. The loop then ends the run with
`TIME_LIMIT` before the next model call. `gate` reports the same refusal, so the wrapper keeps the
whole toolset API (`schemas`, `reads_web`, `external`, `gate`, `call`) that the trace and replay
wrappers rely on.

**Replay.** Replay has no clock; it already stands in the recorded number of model calls for the
time check. In the same way, `ReplayToolset` treats a recorded tool line whose denied code is
`time_limit` as the clock's decision: the replay returns that refusal without calling the inner
toolset or its gate, and counts the step as the same. An older trace holds no such lines and
replays as before.

**What remains past the cap.** The model call under way when the deadline passes, plus the one
tool call under way (with today's limits about 90 s for a fetch), plus the HTML parse of M10.

**Docs.** The wiki page that describes the literature role's time limit says the cap now also
refuses the rest of a turn's calls, and the replay page says such refusals replay from the record.

**Tests.** A turn of three tool calls whose first call moves the fake clock past the deadline:
the second and third are refused with `time_limit`, their handlers never run, and the run ends
with `time_limit`; the trace holds all three lines. A reply that arrives after the deadline gets
every call refused. A role without `max_seconds` is unaffected. Replaying the first trace is clean
(no mismatch, no warning) and runs neither refused handler, for an internal and for an external
tool. An old trace without refusals replays unchanged.

**Deliverables after the cap** (the researcher's ruling, 2026-12-14, after the final review).
The role's deliverable tools that stay on the machine (`DELIVERABLES` in `run_end.py`, less those
`external`: the literature role's `propose_evidence_card` and `report_no_sources`, the planner's
`save_plan_draft`, the researcher's `freeze_dataset` and report) still run after the cap. Without
this, a reply that arrives after the cap and carries the run's card would be refused and a
finished run would need attention. A deliverable that reaches outside (`submit_compute_job`,
`fetch_compute_artifacts`) is refused like any other call. Replay is unchanged: a delivery that
ran is replayed by running it, a refusal from the record.

## Left to the builder

The wrapper's name and module, how the deadline is shared between the loop and the wrapper (one
small object or a callable), the exact refusal text, and where the tests live.
