# Control and safety model

[简体中文](../zh-CN/Control-and-Safety-Model.md)

This page is for anyone who has to trust, review or change the path from a decision to a BLE write. It explains why every write goes through one checkpoint, and what that checkpoint does at each step.

> **Status.** The behavior on this page is covered by tests against the simulated AC5. None of it has been verified on a real AC5, and a simulator cannot show how a real device or radio fails. See [Status and known limitations](Status-and-Known-Limitations.md).

## The problem

An operator takes over and sets the light to 50%. A command "light to 80%" from the automatic schedule is still queued, and goes out two seconds later. The manual setting is gone, and nobody decided that.

The same kind of accident can come from a restarted process, a restored backup, a second machine, or a command whose reply was lost. The control model removes all of them with one idea: **a write must show a numbered permission that is still valid at the moment the bytes leave, and one service checks it.** That service is `ControlService` in [`control/service.py`](../../../src/growbridge/control/service.py). Model roles cannot call it at all; see [The agents](The-Five-Agents.md).

## Write rights

A write right is a row in the control service's ledger. It says who may write, to which channels, and for which stage. Every grant gets a new number (`right_number`), and a revoked number can never write again.

| Kind (`RightKind`) | Used for | May write | Granted |
| --- | --- | --- | --- |
| `stage` | automatic control while the stage is `running` | the run sheet's host-controlled channels | at start, resume, handback and run-sheet switch |
| `manual` | one operator during a manual takeover | the same channels, by that operator only | at takeover |
| `care` | care rules | only the channel and level pairs listed in the run sheet's care rules | together with the stage right; kept after the stage ends |
| `protection` | protection rules | only the pairs listed in the approved safety configuration | when an operator approves the safety configuration |

Three rules follow from [`control/rights.py`](../../../src/growbridge/control/rights.py) and `ControlService.grant`:

- **One ordinary controller at a time.** While a stage right is held, a second stage right or a manual right is refused with `right_held`. The workflow service revokes first and grants afterwards.
- **A right is narrow.** A request outside the right's channels, listed values, stage or operator is refused with `scope`. A channel that the run sheet leaves to the AC5's own timer (`Ownership.DEVICE`) is in no right, so nothing in DiAGRI can write it.
- **Numbers, not a switch.** "Automatic control is on" is not a setting that a late command could read at the wrong moment. Each command carries the number it was created under, and that number is checked again when the command is sent.

An example. The stage starts under stage right 7. The operator pauses it, and 7 is revoked. The operator resumes, and the executor now writes under right 8. A command created under 7 is refused with `right_invalid`, however late it arrives.

## One gate for hand-over and dispatch

`ControlService.gate` is a single lock with two priority levels. Three things take it: sending a write, finishing a hand-over, and `reconcile_unsettled`.

- `submit` checks the request, stores it, takes the gate, **checks everything a second time**, and sends.
- `handover` revokes the number, voids the actions still queued under it, and then takes the gate once. Taking it means waiting until a write that is already on its way has its receipt.

**Priority.** Waiters at the urgent level go before waiters at the normal level; within a level it is first come, first served. Urgent are: a write under the protection right, the pump-off that ends an irrigation, an operator's pump-off (`operator_pump_off`), and `handover`. Normal are: every other write, the pump-on of an irrigation, and `reconcile_unsettled`. A protection write also voids the ordinary writes still queued on its own channel, so they cannot run after it and undo it (the write already on its way is left alone); the voided action reads `superseded by a protection write on <channel>`. The gate never preempts: an urgent caller waits for the one write already on its way, but not for the ordinary writes queued behind it. `pump_off()` (the interlock path) does not take the gate at all. A pump-off (a pump-off write, `pump_off()` from the interlock or the watchdog) or a protection write also ends every accepted irrigation, not only the one whose pump is on: a run still waiting for the gate, or still waiting for the SSH edge to arm its pump-off, is voided (`void_cycle_ended`, its `end_code` saying which ended it) and never switches the pump on afterwards. A run ended while the edge arms is voided once the arm returns, and the edge's pump-off is dropped again; the pump-off that ended it does not wait for the arm. An arm the edge refuses is refused as before (`edge_guard_unavailable`: no intent, no write). A run already voided by another path keeps that first void and its caller is refused (`right_voided`): after a protection write on the pump channel the record of a run waiting for the gate reads `void_superseded`, not `void_cycle_ended`. A run still waiting for the edge arm has no intent yet for that write to supersede, so it reads `void_cycle_ended` with `end_code` `protection_write`.

Why the same lock: when `handover` returns, no write under the old number is queued and none is in flight. A hand-over and a write cannot interleave, so the workflow service can grant the next right safely.

## What is checked, twice

Each request passes `_authorize` when it is queued and again inside the gate. In order:

1. Controls are enabled in the configuration.
2. This machine is the registered write host.
3. The right exists, is not revoked, and belongs to the current recovery number.
4. The request is inside the right's scope.
5. The request does not switch the pump on.
6. The control service has finished starting, the pump interlock is off, and the old write path is confirmed stopped. For stage and manual rights, no earlier action is unsettled; for a care right, no action on its own channel is unsettled.
7. The BLE link is up. For stage and manual rights, the telemetry is fresh.

**A person's pump-off waits for less.** This is a write under a `manual` or `hand` right (the hand right of "Devices by hand") on the pump channel, with level 0 and no outlet number (`persons_pump_off` in [`control/rights.py`](../../../src/growbridge/control/rights.py)). Of check 6 only the finished start applies to it, and of check 7 only the link: the interlock, an unconfirmed old write path, an unknown result and stale readings do not hold it back, neither when it is queued nor at the gate. Checks 1 to 5 apply in full, so without a valid right it is refused. A pump-off under a stage, care or test right gets no such exception, and switching the pump's outlet by its number stays refused.

**An operator's pump-off needs no write right at all.** Rights are taken back at every hand-over and restart, so a pump-off that needed one would fail just when it matters. `operator_pump_off` ([`control/pump_off.py`](../../../src/growbridge/control/pump_off.py)) therefore stands beside the interlock path: its request names no channel, level or right, so it can write nothing but "pump off". It works in every state: idle, with a stage waiting, running, paused, taken over, in `recovery_check` or over, and during a device test. Only four things refuse it, checked when it is queued and again at the gate: controls disabled, a host that is not registered, a start-up not finished, and no link. With or without a link, every accepted irrigation is ended first. An automatic irrigation that is due at that moment and whose pump has not started does not start later either, whether it had been accepted or still waited for the link, a reading, the cooldown or the next check. The system looks once more directly before it starts a run, does not try that occurrence again, also after a restart, and records it as `not_run` with the reason `pump_off_command`; a person may still make it up where that is allowed. Each such press is kept as the control event `pump_off_command`, also without a link. An irrigation the interlock, the watchdog or a protection write ended is tried again as before. Irrigations due later still run; pausing the stage prevents them. It is recorded under right number 0 (kind `protection`) with the operator's name, and the stage under way, if any. It grants and takes no right, moves no stage and ends no hand control. `POST /wb/pump/off`, the stage page's button and "Pump off" in the device panel use it, on either entry and never with a re-authentication. With several operators the greenhouse's holder and administrators may press it, otherwise any signed-in operator; model identities are refused at the routes and again in the service.

A failure is `Denied(code)`. The codes are listed in [Denial codes and stage events](Denial-Codes-and-Events.md). A protection right skips check 6; the reason is in "Protection rules outlive the stage right" below.

## Intent first: the action ledger

Every write is recorded before it is sent, and the record moves through these states:

| State (`ActionState`) | Meaning |
| --- | --- |
| `pending` | The intent is stored. Nothing has been sent. |
| `maybe_sent` | Stored just before the bytes leave. |
| `confirmed` | Read-back shows the planned level. |
| `failed` | The device refused, or read-back shows another level or mode. |
| `unknown` | The write may or may not have taken effect. |
| `void` | Cancelled before sending: a hand-over, a failed second check, a protection write on the same channel, an irrigation ended before its pump-on (by a stop, a cancelled request, a pump-off or a protection write), or a restart. |

Why `maybe_sent` exists. Suppose the process dies after the device applied a command but before the receipt was stored. A ledger that only knew `pending` would send the command again after the restart. With `maybe_sent`, start-up marks the action `unknown` and does not replay it (`_close_unfinished`).

A request is idempotent by `request_id`. The same id with the same arguments returns the stored record. The same id with other arguments is refused with `request_id_reused`. The ledger is in [`control/ledger.py`](../../../src/growbridge/control/ledger.py); what each record holds is on [Data, archive and traceability](Data-Archive-and-Traceability.md).

**While the ledger cannot be written.** That is when another program holds it locked, the disk is full, the file is read-only or damaged, or the disk reports errors (`cannot_write` in [`archive/db.py`](../../../src/growbridge/archive/db.py)). Once the service has started, no write waits for `control.sqlite3`. A record that has to come before its command then goes to a spare ledger, `control_late.sqlite3` in the same folder, but only for the two things that must not wait ([`control/late_ledger.py`](../../../src/growbridge/control/late_ledger.py)):

| Command | Ledger cannot be written | Spare ledger cannot be written either |
| --- | --- | --- |
| A pump-off (pump, level 0) from the interlock, the watchdog, a safety rule or a person | recorded in the spare ledger, then sent | sent; the record stays in memory and in the service log |
| The pump-off that ends a pump run | sent on time, as always; it belongs to the run recorded at its start | the same |
| Any other protection write | recorded in the spare ledger, then sent | not sent; the tick fails and the next one tries again |
| Everything else: a pump-on, and every other stage, care, idle, manual or device-test write | refused with `unsettled` (reason `ledger_locked` for a lock, else `ledger_unwritable`); nothing is sent | the same |

The spare ledger also takes the result of any command that was already sent, that a queued write is void, and that the interlock is set. It never takes a write right, a safety rule, an on-site check or the clearing of the interlock: these are refused until the ledger can be written again. Both ledgers are read together, so a repeated request id is still sent only once, and an interlock or an unknown result still holds writes back. When the ledger is free, everything goes into it in one step, before any newer record and at the start of every tick; after a crash, the next start does it. What was only in memory is then lost, except for the log.

A lock can also stop an operation between its steps: the old right is taken back, and the new one is not granted or not saved. The tick step `rights` ([`workflow/settle_rights.py`](../../../src/growbridge/workflow/settle_rights.py)) then compares the valid rights with the ones that the stages, idle care, the open hand sessions and the running device tests name. It takes back a right nobody names, and gives up a dead right a stage still names (`right_lost`, see [Workflow and state machines](Workflow-and-State-Machines.md)). It never grants a right and never touches the protection right. It does nothing during start-up, a hand-over or a pump run, or when anything cannot be read.

What is different when it is not a lock:

- **Room on a full disk.** The spare ledger keeps 16 MB of empty space in its own file, made at each start ([`control/late_space.py`](../../../src/growbridge/control/late_space.py)); at most half of the free disk is taken for it. Memory holds at most 5,000 actions beyond that, and gives up the oldest confirmed pump-off first.
- **What cannot be read is not safe.** An interlock that cannot be read counts as set, and the old write path as not stopped, so no pump-on and no stage write goes out. A pump-off goes out all the same; only that this is the registered write host must have been read once since the start.
- **A damaged ledger** is not written again before a restart, and interlock and old write path count as above even where they can still be read. Someone has to repair or restore the file. No protection write is sent then: the approved rules cannot be read.
- **When it works again.** Only a write that succeeded says so. When nothing waits, one is tried every 10 seconds.
- **The alert** `ledger_unwritable` opens at once. The alert database is on the same disk: with a full disk the alert itself may not be stored, shown or sent yet. That never holds back a pump-off, a protection write or the rest of the tick.

An error that says nothing about the file, such as a mistake in the program, is not treated this way: every other command stops with it, and nothing is sent. The pump-off of the interlock, the watchdog or an operator is sent first and the error raised afterwards; such a pump-off clears no interlock.

**After a crash or a power cut.** What was only in memory is lost, perhaps an interlock. The ledger therefore holds the mark `clean_stop`: 0 from each start, 1 only after a stop that left everything in the ledger. A start that does not find 1 sets the interlock (control event `unclean_start`), and so does one that finds a spare ledger it cannot read (alert `spare_ledger`). The executor switches the pump off once more, and once that is confirmed the interlock clears under the usual conditions. A stage that was running then leaves `recovery_check` and resumes by itself as after any restart. This interlock leaves no `interlock` event, so it is no evidence for a stage that waits because a pump-off was not confirmed.

**With `controls_enabled` off**, a run that did not end properly or an unreadable spare ledger alone sets no interlock, and nothing is sent. It is not forgotten: the mark stays 0, also over proper stops, until a start with control on, which then sets the interlock. A pump action without a known result in the ledger still sets it whatever the switch says, because the pump may be on; the executor then sends the pump-off.

**When the service cannot start at all.** A full or read-only disk, or a damaged or locked database, can end `serve` before the control service sends anything, at every restart. `serve` then sends one pump-off itself, after its own link is closed and before it exits with the original error ([`start_pump_off.py`](../../../src/growbridge/start_pump_off.py)). In DiAGRI mode this is the one write path of the server beside the control service. It exists only while the service cannot start, its channel and level are constants, so it can write nothing but "pump off", and no model role reaches it.

- **It is sent only when all of this holds.** `auto_research` is on. The start failed because of a database or its disk, not for a wrong configuration or a mistake in the program. This process holds `daemon.lock`, so no other service on this data directory has the device. The registration in `control.sqlite3` can be read and names this machine. The records call for it: a pump action without a known result, the interlock, or a last run that did not end properly; with `controls_enabled` on, also when these cannot be read. With `controls_enabled` off, only a pump action without a known result that was actually read counts. After a proper stop with nothing left open, nothing is sent.
- **How the records are read.** Read-only, or from a private copy when the disk does not even allow that, always with the write-ahead log. The databases are not changed.
- **How it is sent.** At most two tries, each read back, after at most 90 seconds for the link; the tries together take at most 40 seconds. The edge's own reports are left for the next good start.
- **Once per fault.** After a confirmed pump-off, a small file in memory (`$XDG_RUNTIME_DIR` or `/dev/shm`, else the temporary directory) keeps later failed starts from sending another one, so a person can use the pump at the device's panel. A good start removes the file, and it no longer counts once a new write right was granted. Without a confirmation, or where the file cannot be kept, each failed start tries again.
- **What it leaves behind.** Only log lines. It is evidence for nothing: the next good start finds the same doubt, sets the interlock and switches the pump off once more.

## Read-back and result unknown

A write counts only when the device shows it. After sending, `DeviceIO.write` in [`control/device.py`](../../../src/growbridge/control/device.py) reads the device up to three times (`READBACK_POLLS`) and requires both the planned level and manual mode (`modeType` 0). If the reply is missing, the link breaks, or the read-back cannot be done, the result is `unknown`.

A level the controller would not hold is never sent. With `exhaust_min_level` set (the SF-GGS-PS5 needs 25), a write that sets the exhaust from 1 up to below it is refused with `scope` (reason `level_below_minimum`) before anything is sent: the AC5 would run the blower at its minimum, the read-back would fail and the stage would pause. 0 (off) is always allowed. The run-sheet check blocks such a level before approval (`level_below_minimum`), the planner and the forms are told, and startup refuses such an idle level. A device-test restore writes the controller's own block back and is not held to it. A safety set with such a rule is not approved (`safety_below_minimum`), and one approved before the minimum was stated raises the critical alert `safety_below_minimum` until a corrected set is in force. Design: [`docs/superpowers/specs/2026-12-07-exhaust-minimum-design.md`](../../superpowers/specs/2026-12-07-exhaust-minimum-design.md).

The rule for `unknown` is: **check the device, never resend.** The one exception is a level a protection rule holds: it is sent again, at most every 30 seconds (see **Holding a level** under [Protection rules outlive the stage right](#protection-rules-outlive-the-stage-right)).

- Writes under a stage or manual right are refused with `unsettled` while an unknown action is open. A person's pump-off is not: this rule guards against commands that are out of date, and switching the pump off again does no harm. It settles none of the unknown actions.
- A care write (a care rule of a paused or ended stage, or an idle level) is refused with `unsettled` while an action on its own channel is unknown, so a lost reply is not followed by the same write on every tick. Care on the other channels keeps running. While the channel is held, the critical alert `write_refused` (reason `unsettled`) names it, also with no stage. Only this case raises that alert: an ordinary write held because some channel has an unknown action, and an `unsettled` refusal while the service starts or before the old write path is confirmed stopped, raise none. The channel is written again, and the alert closes, once no action on that channel is unknown any more (read-back on resume, takeover, stage start or recovery check, or an on-site check).
- The executor reports `RESULT_UNKNOWN`, and a running stage is paused.
- `reconcile_unsettled` reads the device and writes "applied" or "not applied" onto the action. It runs when the operator resumes or takes over, and when a stage tries to leave `recovery_check`. It never settles a pump action.
- An operator's on-site check settles every unknown action (`onsite_check`).

Why not resend: for most channels a second identical command is harmless, but the program cannot know that the situation is still the one the command was made for. A person or a fresh read-back decides.

## A state that cannot be read is not a match

The executor compares the device with what it last confirmed. If that read-back itself fails, the answer is "unknown", and the executor never treats it as "the device matches". [`executor/engine.py`](../../../src/growbridge/executor/engine.py) handles three cases:

- **During a running stage.** A short failure is tolerated. If the state stays unreadable for longer than the run sheet's `sampling.max_gap_seconds`, the executor reports `READINGS_STALE` with `detail.reason = "state_unreadable"`, and the stage is paused. A successful read resets the timer.
- **After a link outage.** An unreadable state counts as "the device differs", so the outage is reported as `DISCONNECT_AFFECTS`.
- **While a protection rule holds a level.** See the resend rule below.

An example with `max_gap_seconds = 120`: the link is up and sensor packets keep arriving, but the state query fails. For 120 seconds the stage keeps running. After that it is paused and waits for the operator. The tests are in [`tests/executor/test_executor_unreadable.py`](../../../tests/executor/test_executor_unreadable.py).

## The pump

If the link drops while the pump is running, the program cannot be sure to switch it off in time. So the pump is started only through one path, `irrigate`, and never by a timed action, care rule or feedback rule: one that would switch it on blocks the run sheet (`pump_action`). The system may start a planned irrigation itself only when both switches are on (below).

- **`submit` never switches the pump on.** A pump request with a level other than 0 is refused with `pump_on_forbidden`, under every kind of right. The executor refuses even earlier and leaves pump entries out of the end actions.
- **Only `irrigate` starts it.** It is reached from `POST /wb/irrigation` and needs all of this: an operator session on the LAN entry; a stage in `manual` whose manual right that operator holds; a duration above 0 and at most `max_pump_seconds`; and the cooldown `pump_cooldown_seconds` since the last run, with no other run in progress.
- **A planned irrigation is the same run, started from the stage page.** A run sheet plans watering as a manual task of kind `irrigation` with `seconds` (at most 60). The run-sheet check already holds it to the same `max_pump_seconds`: a longer one is a blocking finding (`irrigation_too_long`), so such a sheet is not approved; the control service still checks the limit when the run starts. When it is due, an operator on the LAN entry starts it with `POST /wb/stages/{stage_id}/manual-tasks/irrigate`. The control service runs it under the stage right (`irrigate(..., planned=True)`), only for a request that names that right's own stage, while the stage is `running`; the stage keeps running and no takeover (an intervention) is needed. Everything else above still applies: a person on site starts it, the time limit, the cooldown, no other run in progress, the interlock, and the switch-off. The executor leaves the pump out of its external-change check while the run is in progress. The action record keeps the seconds the pump ran (`ran_seconds`) and, for a run ended before its time, why (`ended_early`). A full confirmed run is recorded as the task done, a shortened or unconfirmed one as partial, and the pump runs at most once per occurrence ([Run a research round](Run-a-Research-Round.md#manual-tasks)).
- **An automatic irrigation is the same run, started by the system.** A planned irrigation marked `automatic` (`ManualTask.automatic`) runs at its time only when both switches are on: the local `auto_irrigation` setting (default `false`, with `controls_enabled`) and the task's mark. While the setting is off, a run sheet with an automatic task is refused at `start_stage`, `resume_stage` and `handback` with `auto_irrigation_disabled`. While the stage is `running` and both are on, `AutoIrrigation` ([`auto_irrigation.py`](../../../src/growbridge/auto_irrigation.py)) calls `irrigate(..., planned=True)` with the operator `system:auto-irrigation`, within the on-time window (due time to two hours after). It has the same checks as a person's planned irrigation. The request id comes from the occurrence, so a restart never waters twice. A cooldown or a run still in progress is a wait. The run goes on beside the 1-second tick, and when the app stops or restarts, the control service ends every pump run, automatic or a person's, at the first stop signal and again in the shutdown, and the shutdown waits for its pump-off before the bridge closes, within the shutdown hook's time (`SHUTDOWN_HOOK_SECONDS`, 12 s). A pump-off that is not confirmed sets the interlock and leaves the edge's pump-off armed. A forced exit (a second Ctrl-C) still runs the shutdown hook and waits for the pump-off within the same 12 s. Only when those 12 s run out, the shutdown hook fails before the pump-off (an error logged once, with the warning that the pump may still be on), or a third Ctrl-C comes after a forced exit, does the bridge close while the pump-off may still be on its way: the edge's pump-off and the interlock then cover the pump. Each pump run goes on in the control service's own task, so no cancelled request can cut its pump-off short. If the window ends with no run, the system writes a `not_run` task record with the condition that failed and raises the critical alert `auto_irrigation_missed`; for the deliberate conditions it writes the record only: `stage_not_running` (an operator paused the stage or took it over), `auto_irrigation_disabled`, and `pump_off_command` when an operator pressed "pump off" (recorded at once). A stage the system paused or put into its recovery check gives `stage_paused`, which raises the alert. A person can still make it up when the task has `make_up_allowed`.
- **On an SSH edge, every pump run is guarded.** Before the pump goes on, the control service hands the edge the pump-off that ends the run ([`control/pump_guard.py`](../../../src/growbridge/control/pump_guard.py), edge protocol 2 in [`remote_ble.py`](../../../src/growbridge/remote_ble.py)). If the session between the edge and the server ends (EOF, 15 seconds idle, an error, a halt or SIGTERM/SIGHUP), the edge sends that command first and only then closes the radio. If the guard cannot be stored (an old edge, link trouble), the run is refused with `edge_guard` (`edge_guard_unavailable`): no intent, no write. The guard is dropped after a confirmed pump-off and kept after an unconfirmed one. When the server stops while a run waits for the edge to arm, the shutdown waits (within its 12 s) until that run's edge guard is ended before the bridge closes. If the drop fails, or the request is cancelled while the edge stores or drops the pump-off (an automatic irrigation is cancelled this way at a stop), the pump-off stays on record and the edge sends it when its session ends (it can only switch the pump off). An arm request that reached the edge but got no answer it could read (a timeout, a broken pipe, an unreadable reply, or the session ending before the answer) is refused with `edge_guard_unavailable` like any failed arm, but the edge may hold its pump-off, so that pump-off stays on record the same way. Such a failure also ends the SSH session, and the edge sends a pump-off it holds when its session ends. An arm request that was never written, or that the edge answered with an error, leaves nothing on record. A pump-off kept this way never lets its run switch the pump on. While its session lasts, the next confirmed pump-off sent through `pump_off`, a recorded on-site check, or the end of a later run whose pump-off is confirmed, asks the edge to drop it (a person's own pump-off never does); a run that ends with its pump-off unconfirmed keeps it. A transport that runs on a single host needs no guard. The edge reports what it sent on the next connect (the oldest 200 at most, so the reply stays one short line; the rest come on later connects, and the server logs the edge's protocol and the count at each connect); the server records it as the control event `edge_pump_off`, as a system intervention `edge_pump_off` on the run's live stage, and corrects the run's task record to partial (`ended_early_code` `edge_pump_off`). See [Denial codes and events](Denial-Codes-and-Events.md#edge-guard-events).
- **What the guarantee covers.** The pump stops by the server's timing, or by the edge's pump-off when its session with the server is lost. It does not cover a Bluetooth drop between the Pi and the AC5 while the pump runs, or a crash of the Pi ([Design decision 12](Design-Decisions.md)).
- **Off always runs.** The pump is switched on under the gate, the wait happens outside the gate, and the switch-off happens under the gate again, with two attempts (`PUMP_OFF_TRIES`). A hand-over, a protection write or a `pump_off` call ends the run early.

**The pump-off interlock.** If the switch-off that ends an irrigation cannot be confirmed, the control service sets the interlock flag in its ledger. So does a person's pump-off that was sent and not confirmed, or cut off while it was sent, with or without a stage: the flag is set as that pump-off ends, also when another pump-off cleared it meanwhile. One that was refused was never sent and sets nothing. While the flag is set:

- writes under a stage or manual right are refused with `interlock`, except a person's pump-off (below), and a stage cannot be started or resumed;
- the executor calls `pump_off` first in every tick, until one is confirmed. This path can only write "pump off" and read it back;
- a confirmed pump-off does not clear the interlock while the old write path is not confirmed stopped, since an old switch-on may still be queued, nor while the ledger cannot be written, since the clearing cannot be recorded (the pump-off counts as confirmed all the same, and the first tick after that sends one more, which clears it). The executor then repeats the pump-off every 30 seconds instead of on every tick ([`executor/interlock.py`](../../../src/growbridge/executor/interlock.py)). It sends it on the next tick, without waiting, when the last status shows the pump on, does not show the pump outlet, or is older than 5 seconds; when a pump-off was not confirmed or a pump run has ended since; while a run is in progress; when the link was lost and made again; after a restart; and once the old write path is confirmed stopped, so that the interlock can clear. When one of these checks on whether the last pump-off still stands itself fails, the pump-off is sent. An interlock flag that cannot be read from the ledger counts as set, so the pump-off is sent. Only a mistake in the program makes this step fail: then nothing is sent, the protection rules still run, the tick fails, and the next tick tries again without waiting out the 30 seconds. A repeat that is left out confirms nothing and reports nothing. A confirmed pump-off has also reset the outlet to manual mode, so a timer set on the controller's panel while the pump is off is now cleared by the next repeat, within about 30 seconds (or on the tick after a status shows the pump on), not within about 1 second;
- a person's pump-off is sent and read back, and the operator sees whether it was confirmed. It never clears the interlock, also when it is confirmed: it settles no other action, records no `pump_off` event, leaves the edge's stored pump-off in place and is no evidence for resuming a stage. A confirmed one never counts as the executor's own and neither restarts nor extends its 30 seconds. Its read-back is a fresh status, though: a pump-off the executor was about to send only because the last status showed the pump on or was older than 5 seconds is no longer due, and the executor sends its next one when its 30 seconds are over, or earlier for any other reason above. One that is not confirmed, or whose request is cancelled while it is being sent, makes the executor send its own on the next tick;
- an operator can send it in every state, without holding a right (see "An operator's pump-off needs no write right at all" above), also once the stage has moved to `recovery_check`. One that fails moves no stage by itself. When the executor's own pump-off is confirmed on the next tick, the interlock clears and a running stage goes on with its schedule; when that one is not confirmed either, the stage goes to `recovery_check`. If the failed result arrives after the interlock step of a tick, that tick may still pause a running stage for an unknown result (`result_unknown`), and an operator resumes it;
- the pump watchdog sends nothing. While the service runs and no pump run is in progress, the server's only commands to the pump are four pump-offs: the executor's, that of a protection rule on the pump, if there is one, a person's, and the one `Bridge.recover()` sends once a link is made, for a pump operation of the older direct interface that was left unfinished. None of them proves what the pump itself does, so a person must check it on site;
- if pump-off is still unconfirmed, the executor reports `PUMP_OFF_UNCONFIRMED` and a live stage goes to `recovery_check`;
- protection writes still pass. The gate also lets a care write on a channel other than the pump through, once the old write path is confirmed stopped and no action on its channel is unknown.

The interlock clears when a pump-off sent through `pump_off` is confirmed and the old write path is confirmed stopped, or when an operator records an on-site check. A restart with an unsettled pump action sets it again. The operator's side of this is on [Manual takeover, irrigation and handback](Manual-Takeover-and-Irrigation.md).

**How the stage leaves that recovery.** Clearing the interlock does not by itself let the stage run again. The stage leaves `recovery_check` for `paused`, and resumes by itself (reason `pump_off_cleared`) only when the control ledger holds two pieces of evidence for the same interlock (`ControlPort.pump_off_clearance`, a read-only check): the interlock path's read-back confirmed the pump off after the stage entered recovery, and the edge reported that it sent the pump-off of the run that set the interlock (`sent` exactly true, received by the server after that interlock; the edge's clock is never used). The interlock must still be off at that moment, and it must be the one that was set when the stage entered recovery: one already cleared before then belongs to another episode and counts for nothing. Missing, unreadable, unsent or other-run evidence keeps the stage paused for a person; a transport without the edge guard never produces the second piece. The interlock itself, the edge guard, pump-off writes and every refusal are unchanged, and no model role takes part. The stage side is on [Workflow and state machines](Workflow-and-State-Machines.md#automatic-resume).

## Old-write-stop confirmation

Revoking a number stops this process from writing. It does not prove that an older writer has stopped: a helper process or a BLE session may still hold queued commands. So the control service asks the transport, which is the part that actually holds the BLE connection.

`WriteTransport.halt()` returns true only when the transport can vouch for it: the macOS helper process is confirmed gone, or the BLE session is confirmed disconnected ([`transport.py`](../../../src/growbridge/transport.py)). A timeout or an error is "not confirmed". The control service asks at start-up and after a recovery number change, and stores the answer.

While the answer is "not confirmed", every write except protection and a person's pump-off is refused with `unsettled` (with `interlock` while the interlock is set). The pump-off can stop the water, but an old switch-on may still be queued, so it clears nothing. Meanwhile the executor reports `TRANSPORT_UNCONFIRMED`, which sends a live stage to `recovery_check`. The other way out is an operator's on-site check.

## Protection rules outlive the stage right

The stage right is revoked on every pause, takeover, stop and restart. If overheating protection used it, protection would disappear exactly when something had gone wrong. So protection has its own right:

- It is issued by `approve_safety`, a separate approval, and is reissued at start-up. No stage hand-over revokes it.
- The gate does not apply check 6 to it. A protection write passes during a pause, a takeover, `recovery_check` and the interlock.
- The executor evaluates the protection rules in every tick while the link is up, before it looks at the stage. It does so in any stage state, also when there is no stage, when the stage or the idle right cannot be read, when the interlock step before it fails (for example on a database error), and when a report to the stage or another protection rule fails. A tick in which any of these failed then ends there: it makes no stage, care or idle write. While the stage cannot be read, an unconfirmed pump-off cannot be reported to it; it is reported on a later tick that can read the stage, if the pump-off is still not confirmed then.

It is still bound by the other checks: enabled controls, the registered host, the current recovery number, a live link, a listed value, and never the pump on.

**What approval checks.** `approve_safety` refuses a configuration that names a sensor the device does not report, in a protection rule or a frozen-reading threshold (`safety_unknown_sensors`), or that has a protection rule reading its sensor in another unit than the device reports it in (`safety_unit_mismatch`). Such a rule would never get a reading it can use, so it would never act. It is the run-sheet check's own test, which otherwise runs only when a run sheet is checked against the configuration. A rule that sets a channel below the controller's minimum is refused as well (`safety_below_minimum`). So is a set with two or more protection rules that set one channel to different levels (`safety_rules_conflict`): when they act at the same time, each re-asserts its own level and the device would switch between them. The check does not judge whether the rules' conditions can hold at once; give the rules one level for the channel or keep only one of them. A configuration stored before these checks still loads and protects.

**Holding a level.** While a rule's trigger holds, the executor keeps the device at the protective level as follows. The limit `PROTECTION_RESEND_SECONDS` (30 seconds) applies per channel and level, counted from the last write of that level:

- The first write of a trip goes out at once. When the level is already what the executor last confirmed on the channel since the stage last changed, it reads first and writes nothing while the device shows the level, so such a trip leaves no protection record. The exception to the limit: while another active rule holds the same level on the same channel, the two share the limit, so a write of that level less than 30 seconds earlier still counts.
- Once the device has shown the level (the write's read-back, or a later read), the executor reads it in every tick, also after a pause, takeover, resume, handback or the next stage, and writes again at once when a successful read shows another level. After such a change, a read that shows the level counts as confirmed for the new stage, as a write would.
- The later read happens only while the level is also what the executor last confirmed on that channel since the stage last changed (a new stage, state or stage write right), for example after a correction that did not take. Otherwise the executor does not read for the level and sends it again as in the last item.
- A protection write of another level on the same channel, from another active rule, clears this level's shown mark: the channel has been asked to leave it, so seeing it gone is no outside change. From then on this level is sent again at most once per 30 seconds, as if it had never been shown, so two rules that hold different levels on one channel each write once every 30 seconds.
- A write that never left the host (`not_sent`, for example because the configuration read before it failed) is tried again at once, up to `MAX_FAILED_WRITES` (3) attempts in a row.
- Every other re-send waits: when a write's read-back fails or its result is unknown, or the state cannot be read, the level is not confirmed, and the executor sends it again at most once per 30 seconds.

The limit keeps a one-second tick from putting a record in the ledger and a write on the BLE link every second.

**Limits.** After a recovery number change there is no protection until the safety configuration is approved again. Without a BLE link nothing can be written, so a risk that must be covered while offline needs the AC5's own limits or separate hardware. A protection rule on a channel that the run sheet leaves to the device is a conflict, and the stage cannot start (`safety_conflict`). The code restricts a protection right to its listed values; that those values lower the risk is what the operator confirms when approving the configuration.

## Frozen readings

A sensor that keeps reporting exactly the same value is not a reading, it is a stuck sensor. The observer records a frozen period and raises an alert, but it pauses a stage only when that stage depends on the sensor: a feedback rule of the run sheet uses it, or a protection rule does (a rule on `vpd` counts as using `temp` and `humi`). A frozen sensor nothing depends on only produces an alert. A protection rule on the sensor raises the alert to critical. Only a `running` stage is paused, once per period and stage, and no second pause once the first has paused the stage: when two periods open in the same check, the second one pauses the stage on a later check, after the operator has resumed it. Periods a protection rule depends on are handled first. Raw samples are never changed; the period is a separate, append-only record.

## Light without PPFD

A light at 10 % or more whose PPFD stays below 5 µmol m⁻² s⁻¹ for 15 minutes is not giving light: the lamp has no power, the dimmer cable is in the wrong port (LIGHT2 instead of LIGHT), or the probe is covered or not under the lamp. The observer raises a critical `light_dark` alert and does not pause the stage. A pause revokes the stage's right, which would stop the run's own lights-off and feedback and still not bring the light back, so the alert asks the operator to look instead. The level is the one the control read-back uses (`outlets.light_level`): 0 while a switched light outlet is off, so a lamp DiAGRI has switched off never counts as dark. Nothing is written to the archive: the alert's params (`since_at`, the highest PPFD, the level and the thresholds) let anyone recompute it from the raw samples.

## Recovery number

A backup holds rights and approvals that were issued in the past, for a device that may have changed since. `growbridge recovery bump` raises the recovery number, and everything issued under the old number stops working:

- every write right is revoked and every queued action is voided (`bump_recovery`);
- every stage that is not finished goes to `recovery_check`, and its approvals are voided;
- operator sessions bound to the old number are refused;
- the safety configuration no longer counts until an operator approves it again, and only then can a stage leave `recovery_check`, back to `pending_review`.

The command runs only while the daemon is stopped.

## Write host

One machine is registered per device (`growbridge host register`). The first machine to register holds the device, and any other is refused with `host_unregistered`. On a machine that is not registered, the BLE connection is not even opened, and granting, writing, approving the safety configuration and `pump_off` are all refused. The reason: two daemons writing to one AC5 would each pass their own checks.

## Entries: where a request came in

Some operations are only safe when the operator is standing next to the tent. The server therefore decides which entry (`Entry`) a request used, in `entry_for` in [`workbench/auth.py`](../../../src/growbridge/workbench/auth.py):

- **LAN entry**: the connection was accepted by the listener on `lan_port`, and its `Host` is one of `lan_hosts`.
- **Overlay entry**: the connection was accepted by the main listener on `port`, and its `Host` is one of `overlay_hosts`.
- Anything else has no entry, and an operator can neither log in nor act from there. If `lan_port` is not set, there is no LAN entry at all.

The listener is what decides; a `Host` header alone selects nothing. A remote client that reaches the main port through the overlay proxy can send any `Host` it likes, but it cannot change which listener accepted it. An operator session also stays bound to the entry it logged in on. Irrigation is offered on the LAN entry only.

## What this model does not cover

The control service owns the GrowBridge side of the BLE link. The AC5 panel and the Spider Farmer app can still change the device. DiAGRI only notices afterwards, through read-back, as `EXTERNAL_CHANGE`.

The pump is the exception. Nobody switches the pump on by hand during an experiment and the pump is never left to the AC5 timer, and DiAGRI itself starts it only through `irrigate`, so a pump outlet that reads back as on while DiAGRI is not irrigating is always unexpected. The executor's pump watchdog checks this on every tick: it switches the pump off through the dedicated `pump_off` path (trigger `watchdog`), raises a critical `pump_unexpected` alert and records an `unexpected_watering` intervention against the active stage (with no active stage the watchdog still runs, but then only the ledger record and the alert exist and no intervention is recorded). The intervention's `request_id` names only the watchdog's own pump-off; it is empty when that cannot be told, for example because an operator's pump-off ended unconfirmed at the same moment. `pump_off` also resets the outlet mode to manual, which clears a timer set on the AC5 panel. If the outlet cannot be read it only raises a `pump_unreadable` warning and does nothing else. The watchdog acts only while connected and with no unconfirmed pump-off; an unconfirmed switch-off is handed to the pump-off interlock.

The watchdog's `pump_unreadable` and `pump_watchdog` alerts are latched. While the condition holds, the watchdog stores the alert again every 5 minutes (a changed message at most once a minute), and it resolves the alert once a step shows the condition is over. Storing an alert that is still open only raises its count: a read mark stays and no second notification is sent. An alert closed by hand while the condition still holds (the console only marks alerts as read, so this means resolving it in the database) therefore comes back within 5 minutes as a new alert, with a new notification. To silence it, remove the cause. If the alert cannot be stored, the watchdog tries again on its next step rather than 5 minutes later, and a resolve that could not be stored is likewise tried again on the next step. The latch lives in memory: after a restart the first step stores the alert again, which only raises the count of the alert still open.

## See also

- [Workflow and state machines](Workflow-and-State-Machines.md)
- [The agents](The-Five-Agents.md)
- [Manual takeover, irrigation and handback](Manual-Takeover-and-Irrigation.md)
- [Troubleshooting runbook](Troubleshooting-Runbook.md)
- [Denial codes and stage events](Denial-Codes-and-Events.md)
- [Glossary](Glossary.md)
- [Architecture document](../../diagri-agent-architecture.zh-CN.md), sections 4.1 to 4.6, 7 and 10
- Tests: [`tests/control/`](../../../tests/control/), [`tests/executor/`](../../../tests/executor/)
