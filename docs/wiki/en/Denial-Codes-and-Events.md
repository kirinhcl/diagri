# Denial codes and stage events

[简体中文](../zh-CN/Denial-Codes-and-Events.md)

This page is for operators and developers who need to read a refusal, a stage event or an action state. It lists every denial code, every stage event kind and every action state, with where each one comes from.

The conditions were read from the code and its tests, which run on the simulated AC5 only; see [Status and known limitations](Status-and-Known-Limitations.md).

## Denial codes

A denial is the exception `Denied(code, message)` in [`ports.py`](../../../src/growbridge/ports.py). The docstring of `Denied` names 40 codes, and the code raises exactly those 40. The workbench answers a denial with HTTP 409 for `state`, `lock_taken` and `greenhouse_busy`, 401 for `session`, 429 for `locked` and 403 for every other code; see [HTTP, workbench and MCP interfaces](API-Reference.md#workbench-routes).

| Code | Meaning | Raised by | What the caller should do |
| --- | --- | --- | --- |
| `host_unregistered` | This machine is not the registered write host of the device, or another host is already registered. | control service ([`control/service.py`](../../../src/growbridge/control/service.py)); `register_write_host` in [`runtime.py`](../../../src/growbridge/runtime.py) | Write from the registered host. `growbridge host register` registers this machine; it is refused while another host is registered. |
| `controls_disabled` | `controls_enabled` is `false` in the configuration file. The workflow service also raises it for `start_stage`, `resume_stage` and `handback` when the run sheet needs device writes (`needs_device_writes`); a run sheet that only observes still starts. | control service; workflow service | Set `controls_enabled = true` and restart the daemon. |
| `auto_irrigation_disabled` | The run sheet has an irrigation task marked `automatic`, but `auto_irrigation` is `false` in the configuration file. The workflow service raises it for `start_stage`, `resume_stage` and `handback`. | workflow service | Set `auto_irrigation = true` (with `controls_enabled = true`) and restart the daemon, or remove the automatic mark from the task. |
| `right_invalid` | The write right is unknown, revoked or from an earlier recovery number; a manual write right has no operator; irrigation was asked without a manual write right; or the queued action was voided before it was sent. | control service, [`control/rights.py`](../../../src/growbridge/control/rights.py) | Do not repeat the request. Get a new write right through the workflow (start, resume or take over the stage) and send a new request. |
| `right_held` | A stage or manual write right was asked for while a stage write right is held for the device. | control service | Pause, stop or take over the stage that holds the right first. |
| `scope` | The request is outside what the write right or the caller covers: another device, a channel or level the right does not list, another stage, experiment or operator, an irrigation that is too long or is not "pump on". For model tools: a task id that is not the task the run was started for, a call outside a dispatched run, a task, stage, round, experiment, data snapshot, artifact or compute job of another project or role, an experiment claimed by two projects, or a snapshot that holds holdout outcomes. For the workflow: a run sheet whose `experiment_id` belongs to another project. For a manual measurement: an `experiment_id` that no stage owns (`POST /wb/measurements`). | control service, `control/rights.py`, compute service, workflow service (`WorkflowService.submit_run_sheet`), model tool handlers ([`agents/`](../../../src/growbridge/agents)) | Change the request. The same request will be refused again. |
| `pump_on_forbidden` | An ordinary write tried to switch the pump on. | `control/rights.py`; `POST /wb/manual/{channel}` in [`workbench/api.py`](../../../src/growbridge/workbench/api.py) | Use `POST /wb/irrigation` on the LAN entry. |
| `interlock` | The pump interlock is on: pump-off is not confirmed. Ordinary writes are refused, and a stage cannot start or resume. | control service; workflow service ([`workflow/service.py`](../../../src/growbridge/workflow/service.py)) | Check the pump on site, then record an on-site check with `POST /wb/stages/{stage_id}/onsite-check`. The executor keeps trying to switch the pump off. |
| `edge_guard` | (message code `edge_guard_unavailable`) The server reaches the device through an SSH edge, and the edge did not take the pump-off that guards a pump run (an old edge without protocol 2, a closed link, or a session that ended between the arm and the start). The pump is not switched on. Refused at the arm, no intent is stored; refused just before the start, the stored intent is voided. Every pump run on an edge is guarded, manual and planned. | control service ([`control/pump_guard.py`](../../../src/growbridge/control/pump_guard.py)) | Check the link to the edge and that the edge runs protocol 2, then send a new request. |
| `not_connected` | There is no live BLE connection, or the device state could not be read. | control service | Wait for the connection and send the request again. |
| `stale` | The latest sample is older than `stale_seconds`. Stage and manual writes need fresh data. | control service | Wait for fresh samples (`GET /health` shows `stale`) and send the request again. |
| `request_id_reused` | The `request_id` was already used with other arguments. | control service | Use a new `request_id` for a new action. Reuse an id only to repeat the identical request. |
| `not_operator` | The caller is not an operator and is not a model role, or the operator name is empty. | [`workflow/permissions.py`](../../../src/growbridge/workflow/permissions.py); control service (`onsite_check`); `AlertBook.mark_read` | Repeat the action as a logged-in operator. |
| `model_role` | A model role asked for a stage, approval or control action; a role was given a tool outside its set; the role is not a model role; or no model is configured for it. | `workflow/permissions.py`; [`agents/tools.py`](../../../src/growbridge/agents/tools.py); [`agents/dispatch.py`](../../../src/growbridge/agents/dispatch.py) | Nothing a model role can do. An operator has to act. If it comes from `tools` in the configuration, remove the tool name. |
| `reauth_required` | The action needs a re-authentication within the last 300 seconds. | `workflow/permissions.py` | Call `POST /wb/reauth`, then repeat the request. |
| `entry` | The request did not arrive on a registered entry, did not pass the `Origin` and `X-GrowBridge-UI` check, came on another entry than its session, or the action is offered on the LAN entry only. | `workbench/api.py` | Use an address in `lan_hosts` or `overlay_hosts` on the matching port, and send both headers. Irrigate from the LAN entry. |
| `approval_invalid` | The stage has no valid approval; the approval no longer fits (run sheet content or version, stage, experiment, device, capability version or recovery number changed); the run sheet has blocking findings; or a safety configuration has no approver or gives frozen-reading thresholds for a sensor the device does not have. | workflow service; control service (`approve_safety`) | Resolve the findings and approve the stage again; for a safety configuration, correct it and approve it again. |
| `state` | The object does not exist, is not in a state that allows the action, or changed while the request was running. For evidence: verifying a card that does not exist. For the analysis: freezing a script after a stage under the protocol version has started, running without a frozen script, or running a snapshot that a later correction invalidated. For a report: a script is frozen and the run of a cited snapshot has not ended. For a holdout: an outcome of a held-out batch is already recorded in the project, so the data may have been seen. For a compute attempt: settling one that is already final, or that does not exist (`POST /wb/compute/attempts/{attempt_id}/settle`); a retry of an attempt that did not fail; fetching the outputs of an attempt an operator has settled, or settled while the fetch was running. Also: a snapshot or a measurement already exists when a script is frozen, or a stage or a measurement behind a snapshot dates from before the freeze. For a safety configuration: its version is not above the highest version approved before on the device, in force or not (`safety_version_not_above`). For a result export: the round has no frozen snapshot (`export_not_ready`), no round of the project has one (`export_project_not_ready`), the data would contain held-out outcomes (`export_holdout_conflict`), or the zip is larger than `export_max_bytes` (`export_too_large`). For a resume: the stage is not paused by an outage, stale readings or a restart, so the system may not resume it by itself (`not_auto_resumable`; only the automatic path raises it, an operator's resume does not need it). | workflow service, [`workflow/store.py`](../../../src/growbridge/workflow/store.py), [`workflow/tasks.py`](../../../src/growbridge/workflow/tasks.py), `workbench/api.py`, [`workbench/analysis.py`](../../../src/growbridge/workbench/analysis.py), compute service, holdout registry, `AlertBook`, model tool handlers, control service (`approve_safety`) | Read the current state, for example with `GET /wb/stages/{stage_id}`, and decide again. |
| `safety_conflict` | A protection rule of the approved safety configuration acts on a channel that the run sheet does not make host-controlled. | workflow service, from `ControlService.safety_conflicts` | Change the run sheet (a new version) or the safety configuration, then approve again. |
| `budget` | The project's call budget or cost budget is used up or was never set; or a task passed its revision limit or delegation depth. | [`agents/budget.py`](../../../src/growbridge/agents/budget.py); `workflow/tasks.py` | Stop. The task needs a person's decision. An operator sets or raises the project's budget with `POST /wb/projects/PROJECT_ID/budget`; a task that is already in `needs_attention` stays there. |
| `session` | There is no session, or it is invalid, expired or older than the current recovery number; the name or secret is wrong; or a role token does not match. | `workbench/api.py`, [`workbench/auth.py`](../../../src/growbridge/workbench/auth.py) | Log in again with `POST /wb/login`. |
| `member` | The submitter is not mapped to a CSC project member. | compute service ([`compute/service.py`](../../../src/growbridge/compute/service.py)) | Occurs only when the compute service is configured; see the note below. |
| `quota` | No task budget or project balance is recorded; a job would exceed the task budget, the service cap or the project balance; or the retry limit of the template is reached. For model tools: a planner task has already proposed 20 evidence cards. | compute service, [`agents/handlers_evidence.py`](../../../src/growbridge/agents/handlers_evidence.py) | The compute cases occur only when the compute service is configured: enter the balance and the task budget through the workbench ([Enable DiAGRI](Enable-DiAGRI.md), step 5). The proposal limit: ask the operator to enter the card instead. |
| `param` | A compute job has an unknown template or template version, an unknown or missing parameter, a value of the wrong kind or range (a float that is not finite, a text that is too long, has a control character or does not match the pattern of its template), a settle request without a reason, or an input that is not a usable file or folder inside its snapshot (or no input root or input check is installed: a job with inputs is then always refused). For evidence: a model proposing a `local` card (only an operator can record a local measurement). For a report: an experiment listed in two rounds, an unknown treatment, or measurements that do not fit the allocation. For a frozen analysis script: one that is empty, or does not compile (a syntax error or a NUL byte). For a report: cited snapshots from more than one protocol version, or from another protocol. | compute service; [`agents/handlers_report.py`](../../../src/growbridge/agents/handlers_report.py), [`agents/handlers_evidence.py`](../../../src/growbridge/agents/handlers_evidence.py) | Correct the input and send it again. |
| `clock_unsynced` | The clock is not synchronised, so data cannot be frozen. | [`archive/snapshot.py`](../../../src/growbridge/archive/snapshot.py) | Freeze again once the clock is synchronised. |
| `script_hash` | The analysis script differs from the hash in the research protocol, or from the script already frozen for this protocol version (the `POST /wb/protocols/{protocol_id}/analysis` route). | [`research/analysis.py`](../../../src/growbridge/research/analysis.py) | Use the frozen script. |
| `snapshot_incomplete` | The data snapshot is marked incomplete, or its files do not match its manifest. For a result export: the round's snapshot no longer passes its check (`snapshot_fails_verification`). | `research/analysis.py`; [`agents/handlers_researcher.py`](../../../src/growbridge/agents/handlers_researcher.py); `agents/handlers_report.py`; [`export/readiness.py`](../../../src/growbridge/export/readiness.py) | Freeze a new snapshot and use that one. |
| `already_run` | The confirmatory analysis already ran on this snapshot, or is running on it (the `POST /wb/analysis/runs` route). | `research/analysis.py` | Do not run it again; a confirmatory analysis runs once. |
| `batches` | A holdout was registered with fewer than 2 development batches, with no holdout batch, with a batch on both sides, or with an empty or repeated batch name (the `POST /wb/holdouts` route). | [`research/holdout.py`](../../../src/growbridge/research/holdout.py) | Register with at least 2 development batches and at least one holdout batch. |
| `model_unregistered` | The model was not registered for the holdout before it was evaluated, or the model hash given is not a registered one. | `research/holdout.py` | Register the model, its features and its preprocessing first. |
| `sandbox_unavailable` | The platform has no usable isolation backend, so no analysis script runs. | [`research/sandbox.py`](../../../src/growbridge/research/sandbox.py) | Run the analysis on macOS, or on Linux with bubblewrap installed (`/usr/bin/bwrap`, `/usr/bin/prlimit`) and a running systemd user manager that delegates the memory and pids controllers, which `systemd-run --user --scope` needs; the server log says why the Linux backend was refused. |
| `unsettled` | The control service has not finished starting; the old write path is not confirmed stopped; or an earlier action has an unknown result. | control service | Wait for startup. Otherwise the result has to be settled by read-back or by an on-site check before ordinary writes continue. |
| `cooldown` | An irrigation is running, or the last one started less than `pump_cooldown_seconds` ago. | control service | Wait, then send the irrigation again. |
| `unavailable` | An optional backend is not configured: search, compute service, sandbox or holdout registry. | [`agents/handlers_common.py`](../../../src/growbridge/agents/handlers_common.py) | Nothing the caller can do; the daemon was built without that backend. |
| `locked` | Too many failed logins in 15 minutes: 5 for one name from one address, or 25 for one name from all addresses. | `workbench/auth.py` | Wait until the failures are older than 15 minutes. |
| `lock_taken` | One of the greenhouses asked for is already locked; none of them was locked (multi-user). | `workflow/locks.py` | Leave out the taken greenhouses and lock again. |
| `greenhouse_busy` | A stage on the greenhouse has not ended or stopped, so it cannot be released (multi-user). | `workflow/locks.py` | Stop or end the stage, or abort its round, then release. |
| `not_owner` | An administrator tried to act on another operator's project; administrators only pause and stop others' stages (multi-user). | `workflow/access.py` | Ask the owner, or disable the owner's account and hand the project over. |
| `not_lock_holder` | The project's owner does not hold the greenhouse the stage or run sheet uses (multi-user). | `workflow/access.py`, `workbench/api.py` | Lock the greenhouse first. |
| `admin_only` | Only an administrator may do this (multi-user). | `workflow/access.py` | Ask an administrator. |

Notes on reach. `member`, `quota` and the compute cases of `param`, `scope`, `state` and `snapshot_incomplete` occur in the daemon only when the compute service is configured. The last three come from the check of a compute input: a snapshot of another project or with held-out outcomes (`scope`), an invalidated one (`state`) or one that fails verification (`snapshot_incomplete`). `batches` is raised only by `HoldoutRegistry.register`, which nothing in `src/` calls. `script_hash` and `already_run` come from `ConfirmatoryRunner.freeze_analysis` and `run_frozen`, through the two analysis routes of the workbench. The workbench also uses the word `param` as the code in its HTTP 422 body; that is not a `Denied`.

A refusal when a request is first submitted leaves no record in the action ledger, so the same `request_id` can be sent again. A refusal at the re-check just before sending stores the action as `void`; the same `request_id` then returns that record, so a new id is needed.

| Who receives the denial | What it sees |
| --- | --- |
| HTTP client of the workbench | The status above and the body `{"detail": {"code": "<code>", "message": "<text>"}}`. |
| Operator console (`/workbench`) | A plain-language text in Chinese or English for each of the 40 codes, with what to do next. The console also has three codes of its own that no server sends: `validation` (the form failed its own checks, or the server answered `422`), `network` (the server could not be reached) and `reauth_failed` (a wrong secret in the re-authentication dialog). See `denials.js` in [`web/workbench/`](../../../src/growbridge/web/workbench). |
| Model role, inside a tool call | An error tool result `Error: denied (<code>): <message>`, cut at 500 characters. |
| Dispatcher, outside a tool call (for example `budget`) | The task moves to `needs_attention` with the reason `<code>: <message>`. |
| Executor | The write is skipped for this tick and `<request_id>: <code>` is added to `TickReport.denied`. A later tick tries again. |
| Workflow service, while it applies a stage event | `state` means the stage moved on and the event is ignored. Any other code is raised to the reporter. |
| `growbridge host register` | The message, and exit code 2. |

## Stage events

`StageEventKind` in `ports.py` has 12 members. The executor ([`executor/engine.py`](../../../src/growbridge/executor/engine.py)) reports 11 of them and the observer ([`observer/service.py`](../../../src/growbridge/observer/service.py)) reports `alert_pause`. Both call `WorkflowService.report`.

| Kind | Reported by | Condition | `detail` fields | What the workflow service does |
| --- | --- | --- | --- | --- |
| `disconnect_affects` | executor | On the tick that sees the link come back, the stage is `running` and at least one reason holds: `due_action`, `device_differs`, `unknown_result`, `gap_too_long`. | `reasons`, `seconds`, `state_unreadable` | pauses the stage |
| `readings_stale` | executor | The stage is `running`, the link is up, and no valid reading arrived within `sampling.max_gap_seconds` of the run sheet. | none | pauses the stage |
| `readings_stale` | executor | The stage is `running`, readings are fresh, and reading back the device state has failed for longer than `sampling.max_gap_seconds`. | `reason` = `"state_unreadable"`, `seconds` | pauses the stage |
| `external_change` | executor | The stage is `running` and the device differs from what the executor last confirmed in this phase. | `differences`: a list of `channel`, `field`, `expected`, `actual` | pauses the stage |
| `external_change` | executor | The stage is `running` and 3 writes in a row on one channel ended `failed`. | `channel`, `level`, `failed` | pauses the stage |
| `clock_anomaly` | executor | The stage is `running` and the wall clock is not trusted: the host is not synchronised, or the clock jumped by more than 5 seconds. | none | pauses the stage |
| `result_unknown` | executor | The stage is `running` and the control service has actions with an unknown, unsettled result. | `request_ids` | pauses the stage |
| `pump_off_unconfirmed` | executor | The pump interlock is on, a stage is active, and this tick's switch-off was not confirmed. | none | moves the stage to `recovery_check` |
| `transport_unconfirmed` | executor | The stage is `running`, `paused` or `manual`, and the old write path is not confirmed stopped. | none | moves the stage to `recovery_check` |
| `end_condition_met` | executor | The stage is `running`, `end_pending` is false, and `duration_seconds` have passed since `started_at`. | none | keeps `running` and sets `end_pending` |
| `end_actions` | executor | `end_pending` is true and every end action on a host-controlled channel was sent. The pump is left out. | `confirmed` | `confirmed` true: ends the stage. `confirmed` false: moves it to `recovery_check`. |
| `alert_pause` | observer | An alert rule with `pause_stage` fired and a stage is active, or a frozen reading of a sensor the running stage depends on (`rule` is then `frozen:<sensor>`, and `period` names the frozen period). | `rule`, `alert` (frozen pause: also `period`; `alert` only when one is open) | pauses the stage |
| `rule_pause` | executor | The stage is `running` and a feedback rule with `on_missing = "pause"` has no valid reading of its sensor. | `rules` | pauses the stage |
| `max_wait_expired` | executor | The stage is `paused` for longer than `max_wait_seconds` of the run sheet. | none | `on_expiry = "stop"`: stops the stage. Otherwise it stays `paused` and the expiry is written to the history. |

Every event the executor reports for a `running` stage also carries `detail.right_number`, the number of the stage write right it was observed under. The `detail` of an applied event is saved with the stage history (`wf_history.detail`). When an event pauses a stage or puts it into `recovery_check`, the runtime raises the alert `stage_waiting` with the event name and that detail; see the [troubleshooting runbook](Troubleshooting-Runbook.md). `DEFAULT_ALERT_RULES` in `runtime.py` is empty, so the daemon has no alert rule that could report `alert_pause`.

| Outcome in the workflow service | When | Effect |
| --- | --- | --- |
| ignored | The stage is unknown, or the event id was seen before. | none |
| dropped | `detail.right_number` is not the stage write right the stage holds now; or the stage is not in a state the event applies to. | The event is recorded as `dropped`. |
| pauses the stage | The kind is one of the seven pause kinds and the stage is `running`. | State `paused`, the stage write right is revoked, `paused_at` is set. |
| moves the stage to `recovery_check` | The stage is `running`, `paused` or `manual`; for `end_actions`, `running` with `end_pending`. | State `recovery_check`; the stage, manual and care write rights are revoked; `prior_state` keeps the earlier state. |
| ends the stage | `end_actions` with `confirmed` true, on a `running` stage with `end_pending`. | State `ended`, the stage write right is revoked. The round moves to `stage_review` when more stages remain, otherwise to `data_verification`. |
| stops the stage | `max_wait_expired` on a `paused` stage whose run sheet says `on_expiry = "stop"`. | State `stopped`. The round then waits for a choice (`awaiting_choice`). |

An event that is applied is recorded as `applied` in the same transaction as the state change. The same event id advances a stage at most once. The executor builds the id as `<kind>:<stage_id>:<key>:<phase start>` and reports each id once per phase; a phase is one combination of stage, stage state and stage write right.

## Alerts from refusals and automatic resume

These are alerts, not denials or stage events. Their causes and fixes are in the [Troubleshooting runbook](Troubleshooting-Runbook.md).

| Alert | Severity | When |
| --- | --- | --- |
| `write_refused` | critical | The executor keeps being refused a write for a lasting reason (`controls_disabled`, `storage_guard`, `readback_failing`, `right_invalid`, `scope`, `host_unregistered`): one alert per stage, channel and reason, closed when that channel is written or the stage leaves `running`, never in the tick it was refused. A link down, an interlock or stale readings raise none. At startup a stage in `recovery_check` that was `running`, `paused` or `manual` and needs device writes raises it at once while control is off (key `STAGE_ID:startup:controls_disabled`). Params `stage_id`, `channel`, `refusal` (the reason), `cause`; the console says the reason in the text, and names every channel for the startup alert (`channel` is `*`). |
| `auto_resume_pending` | info | A pause that may end by itself has started; closed when it ends. It stands in for `stage_waiting`, which is not raised for that pause until it reached its longest wait. |
| `auto_resumed` | info | The system resumed the stage (history event `auto_resume`); closed when the stage stops running. |
| `auto_resume_expired` | critical | `max_wait_seconds` ran out first; the message names the last failing condition. The pause now waits for a person, so `stage_waiting` opens beside it. |
| `auto_irrigation_missed` | critical | An automatic irrigation's on-time window (due time to two hours after) ended without a run, and the condition that failed last was not a deliberate one. The system has also written a `not_run` task record with that condition (`not_run_reason`). Scoped to the stage, one per occurrence; closed when a person's record replaces the `not_run` one, or when the stage is no longer the active one. A stage an operator paused or took over (`stage_not_running`), or `auto_irrigation` off, gets the record only, no alert; a stage the system paused or put into its recovery check (`stage_paused`) raises it. Source: [`auto_irrigation.py`](../../../src/growbridge/auto_irrigation.py). |

## Edge guard events

When the server reaches the device through an SSH edge, the edge holds the pump-off of the run in flight and sends it by itself if its session with the server ends ([`control/pump_guard.py`](../../../src/growbridge/control/pump_guard.py), [`edge_pump_off.py`](../../../src/growbridge/edge_pump_off.py)). What it did is reported when the next session connects.

| Record | Where | When | What follows |
| --- | --- | --- | --- |
| `edge_pump_off` | control event | The edge reports that it sent the pump-off. `detail` has `request_id`, `at` (the edge's clock), `received_at` (the server's clock), `sent`, `error`. Each report is recorded once. | If it ended a run of a live stage: a system intervention `edge_pump_off` on that stage, and the task record of the run is corrected to `partial` with `ended_early_code` `edge_pump_off` and `ended_early_params.off_at`. Durable across a restart. |
| `edge_guard_left_armed` | control event | The pump was confirmed off but the guard could not be dropped (the disarm failed), so the edge still held the pump-off. | The edge's pump-off that follows ended no run. |

A task record with outcome `not_run` is written by the system, never by a person, and says in `not_run_reason` why a planned irrigation did not run. It counts as missed; a later record from a person replaces it.

## Action states

`ActionState` in [`archive/models.py`](../../../src/growbridge/archive/models.py) has 6 members. Each record of the action ledger is in one of them. The Chinese labels are in the [Glossary](Glossary.md#state-values).

| State | Meaning | Set when |
| --- | --- | --- |
| `pending` | The action is in the ledger and nothing was sent. | The control service accepts a request. |
| `maybe_sent` | The write is on its way to the device. | Just before the write is sent. |
| `confirmed` | The read-back showed the planned level, in manual mode. `confirmed_at` and `confirmed_level` are set. | The read-back after the write matched. |
| `unknown` | Result unknown: the effect of the write could not be established. Until it is settled (`settled_at`), ordinary writes are refused with `unsettled`. | No receipt came, the link broke while sending, the read-back was unavailable, the process stopped while the action was `maybe_sent`, or the pump-off after an irrigation was not confirmed. |
| `failed` | The write was not applied. | The write could not be sent, the device rejected it, the read-back level differed, or the read-back mode was not manual. |
| `void` | The action was queued and never sent. | At startup, when its write right was handed over, when the recovery number changed, when a protection write on the same channel voided it, or when the re-check just before sending refused it. |

An `unknown` action is settled by a read-back of the device (not for the pump), by a confirmed pump-off (for the pump), or by an on-site check. The executor replaces a `failed` or `void` action with a new request that names the old one in `supersedes`.

## See also

- [HTTP, workbench and MCP interfaces](API-Reference.md)
- [Control and safety model](Control-and-Safety-Model.md)
- [Workflow and state machines](Workflow-and-State-Machines.md)
- [Troubleshooting runbook](Troubleshooting-Runbook.md)
- [Glossary](Glossary.md)
