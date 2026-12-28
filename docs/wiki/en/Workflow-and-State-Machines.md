# Workflow and state machines

[简体中文](../zh-CN/Workflow-and-State-Machines.md)

This page is for anyone who needs to know why a round, a stage or a research task is in the state it is in, and what can move it. It shows the three state machines, says who may trigger each transition, and explains the rules that keep repeated and late events from doing harm.

> **Status.** The transitions below are the ones in the code and its tests, run against the simulated AC5 only. Some have no entry point in the running daemon yet; the text says which. See [Status and known limitations](Status-and-Known-Limitations.md).

## Three machines, one owner

A **round** is one pass from a goal to a report. A **stage** is one execution segment of a round, governed by one run sheet. A **research task** is one piece of work for a model role. They are modelled separately because they move for different reasons: a lost link can pause a stage while a task is still analysing last week's data.

Only the workflow service changes them: `WorkflowService` in [`workflow/service.py`](../../../src/growbridge/workflow/service.py) for rounds and stages, `TaskBoard` in [`workflow/tasks.py`](../../../src/growbridge/workflow/tasks.py) for tasks. The state names are in [`workflow/states.py`](../../../src/growbridge/workflow/states.py), and their Chinese labels are in the [Glossary](Glossary.md).

## Round

```mermaid
stateDiagram-v2
    [*] --> designing: round created
    designing --> stage_review: first run sheet submitted
    stage_review --> stage_running: stage started
    stage_running --> stage_review: stage ended, more stages left
    stage_running --> data_verification: last stage ended
    stage_running --> stage_review: stage stopped, operator chooses redo or next
    stage_running --> data_verification: stage stopped, operator chooses verify
    stage_review --> data_verification: stage stopped before it ran, operator chooses verify
    stage_running --> stage_review: stage sent back to review after a recovery number change
    data_verification --> analysis: snapshot frozen
    analysis --> delivered: report published
    delivered --> [*]
    aborted --> [*]
    note right of aborted : Reached from every state that is not final, by abort_round
```

| Transition | Trigger | Who |
| --- | --- | --- |
| new → `designing` | `create_round` | operator or workflow identity |
| `designing` → `stage_review` | the first `submit_run_sheet` without blocking findings | operator, workflow identity or model role |
| `stage_review` → `stage_running` | `start_stage` succeeds | operator or workflow identity |
| `stage_running` → `stage_review` or `data_verification` | a stage reaches `ended`; the protocol's stage list decides which | executor event |
| after a stage is `stopped` | `choose_after_stop` with `redo`, `next`, `verify` or `abort` | operator |
| `stage_running` → `stage_review` | a stage leaves `recovery_check` after a recovery number change | runtime |
| `data_verification` → `analysis` | `mark_snapshot_frozen`, called by `freeze_dataset` when the snapshot is complete and verifies | researcher |
| `analysis` → `delivered` | `mark_report_published`, called by `publish_research_report` when the report is final | researcher |
| every state that is not final → `aborted` | `abort_round` | operator |

A stopped stage does not move the round by itself. It only marks the round as waiting for the operator's choice, and no run sheet can be submitted until the choice is made (`round_effect` in [`workflow/store.py`](../../../src/growbridge/workflow/store.py)). The reason: after a stop, only a person knows whether the data so far is still worth analysing.

**A round and its live stages.** A stage is under way while it is `running`, `paused`, `manual` or in `recovery_check`; a draft that a restart sent to `recovery_check` is not.

- `approve` and `start_stage` are accepted only while the round is in `stage_review` with no choice open. Both look at the round again in the transaction that saves the change, because a start waits on the device before it. The start then also checks again that no other stage on the device, of any round, is under way. For a start, another stage's draft that is in `recovery_check` after a restart counts too, although it is not under way: the start is refused until that draft has been checked. A start refused in that transaction gives its new rights back, and the earlier stage's care is issued again on the next tick.
- While a stage is under way, the round does not move past it: `redo`, `next` and `verify` are refused, `freeze_dataset` and `publish_research_report` for that round are refused before they create anything (a mark that still arrives is recorded as `dropped`), and another stage's return to review leaves the round where it is. Nothing stops the stage on the operator's behalf. Stopping a stage and aborting the round are not refused for this. An abort hands back every right of the round first, including one that a start or resume already on its way saves meanwhile.
- A round takes one run sheet for each stage it has left: a new stage is refused once the stages that have not finished fill the protocol's number of stages less `stages_done`. A stopped stage does not count, and a new version of a waiting stage is not limited. `redo` is refused once every stage is done.
- Each stage stores which stage of the protocol its run sheet stands for (`protocol_stage`, from 1). The workflow writes it once, when the sheet is filed: the first place that no unfinished, ended or skipped stage holds. A redone stage therefore gets the same place again. `next` skips only the stage named in `awaiting_choice`; any other stopped stage gives its place back and is done again. `stages_done` only counts, and neither is worked out from the other: when the records do not add up, the place stays empty and the run sheet is filed all the same. Stages from before this was stored have a place only where the order of the run sheets proves it. Nothing that writes to the device reads the place, and no model can set it.
- The executor governs the stage under way whatever its round (`WorkflowStore.active`). Data from older versions may hold such a stage in a finished round: a person can resume it, take it over, hand it back, switch its run sheet or stop it, but the system does not resume it by itself. Stages that have ended or wait for review do not come back this way, so care still stops when a round is delivered.

## Stage

```mermaid
stateDiagram-v2
    [*] --> pending_review: run sheet submitted
    pending_review --> running: started with a valid approval
    running --> paused: operator pauses, or a pause event
    paused --> running: operator resumes, device matches
    paused --> running: auto_resume, after an outage, stale readings, a restart or a confirmed pump-off
    running --> manual: operator takes over
    paused --> manual: operator takes over
    manual --> running: operator hands back
    running --> recovery_check: old writes, pump-off or end actions unconfirmed
    paused --> recovery_check: old writes or pump-off unconfirmed
    manual --> recovery_check: old writes or pump-off unconfirmed
    pending_review --> recovery_check: restart or recovery number change
    recovery_check --> paused: checked, was running or paused
    recovery_check --> manual: checked, was manual
    recovery_check --> pending_review: checked, was pending review or recovery number changed
    running --> ended: end condition met, end actions confirmed
    paused --> stopped: longest wait expired, run sheet says stop
    ended --> [*]
    stopped --> [*]
    note right of stopped : Also reached from every state that is not final, by stop_stage or abort_round
```

A restart or a recovery number change also sends `running`, `paused` and `manual` stages to `recovery_check`; the diagram shows that edge only once.

| Transition | Trigger | Who |
| --- | --- | --- |
| new → `pending_review` | `submit_run_sheet` creates the stage | operator, workflow identity or model role |
| stays `pending_review` | `approve` records an approval; a newer run sheet version voids the old one | `approve`: operator with a re-authentication (a login counts for its 8 hours) |
| `pending_review` → `running` | `start_stage`: round in `stage_review` with no choice open, valid approval, no safety conflict, no pump interlock, no other live stage on the device | operator or workflow identity |
| `running` → `paused` | `pause_stage` | operator or observer identity |
| stays `paused` | `pause_stage` while the pause may end by itself: from then on only a person resumes the stage (see "Automatic resume") | operator or observer identity |
| `running` → `paused` | `DISCONNECT_AFFECTS`, `READINGS_STALE`, `EXTERNAL_CHANGE`, `CLOCK_ANOMALY`, `RESULT_UNKNOWN`, `RULE_PAUSE`, `ALERT_PAUSE` | executor event; `ALERT_PAUSE` comes from the observer |
| `paused` → `running` | `resume_stage`: valid approval, device control on when the run sheet writes, no interlock, no unsettled action; the device matches the run sheet, or the pause is one that ends by itself and the differences are put back and recorded (see "Automatic resume"). When only the device capabilities outdated the approval, the operator confirms its renewal for the same run sheet (`renew_approval`, with a re-authentication, which the login covers); the renewal is saved with the transition and recorded as the intervention `approval_renewed`. The automatic resume never renews | operator |
| `paused` → `running` | `auto_resume`: the pause came from an outage, stale readings, a restart, or a `pump_off_unconfirmed` recovery whose pump-off the read-back and the edge both confirmed, and the conditions held for a stable window | the runtime (`runtime_auto.py`), no operator |
| `running`, `paused` → `manual` | `takeover` | operator |
| `manual` → `running` | `handback`: the checks of `resume_stage` first (valid approval or a confirmed renewal as for resume, device control on when the run sheet writes, no interlock, no unsettled action); a refusal, for example `controls_disabled`, leaves the stage `manual`; the differences to the run sheet are listed and can be recorded as an intervention | operator |
| `running`, `paused`, `manual` → `recovery_check` | `TRANSPORT_UNCONFIRMED`, `PUMP_OFF_UNCONFIRMED`; from `running` also `END_ACTIONS` not confirmed | executor event |
| every state that is not final → `recovery_check` | process start, recovery number change | runtime |
| `recovery_check` → `paused`, `manual` or `pending_review` | the exit conditions hold | runtime, every tick for every stage in `recovery_check`; operator with `record_onsite_check` |
| `running` → `paused`; `manual` → `recovery_check` | `right_lost`: an operation stopped halfway and took the stage's write right with it (see below) | runtime, every tick (`rights` step) |
| `running` → `ended` | `END_CONDITION_MET`, then `END_ACTIONS` confirmed | executor event |
| `paused` → `stopped`, or stays `paused` | `MAX_WAIT_EXPIRED`; the run sheet's `on_expiry` decides | executor event |
| every state that is not final → `stopped` | `stop_stage`, `abort_round`; from `pending_review` also `revoke_approval` | operator |
| `running`, `paused` keep their state | `switch_run_sheet`: a new version with new write rights | operator with a re-authentication (a login counts for its 8 hours) |

Write rights move with the state. Entering `running` grants a new stage right. `paused` revokes it and keeps the care right. `manual` revokes both and grants a manual right. `recovery_check` revokes all three. `ended` revokes the stage right and keeps the care right until the next stage starts. Each change is a `Plan`: hand the old rights over first, grant the new ones, then save the state and its history row in one transaction (`_apply`, `_commit`). What a right is, is on [Control and safety model](Control-and-Safety-Model.md).

The hand-over and the save are separate writes, so a refused or cancelled operation can leave a stage that names a dead right: it looks `running` and can write nothing. The tick step `rights` ([`workflow/settle_rights.py`](../../../src/growbridge/workflow/settle_rights.py)) looks for that. Once a stage, unchanged, names a dead right on two ticks in a row, a `running` stage pauses and a `manual` one enters `recovery_check`, from where the same operator gets a new manual right. Both record the event `right_lost`; the stage never resumes by itself from such a pause, and the longest wait of the run sheet still applies (`on_expiry = "stop"` then stops it). The second tick leaves the executor time to report its own event again. A dead care right is forgotten, and `restore_care` grants a new one, also to a `running` or `paused` stage.

A lock that another program already holds on the workflow database does not lead here: every operation looks at it directly before it hands a right back, and is refused with nothing changed. Only a lock that begins during a hand-over does. The stage then writes nothing until the lock ends, because `right_lost` cannot be saved before that either.

Ending takes two events on purpose. `END_CONDITION_MET` only marks the stage as `end_pending`; the executor then carries out the run sheet's end actions under the stage right it still holds. Only `END_ACTIONS` with `confirmed` true ends the stage. If the end actions cannot be confirmed, the device is in an unknown state, so the stage goes to `recovery_check` instead.

## Research task

```mermaid
stateDiagram-v2
    [*] --> in_progress: task created
    in_progress --> remote_queued: remote job submitted
    remote_queued --> computing: job running
    computing --> fetching: job finished
    fetching --> in_progress: artifacts fetched
    remote_queued --> reconcile: submission uncertain
    computing --> reconcile: receipt uncertain
    reconcile --> in_progress: rechecked and resubmitted
    reconcile --> ended: abandoned, with a reason
    in_progress --> needs_review: confirmatory report with open questions
    needs_review --> done: reviewed
    in_progress --> done: run finished
    in_progress --> needs_attention: model failed, budget or deadline reached
    needs_attention --> in_progress: scope widened
    needs_attention --> ended: ended, with a reason
    done --> [*]
    ended --> [*]
    note right of needs_attention : Also reached from remote_queued, computing, fetching, reconcile and needs_review
```

The diagram is the table `_ALLOWED` in `workflow/tasks.py`. Every other transition is `Denied("state")`, and ending a task from `reconcile` or `needs_attention` needs a reason.

Only part of it is triggered by code today:

- `in_progress` → `done`, `needs_review` or `needs_attention`: the dispatcher, when a model run ends ([`agents/dispatch.py`](../../../src/growbridge/agents/dispatch.py)).
- `in_progress`, `remote_queued`, `computing`, `fetching` → `needs_attention`: `TaskBoard.expire`, once per deadline, called from the tick.
- `needs_attention` → `ended`: an operator, with a reason, through `POST /wb/tasks/{task_id}/end` ([`workbench/model_tasks.py`](../../../src/growbridge/workbench/model_tasks.py), `TaskBoard.end`).
- A retry: an operator, through `POST /wb/tasks/{task_id}/retry` (`TaskBoard.retry`). It does not use the board's `needs_attention` → `in_progress`: the dispatcher runs each trigger once and the task keeps its trigger, so a task moved back would never run. The retry ends the task (reason `retried as NEW_TASK_ID`) and, in the same transaction, creates a task with the same question under the trigger `FIRST_TRIGGER:retry:OLD_TASK_ID`, which no run has claimed. Only a task in `needs_attention` is ended or retried this way.
- The remote-job cycle and the ways out of `reconcile` and `needs_review` are allowed by the board, but nothing in `src/` calls them. The compute service keeps its own attempt phase (an operator settles a stuck attempt with `POST /wb/compute/attempts/{attempt_id}/settle`), and a task in `needs_review` waits on a review of its report's confirmatory claims, which has no route yet.

## Who may trigger a transition

There are three kinds of trigger, and they differ in how much they are trusted.

- **An operator command.** The caller's `Actor` comes from a workbench session. `require_operator` in [`workflow/permissions.py`](../../../src/growbridge/workflow/permissions.py) refuses every other kind; a model role gets `model_role`. `approve` and `switch_run_sheet` also need a re-authentication within `REAUTH_SECONDS` (8 hours), and the workbench routes ask the same for resume and takeover. Reason: these are the decisions that put the device under a plan. A login counts as that re-authentication and a session lasts 8 hours as well, so a logged-in operator is not asked for the password again; once the session ends, the operator logs in again. Pump-off and a handback without renewal never wait for a re-authentication.
- **An event.** The executor and the observer report a `StageEvent` through `StagePort.report`. An event carries no identity. It is a statement of fact ("the read-back differs"), and the workflow service decides what it means for the current state. An event can pause, end or stop a stage, or hold it for checking. It can never start or resume one.
- **A model role.** It can file a run-sheet draft, which creates a stage in `pending_review`. The researcher's tools can move a round from `data_verification` to `analysis` and from `analysis` to `delivered`, after checking that the round belongs to the task's project. A model role can do nothing to a stage that has started.

Two more identities exist for services. A `workflow` identity may create projects and rounds and may start a stage that has a valid approval. An `observer` identity may call `pause_stage`. No code in `src/` uses either yet: the observer pauses through the `ALERT_PAUSE` event.

Entry points in the daemon: `/wb` has routes for `create_project`, `save_protocol` and `create_round`; for approve, start, pause, resume, stop, takeover, handback, on-site check and filing a draft; and for `choose_after_stop` and `abort_round`. `revoke_approval` and `switch_run_sheet` are service methods with tests but without a route or command. See [HTTP, workbench and MCP interfaces](API-Reference.md).

## The same event advances a state once

Events are delivered at least once. The executor may report the same fact on the next tick, a tool call may be retried, a process may restart in between. So every event has an `event_id`, and the id is stored in the same transaction as the change it caused.

- **Stage events.** `report` ignores an id it has seen. Otherwise the id is inserted into `wf_events` together with the new state. If two reports race, the second insert fails and its whole transaction rolls back. An event that does not apply to the current state is stored as `dropped`.
- **Round events.** `mark_round` advances only if the round is in the expected state and none of its stages is under way, once per id. The ids are `snapshot_frozen:<round>:<snapshot>` and `report_published:<round>:<artifact>`.
- **Task events.** `TaskBoard.transition` returns the task unchanged when the id was already used. A task is created once per `trigger_event_id`.

An example from [`tests/workflow/test_workflow_events.py`](../../../tests/workflow/test_workflow_events.py): a `RULE_PAUSE` event pauses the stage. The operator resumes. The same event arrives again. The stage stays `running`, and the history holds one `rule_pause` row.

Operator commands are safe to repeat in a simpler way: starting a `running` stage, pausing a `paused` one or taking over a `manual` one returns the current state (the first pause of a stage whose pause may end by itself is recorded, see "Automatic resume"). Behind both sits a revision number on the stage row. A change computed from an older revision is refused with `Denied("state")`, so a slow caller cannot overwrite a newer state.

## Late events are dropped by right number, not by time

A late event is one that was true when it was observed and is no longer relevant. The executor sees "the light differs" and reports `EXTERNAL_CHANGE`. Before the report is handled, the operator pauses, fixes the light and resumes. If the event were applied now, it would pause a stage that was just checked.

The rule: when the executor reports about a `running` stage, it adds the stage write right it observed under as `detail.right_number`. The workflow service drops the event if that number is not the stage's current one (`_plan_event`).

Why the right number and not a timestamp:

- **It marks exactly the right boundary.** A new stage right is granted at every start, resume, handback and run-sheet switch. Those are the moments after which an older observation no longer counts.
- **The wall clock can jump.** The executor itself treats wall time as untrusted when it steps (`ClockTrust` in [`executor/outage.py`](../../../src/growbridge/executor/outage.py)). An event stamped just before a clock correction could look newer than the resume that followed it.
- **It is exact.** A pause and a resume can fall within the same second. Two integers are either equal or not.

Events without a number, such as the observer's `ALERT_PAUSE`, are judged by the state alone: a pause event only ever applies to a `running` stage.

**While another program holds the workflow database,** no event can be saved, and `report` does not wait for the lock. Most reporters see their cause again and report again. Two events are said only once: the pause of an alert rule, and the `EXTERNAL_CHANGE` of a channel that took no write three times (`said_once` in [`workflow/late_interventions.py`](../../../src/growbridge/workflow/late_interventions.py)). They wait in memory with the stage right they were seen under, or 0 for a stage that held none, and the recovery step of the first tick after the lock applies them. So a late one pauses the stage only if no start, resume, handback or run-sheet switch came in between; else it is recorded as `dropped`. A stop of the service after the lock stores them too. A crash loses them.

## Automatic resume

Only some pauses end without an operator. `WorkflowService.auto_resume_reason_for` is the one gate for the question, and it answers from the stage history: the latest pause counts when it came from `disconnect_affects` (an outage), from `readings_stale`, or from a restart (`recovery_exit` after a recovery that a restart started, chains of restarts included, when the stage was `running` or `paused` before). A pause by an operator, `external_change`, `clock_anomaly`, `result_unknown`, `rule_pause`, `alert_pause` or `max_wait_expired` does not count, and neither does a recovery that `transport_unconfirmed`, unconfirmed `end_actions` or a recovery-number change started. A pause-type event that arrived while the stage was not running and was therefore dropped (dated by its arrival time, `wf_event_arrivals.recorded_at`) also blocks it. So does one that still waits in memory for a locked database. `auto_resume_stage` asks once more after it has read the device, directly before it saves. In a round that is `delivered` or `aborted` no pause ends by itself.

**An order that was not carried out blocks it too.** A pause, stop, takeover or abort waits for the device before it is saved. So it is noted first, in the table `so_orders` ([`workflow/stage_orders.py`](../../../src/growbridge/workflow/stage_orders.py)). If the process is killed during that wait, the stage comes out of the recovery check as `paused` and stays there: the `recovery_exit` row and the alert `stage_waiting` name the order in `unfinished_order`. The system does not carry the order out for the person. They give it again or resume the stage; the notes are cleared when the stage enters `running`. A refused order takes its note back. While an order still waits, an automatic resume is refused as well, and may be tried again later. An order that cannot be noted (a lock, a full disk) goes on as usual, and the log says so. A person's resume never looks at the notes.

**A person's pause blocks it for good.** When a person pauses a stage whose pause may end by itself (`may_end_by_itself`; one that waits for the edge's pump-off report included), `pause_stage` stores one history row, `paused` → `paused` with the event `pause`, the operator and the reason. It is now the latest pause, so only a person resumes the stage, also after restarts. The row must be stored: while the database is locked the answer is 503, never "paused". A pause that by its history waits for a person anyway (a person's, an alert's, one past its longest wait) gets no row, and pressing again adds none. The longest wait still counts from the first pause. A person's resume puts back what the outage changed, and the next outage pause may end by itself again. Until a restart, such a stage raises no `stage_waiting`, like one a person paused while it ran. The exception is a pause that something else keeps from ending by itself (a dropped pause signal, one still in memory, an order left open, a finished round): the row is stored, but the alert stays open, or opens.

**An order that a pause overtook.** An order waits for the device, and the system may save a pause of the running stage in that time. The order is then given once more, to the paused stage (`given_again_after` in [`workflow/auto_resume.py`](../../../src/growbridge/workflow/auto_resume.py)): a person's pause always, a stop or takeover only when that pause may end by itself. A stop or takeover that another person's pause overtook is refused with `stage_changed_concurrently`, and so is any order overtaken by another change.

A recovery that `pump_off_unconfirmed` started counts, with the reason `pump_off_cleared`, only when two pieces of evidence agree (`ControlPort.pump_off_clearance`, read from the control ledger): the interlock path read the pump back as off after the stage entered recovery and the interlock is off now, and the edge reported that it sent the pump-off of the run that set this interlock (`sent` exactly true, not `after_confirmed_off`, received by the server after that interlock; the edge's own clock is never used). The interlock is the last one set before the stage entered recovery, and it must not have been cleared before then: the first event after it that can clear an interlock must be that read-back. The `recovery_exit` row records the evidence in `clearance` (`edge_confirmed` or `readback_only`) and the fields `pump_off_request_id`, `pump_off_at`, `run_request_id`, `edge_received_at` and `edge_off_at`. The runtime takes the edge's reports after the recovery check, so on the tick the link comes back a matching device usually leaves on the read-back alone (`readback_only`). That pause looks at the evidence again each time automatic resume is considered: the runtime asks about it every 30 seconds until the edge's report counts (then it is `pump_off_cleared`, and the `auto_resume` row records the evidence it resumed on), the pause ends or it reaches its longest wait. A missing, unreadable, unsent or other-run report keeps the pause with a person, and so does a deployment without the edge's pump-off guard. For such a pause, a `result_unknown` that was dropped before its last `recovery_exit` does not block: on the tick that reports the unconfirmed pump-off the executor also reports the run's unknown result from the stage as it was, and that exit found no action unsettled. Any other dropped pause signal still blocks.

For such a pause the runtime (`auto_step` in [`runtime_auto.py`](../../../src/growbridge/runtime_auto.py), after the recovery check on every tick) watches these conditions: the link is connected, readings are fresh, the device state is readable, no action is unsettled, no interlock is set, device control is on when the run sheet writes, the clock is trusted, and the pause is still within `max_wait_seconds`. They must hold without a break for a stable window of the run sheet's `sampling.interval_seconds`; any failure starts the window again. The cheap conditions are looked at every tick, the device is read at most every 30 seconds (`AUTO_CHECK_SECONDS`). Then `auto_resume_stage` runs every resume check again, puts back any channel that differs from the run sheet, records an `outage_realign` intervention (with no operator) and moves the stage to `running` with the history event `auto_resume`. A refusal there counts as a failed condition. The alerts are `auto_resume_pending`, `auto_resumed` and `auto_resume_expired`; see [Denial codes and events](Denial-Codes-and-Events.md#alerts-from-refusals-and-automatic-resume).

An operator who resumes such a pause by hand gets the same behaviour (a pause left on the read-back alone counts once the edge's report does): the differences are put back and recorded as the intervention `realigned` with the operator's name. This holds also after `max_wait_expired`: the expiry ends the automatic resume, not the outage as the pause's cause (`WorkflowService.pause_cause_for` skips the expiry row; a restart's recovery check reads the cause the same way and still leaves despite differences). For every other pause a difference still refuses the resume. To keep a stage from resuming by itself, pause it: **Keep paused** on the stage page.

## Recovery check: what it blocks and what it allows

`recovery_check` means: the device state, or the result of a write, is not known. The stage remembers the state it came from (`prior_state`) and loses its stage, manual and care rights.

| Blocked | Still allowed |
| --- | --- |
| Timed actions, feedback rules and end actions | Protection rules, while the link is up |
| Manual writes and irrigation | The pump-off interlock path |
| Pause, resume, takeover, handback, run-sheet switch | Care rules, once the old write path is confirmed stopped and the interlock is off (not if the stage was `manual`) |
| Starting another stage on the same device | Sampling, alerts and the daily report |
| | `stop_stage`, `abort_round`, `record_onsite_check` |

The stage leaves when one of two things is true (`_may_exit`):

- the old write path is confirmed stopped, the interlock is off, no action is unsettled after a read-back, and, if the stage was `running` or `paused`, the device state is readable and either the device matches the run sheet or the recovery was started by a restart, or by `pump_off_unconfirmed` with both the read-back and the edge's report at hand (`edge_confirmed`; chains of restarts included; for a stage that was `paused`, its pause must also be one that may end by itself). Any other recovery started by `pump_off_unconfirmed`, and one started by `transport_unconfirmed`, unconfirmed `end_actions` or a recovery-number change, keeps the stricter rule: the device must match; or
- an operator recorded an on-site check.

The runtime tries this on every tick for every stage in `recovery_check` (`_follow_up` in [`runtime.py`](../../../src/growbridge/runtime.py)). That includes a stage that was still waiting for review when the process restarted, although it has never started and so is not the active stage.

Where the stage goes depends on where it came from: `running` or `paused` becomes `paused`; `manual` stays `manual` with a new manual right; `pending_review` stays `pending_review`. It never returns straight to `running`: after a restart, or after a `pump_off_unconfirmed` recovery whose pump-off the read-back and the edge confirmed, the stage may then resume by itself (see "Automatic resume"), in every other case a person confirms the resume. A restore from backup still ends in `pending_review`. If the recovery number changed in the meantime, the safety configuration must be approved again first, and the stage then goes to `pending_review` for a new approval. That return also clears `end_pending`: the next start is a new run with a new start time and its full duration. A stage that leaves to `paused` or `manual` keeps `end_pending`, and finishes its end actions once it is running again.

## Where the code differs from Appendix B

The state tables in Appendix B of the [architecture document](../../diagri-agent-architecture.zh-CN.md) are the design. The code differs in these points:

- The round moves to `stage_running` when the stage starts, not when the run sheet is approved. Approving and starting are two calls.
- A stage ends in two events, and unconfirmed end actions lead to `recovery_check`.
- `switch_run_sheet` also works on a `paused` stage. There is no option to keep the old version running during the review.
- `revoke_approval` only applies to a stage in `pending_review`. A started stage is stopped with `stop_stage`.
- Leaving `recovery_check` also requires the pump interlock to be off.
- Longest-wait expiry changes the state. When it stops the stage, the `stage_waiting` alert of the pause is resolved, because the stage is no longer paused. When the stage stays paused, `stage_waiting` opens for the expiry entry; for a pause that could have ended by itself, `auto_resume_expired` also names the condition that failed last.
- For research tasks, the remote-job cycle and the user's resolutions are allowed transitions without a caller.

## See also

- [Architecture overview](Architecture.md)
- [Control and safety model](Control-and-Safety-Model.md)
- [The agents](The-Five-Agents.md)
- [Run a research round](Run-a-Research-Round.md)
- [Troubleshooting runbook](Troubleshooting-Runbook.md)
- [Denial codes and stage events](Denial-Codes-and-Events.md)
- Tests: [`tests/workflow/`](../../../tests/workflow/), [`tests/tasks/`](../../../tests/tasks/)
