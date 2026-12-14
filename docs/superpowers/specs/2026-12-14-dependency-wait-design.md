# A task waiting on a dependency says so, and a stuck literature task reaches a person

Date: 2026-12-14. Status: approved by the researcher, 2026-12-14; amended the same day (see
**Deadline at the claim**).
Follow-up T9 of the literature agent (ledger ruling R30, `.local/handover/2026-12-11-literature-agent-ledger.md`).

## Why

`depends_on` holds a task (in practice a planner task) until every task it names has ended
(`ENDED_STATES`: done, needs attention, needs review, ended). A dependency that never ends keeps
the dependent "in progress" with no signal anywhere. The researcher wants no state that silently
stalls: a person must be able to see why a task is not running, and a task that cannot finish
must be handed to a person.

## Where it stalls today

- Ordinary failures already end a dependency: an unconfigured role, a model error, a time limit
  or a refusal moves the literature task to `needs_attention`, which counts as ended, so the
  planner goes ahead and its dependency context says so.
- The one silent case is a run that dies with the process (crash or restart during the run).
  The trigger is already claimed, so the dispatcher never runs the task again
  (`Dispatcher._claim_trigger`), and only audits have a deadline for `TaskBoard.expire` to act on.
  The literature task stays `in_progress` forever, and so does every task waiting on it.
- `get_task_status` and the workbench task table show id, role, state and question; neither says
  what a task waits for.

## Goals

1. A waiting task's status names the dependencies it still waits for: `get_task_status` and the
   workbench project page's task table.
2. A literature task that never ends is handed to a person through the existing deadline path.

## Non-goals

- Deadlines for planner or researcher tasks used as dependencies. Their runs have no wall-clock
  cap to derive a deadline from; `waiting_for` still makes their waiting visible.
- Running a claimed task again after a crash.
- Changing `ENDED_STATES` or what the dependent is told (`dependency_context` is unchanged).
- A separate alert on the waiting task.

## Anti-goals

- A literature run that is still legitimately working is expired by a deadline that is too short.
- Text a dependency's model wrote (question, reply, label) reaching the dependent or its status:
  `waiting_for` carries ids, enums and a time only, as `dependency_context` does.

## Approaches

- **A. Show the wait only.** `waiting_for` in both views. Cheap, but nobody learns of a stuck
  dependency unless they look.
- **B. Alert after a set wait, keep waiting.** Adds an alert type and a tick check but changes no
  state; the person alerted cannot act, because a stuck dependency is `in_progress` and the
  existing retry and end actions apply only to `needs_attention`.
- **C. Give literature tasks a deadline (chosen by the researcher, 2026-12-14), plus A's
  visibility.** Reuses `TaskBoard.expire`, the `task_deadline` alert and retry/end. Costs: the
  planner then goes ahead without the literature (its context says the dependency needs
  attention), and a literature task still queued when model roles have been off past its
  deadline expires too.

## Design

**Deadline.** A literature task made by `create_research_task` or `delegate_task` gets
`deadline = now + literature run cap + 50 minutes`: one hour at the default 600 s cap, at most
1 h 50 min at the configured maximum of 3600 s, so the deadline always outlasts one run plus a
queue. The runtime computes the allowance from `literature_role(settings)` and hands it to the
tools through `Deps` (a new field, `None` meaning no deadline, as in tests and while literature
search is off). At expiry the existing path runs: `needs_attention`, the `task_deadline` warning,
retry or end by a person. A retry keeps `RETRY_DEADLINE_SECONDS` (a day); the comment saying only
audits have a deadline is updated.

**Deadline at the claim** (the researcher's ruling, 2026-12-14, after the final review; it
replaces the creation-time deadline above). Runs are serial, so a request that creates several
literature tasks (one per crop and topic) could see the later ones pass a creation-time deadline
while still queued: a false `task_deadline` warning, and a planner going ahead without its
literature. The deadline now starts when the dispatcher claims the run: `claim time + run cap +
50 minutes` (`LITERATURE_DEADLINE_MARGIN` in `dispatch.py`), written to the task just before the
claim row (the board and the claims live in different databases, so a crash between the two
leaves an early deadline, never a claimed task without one). A queued literature task has no
deadline and never expires; its wait still shows in `waiting_for`. A task with a deadline (a
retry) keeps it. A literature task claimed by a version without deadlines gets one the next time
the loop offers it. The allowance no longer travels through `Deps`.

**Expiry during a run.** If a literature task waits in the queue long enough to expire while its
run is under way, `Dispatcher._end` finds it no longer in progress and records nothing; the cards
it proposed still reach the planner, because `dependency_context` reads them from the archive by
task id. No follow-up reaches the orchestrator in that case. Accepted: the 50-minute queue
allowance makes it rare.

**What the wait looks like.** `TaskBoard.waiting_for(task)` returns the dependencies of a task
that have not ended, in `depends_on` order; `ready_tasks` and it share one definition of "ended".

- `get_task_status` adds `waiting_for`: for an `in_progress` task, one entry per unended
  dependency `{task_id, owner_role, state, deadline}` (the deadline in the reporting time zone the
  models are shown times in, `null` when there is none); an empty list otherwise.
- The workbench project route adds `waiting_for` to each listed task (one batched query), and the
  task table gets a "Waiting for" column, with English and Chinese strings:

  ```
  Question                    Owner role  State        Waiting for
  Draft the light series...   Planner     In progress  Literature agent · In progress
                                                       handed to a person at 14:32  [ids ▸]
  Find PAR targets for...     Literature  In progress  —
  ```

**Docs.** The-Five-Agents (en, zh-CN) currently says a dependency that never ends holds the task
"until its own deadline, with no alert of its own"; it is rewritten to describe the literature
deadline and `waiting_for`. API-Reference describes the new fields.

**Tests.** A literature task gets the deadline from the cap, and none when the allowance is
`None`; a planner or researcher task gets none; a stuck literature task expires to
`needs_attention` with the `task_deadline` alert and its dependent then becomes ready;
`get_task_status` lists only unended dependencies and an empty list once they end;
`waiting_for` never carries the dependency's question; the project route returns `waiting_for`.

## Left to the builder

Helper and field names, how the route batches its query, which existing helper formats the
deadline, how a dependency id that no longer exists is shown (`ready_tasks` already treats it as
not ended), and where the tests live.

## Calls made in this design (approved with the design)

1. The deadline is the literature cap plus 50 minutes, not a flat hour.
2. The allowance reaches the tools through `Deps`.
3. `waiting_for` is added to `get_task_status` only, not to every task in `get_project_state`.
4. `waiting_for` shows the dependency's deadline, so a reader knows when it will reach a person.
5. A retried literature task keeps the general one-day retry deadline.
6. Expiry during a run is accepted as a rare case rather than handled.
