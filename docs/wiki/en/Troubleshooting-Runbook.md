# Troubleshooting runbook

[简体中文](../zh-CN/Troubleshooting-Runbook.md)

This page is for an operator whose stage has stopped doing what the run sheet says. Each section covers one failure: what you see, what the system has already done by itself, and what you must do.

> Tested on the simulated AC5 only. Steps that touch the real device, a Raspberry Pi or the host clock are not verified. See [Status and known limitations](Status-and-Known-Limitations.md).

## Where to look first

| Look at | With |
| --- | --- |
| The stage: `state`, `prior_state`, `paused_at`, the three write rights | `GET /wb/stages/STAGE_ID` |
| Open alerts, among them why a stage waits (`stage_waiting`) | `GET /wb/alerts` |
| One write | `GET /wb/receipts/REQUEST_ID` |
| The device | `.venv/bin/growbridge status` |
| Compute jobs on CSC: balance, budgets, open and stuck attempts | `GET /wb/compute` |
| The daemon log | the terminal or service log of `serve` |

How to send workbench requests is in [Run a research round](Run-a-Research-Round.md).

**The reason for a pause is in an alert.** A stage that is paused or put into the recovery check by the system raises the alert `stage_waiting`, and the alert is sent on the configured channels. A pause that ends by itself (an outage, stale readings, a restart, or a pump-off the read-back and the edge both confirmed) raises `auto_resume_pending` instead, and `stage_waiting` only once it reached its longest wait. Its message names the stage, the state, the event and what the event carried, for example:

```text
Stage STAGE_ID is paused after external_change: {"differences": [{"actual": 5, "channel": "light", "expected": 60, "field": "level"}]}
```

The severity is `critical` for `recovery_check` and `warning` for `paused`. The alert is resolved when the stage leaves that state. A pause that an operator asked for raises none, and neither does one that an operator keeps with **Keep paused**, until a restart; a stage that waited for a person before that press keeps its alert (`_stage_alerts` in [`runtime.py`](../../../src/growbridge/runtime.py)).

The workbench still returns neither the stage history nor the event. Both are in `workflow.sqlite3` in the data directory: `wf_history` holds every state change with the event name and, in `detail`, what the event carried; `wf_events` holds every event id (tables in [`workflow/store.py`](../../../src/growbridge/workflow/store.py)). A read-only query shows the history of a stage. It is a workaround outside the product and not verified:

```sh
sqlite3 -readonly /absolute/path/to/data_dir/workflow.sqlite3 \
  "SELECT datetime(at,'unixepoch'), from_state, to_state, event, detail FROM wf_history
   WHERE stage_id='STAGE_ID' ORDER BY id DESC LIMIT 5;"
```

Event names are the values of `StageEventKind` in [`ports.py`](../../../src/growbridge/ports.py). The handling is in [`executor/engine.py`](../../../src/growbridge/executor/engine.py) and [`workflow/service.py`](../../../src/growbridge/workflow/service.py); the reasons are on [Control and safety model](Control-and-Safety-Model.md) and [Workflow and state machines](Workflow-and-State-Machines.md).

## What every pause has in common

When the system pauses a `running` stage, it revokes the stage write right and voids its queued writes. The stage keeps its care write right, so care rules go on, and protection rules go on. A pause caused by an outage, stale readings or a restart ends by itself once the device has been reachable for a stable window (see "BLE disconnect during a running stage"); every other pause waits for an operator.

To continue, send `POST /wb/stages/STAGE_ID/resume`. It needs a re-authentication, which your login covers for its whole 8 hours; after that, log in again. Resume is refused when:

| Code and message | What to do |
| --- | --- |
| `state`, `actions with unknown results must be settled first` | See "A write with result unknown". |
| `controls_disabled` | Device control is switched off and the run sheet writes. See "Device control switched off". |
| `state`, `device differs from the run sheet: ...` | Only for a pause that an outage, stale readings or a restart did not cause (for example `external_change` or an operator pause); after an outage, stale readings or a restart, resume puts the channels back and records the intervention `realigned`, also once the pause reached `max_wait_expired`. Take over and hand back: `POST .../takeover`, then `POST .../handback`. The answer lists the differences and the executor then brings the channels back to the run sheet. See [Manual takeover, irrigation and handback](Manual-Takeover-and-Irrigation.md). |
| `interlock` | See "Pump-off unconfirmed". |
| `approval_invalid` | The approval no longer fits. When only the device capabilities changed (`capabilities_changed` with `renewable` true), resume or hand back the stage and confirm the renewal in the dialog: the same run sheet gets a new approval (it needs a re-authentication, which your login covers), and the device change is recorded as the intervention `approval_renewed`. The renewal checks the run sheet under the device and safety configuration as they are now; a card the sheet cites that was superseded or retracted after the start does not hold it back, since past review those findings only inform. For any other reason (run sheet, target, recovery number) a started stage cannot be approved again, and switching its run sheet has **no route**; the only request left for the stage is `stop`. Then choose `redo` with `POST /wb/rounds/ROUND_ID/choice` and file a new run sheet, or abort the round; see [Run a research round](Run-a-Research-Round.md). |
| `not_connected` | The device state cannot be read. Wait for the link. |

A stage paused longer than the run sheet's `max_wait_seconds` gets the event `max_wait_expired`. With `on_expiry = "stop"` in the run sheet it is then `stopped`; otherwise it stays `paused`.

## BLE disconnect during a running stage

**You see.** While the link is down the stage is still `running`. `GET /wb/alerts` shows `run_health` naming `growbridge_response` and `capture` once the data is old enough. After the link is back the stage is either still `running` or `paused` with the event `disconnect_affects`.

**The system has.** Reconnected by itself, without replaying any command. Written nothing for the stage while offline. On the first tick with the link back, checked four things: a level change in the run sheet fell inside the outage (`due_action`), the device differs from what was applied or cannot be read (`device_differs`), a write has an unknown result (`unknown_result`), the outage was longer than the run sheet's `sampling.max_gap_seconds` (`gap_too_long`). Any one of them pauses the stage. None: the gap is recorded and the stage continues.

**You do.** Nothing if the stage is `running`. If it is `paused` with `disconnect_affects`, the system resumes it by itself once device control is on (when the run sheet writes to the device) and automatic irrigation is on (when the run sheet has an automatic irrigation), the link is connected, readings are fresh, the pump interlock is clear, the server clock has not stepped, the device state is readable and nothing is unsettled, and this has held for the run sheet's `sampling.interval_seconds` (checks on the device at most every 30 seconds). A switch that is off is named in the pause notice instead of a promised resume (code `auto_resume_blocked`): switch it on in the local configuration and restart the service, or resume by hand. It puts back any channel that differs from the run sheet and records an `outage_realign` intervention. You see the info alerts `auto_resume_pending` and then `auto_resumed`. To keep the stage paused, press **Keep paused** on the stage page: it then waits until a person resumes it, also after a restart. If the longest wait (`max_wait_seconds`) runs out first, the critical alert `auto_resume_expired` names the condition that failed last; check the device and resume by hand. If the link does not come back, check the AC5 and the distance to it on site. The device is told nothing while the link is down, so it keeps its last settings.

## Readings stale

**You see.** The stage is `paused` with the event `readings_stale`. The link is up.

**The system has.** Found no valid reading for longer than the run sheet's `sampling.max_gap_seconds`, and paused the stage.

**You do.** Check that `growbridge status` shows current sensor values, and check the sensor on site. A stage paused for stale readings resumes by itself once the conditions have held for the stable window, as after an outage. If you resume by hand, do it only once readings are fresh: otherwise the stage is paused again on the next tick.

## Device state unreadable while connected

**You see.** The stage is `paused` with the event `readings_stale`, and the alert `auto_resume_pending` (the pause may end by itself; `stage_waiting` only after its longest wait). The `wf_history` row carries `"reason": "state_unreadable"`; in `wf_events` the event id contains `state-unreadable`.

**The system has.** Kept the link and fresh readings, but failed to read the device state (levels and modes) back. A failure shorter than `sampling.max_gap_seconds` is tolerated and the schedule continues; any successful read restarts the count. Once the failure outlasted the limit, the executor reported it and the stage was paused. A protection level that cannot be read back is sent again, at most every 30 seconds. After an outage, an unreadable state counts as a difference and gives `disconnect_affects` instead.

**You do.** Look for read errors in the log. Then send resume: it reads the device itself, and `not_connected` means the state is still unreadable.

## A write with result unknown

**You see.** An action record with `"state": "unknown"`. A `running` stage is `paused` with the event `result_unknown`. Manual writes are refused with `unsettled`, except pump-off. Care rules and idle levels leave the channel of the unknown action alone (refused with `unsettled`) and keep running on the others; the critical alert `write_refused` (reason `unsettled`) names that channel until no action on it is unknown.

**The system has.** Sent the write and received no receipt, lost the link while sending, or could not read back. It does not send the write again. The one exception is a level a protection rule holds: while the rule's trigger holds, that level is sent again at most once per 30 seconds (see **Holding a level** in the [Control and safety model](Control-and-Safety-Model.md#protection-rules-outlive-the-stage-right)). On resume, on takeover and during a recovery check it reads the device and settles each unknown action as applied or not applied. That needs a live link, fresh readings and a confirmed stop of the old write path. Pump actions are never settled this way.

**You do.** Wait for fresh readings and resume. If resume is still refused, or the stage is `manual`, look at the device and record what you saw:

```http
POST /wb/stages/STAGE_ID/onsite-check

{"note": "light at 40 %, pump off"}
```

The request is accepted in `paused`, `manual` and `recovery_check`. It stores your name and note, marks every unknown action as settled, clears the pump interlock and marks the old write path as stopped. It trusts you, on either entry: send it only after you have looked at the device.

## Pump-off unconfirmed (interlock)

**You see.** An irrigation answers `"state": "unknown"` with `pump off unconfirmed; interlock set`, or your own pump-off was not confirmed, which sets the interlock too. Writes other than your own pump-off, start and resume are refused with `interlock`. A live stage may move to `recovery_check` with the event `pump_off_unconfirmed`.

**The system has.** Tried pump-off twice at the end of the irrigation and set the interlock. While pump-off is not confirmed, the executor sends it again on every tick with a live link and reads it back; it reports the event and the stage loses all write rights. When it is confirmed, and the old write path is confirmed stopped, the interlock clears by itself. When it is confirmed but the old write path is not confirmed stopped, the interlock stays and the executor repeats pump-off every 30 seconds, or on the next tick on any sign that the pump may be on (the full list is under **The pump-off interlock** in the [Control and safety model](Control-and-Safety-Model.md)). Protection rules still act.

**The stage may resume by itself.** On an SSH edge (the Pi) the edge sends its stored pump-off when its session with the server ends and reports that on the next connect. When the link comes back, the interlock path reads the pump back as off and the interlock clears. The stage then leaves `recovery_check` for `paused`, and if it was `running` (or paused by an outage) it resumes by itself (reason `pump_off_cleared`, alerts `auto_resume_pending` then `auto_resumed`) once both pieces of evidence are in: that read-back, and the edge's report that it sent the pump-off of that same run. The `recovery_exit` row says which it had: `clearance` `edge_confirmed` (both), or `readback_only` (the read-back alone). A `readback_only` pause is asked about again every 30 seconds, because the edge's report is usually taken a moment after the stage left the check. For that reason no `stage_waiting` warning opens at once: it comes only if the stage is still paused one automatic check (30 seconds) after the recovery ended. The `auto_resume` row then records the evidence it resumed on. Without the edge's report (none, unreadable, `sent` false, another run's), or on a transport without the edge guard, the pause waits for you.

**You do.** You can switch the pump off at once, in every state of the stage and also with no stage: "Switch the pump off" on the stage page, "Pump off" in the device panel, or `POST /wb/pump/off` with a new `request_id`. It needs no takeover and no hand control, only a live connection, and it is refused while the service is still starting. You see whether it was confirmed. It does not clear the interlock, also when it is confirmed; the executor's own confirmed pump-off does that, usually a moment later. In every case go to the pump. If it runs, switch it off at the AC5 or cut its power. Then read the stage. Once the interlock has cleared, a stage in `recovery_check` leaves it by itself when the other checks pass. If it stays there, send the on-site check above; the stage returns to `paused`, or to `manual` if it was taken over. Then resume, unless it resumes by itself as described above (press **Keep paused** to prevent that). With no live stage there is **no route** to clear the interlock by hand; the executor keeps trying pump-off.

## A change made on the device panel

**You see.** The stage is `paused` with the event `external_change`.

**The system has.** Compared, on every tick, the level and mode of each channel with what it last applied. Someone changed a channel at the AC5 panel, in the app or with a device timer, and the executor paused instead of overwriting it. The same event is reported when writes to one channel fail three times in a row.

**You do.** Decide whether the change should stay. To return to the run sheet, take over and hand back; the handback answer lists the differences, and `{"accept_as_intervention": true}` records them. The executor's next writes also put the channel back into manual mode on the device. If writes keep failing, check the device and its wiring before you resume.

## An exhaust level the controller does not hold

**You see.** A write of the exhaust at a low level (for example 20) fails with "read-back level differs from 20", the device shows 25, and the stage is `paused` with `external_change`. Or, with `exhaust_min_level` set, the run-sheet check reports `level_below_minimum`, a write is refused with `scope` (`level_below_minimum`), or startup refuses the idle exhaust.

**The system has.** The SF-GGS-PS5 runs its blower at 25 when it is written 1 to 24 (seen on 2026-12-07; 25, 35 and 40 to 100 read back exactly). Without `exhaust_min_level` DiAGRI does not know this: the write is sent, the read-back shows 25 and the executor pauses. With it, such a level is blocked in the run sheet and refused before anything is sent; 0 (off) is always allowed.

**You do.** Set `exhaust_min_level = 25` in the [configuration](Configuration-Reference.md) and restart, after changing any idle exhaust between 1 and 24 to 0 or 25. Check the approved safety rules too: a rule that sets the exhaust between 1 and 24 raises `safety_below_minimum` and its protection would be refused, so approve a corrected set (a new set with such a rule is refused). Plan the exhaust at 0 or from 25. A stage approved before needs a renewed approval, which is refused while its run sheet still sets the exhaust below 25: stop it and file a run sheet with 0 or 25 and more (`redo`). A stage that already paused this way without the setting: take over and hand back; the executor writes the run sheet's current level, so a stage still at the low step pauses again.

## Clock anomaly

**You see.** The stage is `paused` with the event `clock_anomaly`.

**The system has.** Seen the wall clock step by more than 5 seconds against the monotonic clock between two ticks ([`executor/outage.py`](../../../src/growbridge/executor/outage.py)). It paused the stage. Care rules continue from the last trusted time plus elapsed monotonic time.

**You do.** Check the time of the host and fix its time synchronization. Then resume the stage that the `clock_anomaly` paused. Only an operator can resume a paused stage or hand a manual one back, so a stage that the anomaly paused and that runs again under a new write right tells the executor that an operator has checked the clock, and the step seen earlier is forgotten (`_clock_checked` in [`executor/engine.py`](../../../src/growbridge/executor/engine.py)). A different stage that starts while the suspicion stands does not clear it: it is paused with `clock_anomaly` too, and resuming either of the paused stages clears it. No restart is needed. If the clock steps again, the stage is paused again.

## Process restart and the recovery check

**You see.** After `serve` starts, every stage that was `pending_review`, `running`, `paused` or `manual` is in `recovery_check`, with `prior_state` set and no write rights.

**The system has.** Revoked every write right. Marked writes that may have been sent as `unknown`, without sending them again, and voided queued ones. Asked the transport to confirm that the old write path is stopped. Set the interlock if a pump action is unsettled. Kept the approvals. On every tick it tries to leave the recovery check, which needs: the old write path confirmed stopped, no interlock, no unknown action left after a read-back and, for a stage that was `running` or `paused`, a device state that can be read and, when the recovery was started by the restart, no further condition on what it shows (a device that differs is put back when the stage resumes). A recovery started by an unconfirmed pump-off (unless the edge's report of the run is already in, see "Pump-off unconfirmed"), an unconfirmed transport, unconfirmed end actions or a recovery-number change still needs a device that matches the run sheet. Care rules run again once the old write path is confirmed stopped and no interlock is set, except for a stage that was `manual`.

**You do.** Read the stage. A stage that was `running` or `paused` comes out as `paused`, and when the restart caused the pause it resumes by itself after the stable window (alerts `auto_resume_pending`, `auto_resumed`). If you want it to stay paused, press **Keep paused** on the stage page; otherwise you can resume it yourself. One that was `manual` comes out as `manual` with a new manual right. One that was `pending_review` comes out as `pending_review`: approve and start it as usual. If the stage stays in `recovery_check`, one condition fails: go to the device, check it, and send the on-site check. Your session survives a restart.

**The history says "Order not carried out".** The process ended while a pause, stop, takeover or abort was waiting for the device (`unfinished_order` in the `recovery_exit` row and in the alert `stage_waiting`). The stage does not resume by itself, and the system does not carry the order out for you. Look at the greenhouse. After a pause there is nothing to press again: the stage is already paused and stays so until a person resumes it. Give a stop, takeover or abort again, or resume the stage if you no longer want the order. A stage that was `manual` is still yours.

## The service does not start

**You see.** The workbench does not open, and the service log shows `serve` ending with an error and being restarted again and again. DiAGRI raises no alert then. If a database or its disk is the cause, each configured channel gets one message, "DiAGRI cannot start", after a minute of failed starts. The external heartbeat, if configured, reports the silence.

**The system has.** If a database or its disk is the cause, looked whether the pump may still be on, and switched it off once if so. The log says which:

- `the pump was switched off and read back off`.
- `the pump was read back off after an earlier failed start`: it was switched off in this fault already and is now left alone. Someone may have switched it on at the panel since.
- `the pump-off is not confirmed`: the next failed start tries again.
- `no pump-off is sent`, with the reason.
- `no pump-off is sent without the lock`: `daemon.lock` could not be taken. Either another DiAGRI service runs on this data directory and has the device, or the file is missing or cannot be read.

The log also says what became of the message: `the notice that the service cannot start, on channel <name>: accepted`, or `unknown` or `failed`, which is tried again later. `nobody is told` means that no channel is configured, and `no notice is sent` that there was no place to note it.

Light, exhaust and fan stay as they were, and no protection rule acts. See "When the service cannot start at all" in the [Control and safety model](Control-and-Safety-Model.md).

**You do.** Go to the pump first and check that it is off, unless the log says it was read back off. This matters most when the log says that this computer could not be read as the device's write host: `control.sqlite3` is then too damaged to show whose the device is, and nothing was sent. The same goes for `no pump-off is sent without the lock`. With the radio directly on the server, nothing else switches the pump off; an edge computer sends the pump-off it holds when its session ends. Then read the last error in the log. Free disk space, make the files writable, or close the program that holds a database locked. For a damaged file, keep a copy of the whole data directory first. If only `growbridge.sqlite3` is damaged, restore nothing: do what "Only the collection file is lost or damaged" says at the start of "Restore from backup or a new write host" below. For any other database, follow the steps there. The next good start switches the pump off once more, and stages that were running resume by themselves as after any restart. After those steps they do not: they need a new approval (step 7 there).

## Device control switched off

**You see.** Start, resume and handback are refused with `controls_disabled` when the run sheet writes to the device (a run sheet that only observes still starts). A refused handback leaves the stage in `manual`. A running stage that is refused again and again raises the critical alert `write_refused` (one per stage, channel and reason). After a restart, a stage in `recovery_check` that was `running`, `paused` or `manual` and whose run sheet writes raises `write_refused` at once, with the key `STAGE_ID:startup:controls_disabled`. While control is off, a pause that would end by itself stays paused (the condition `controls` fails).

**The system has.** Written nothing to the device. The other persistent refusals (`storage_guard`, `readback_failing`, `right_invalid`, `scope`, `host_unregistered`) raise the same alert; short ones (a link down, an interlock, stale readings) do not.

**You do.** Set `controls_enabled = true` in the configuration (or start with `--enable-controls`) and restart. The alert for a channel closes when that channel is written again or the stage is no longer running; the startup alert closes at the next start with control on. Then resume or hand back.

## An operation stopped halfway (`right_lost`)

**You see.** A takeover, stop, abort, pause or run-sheet switch was refused (often with `ledger_locked` or `database_locked`), and about two seconds later the stage is `paused` with the alert `stage_waiting` and the event `right_lost`. While `workflow.sqlite3` is locked, the stage still shows as `running`; the pause comes when the lock ends. After a refused handback the stage is in `recovery_check` for a moment and then `manual` again.

**The system has.** Taken back the stage's write right before the operation could finish, so the run sheet no longer writes. The device keeps its last state; care starts again within a few ticks once the control and workflow records are free, and protection rules and pump-offs work all the time.

**You do.** Press what you wanted again: take over, stop, abort or resume. The stage never resumes from this pause by itself. If the refusal comes back, see `database_locked` below. A refusal with `stage_changed_concurrently` means that the stage changed at the same moment, for example because care got its write right back during a takeover: look at the stage and press again.

## Restore from backup or a new write host

**Only the collection file is lost or damaged** (`growbridge.sqlite3`, which is in no backup). Restore nothing and skip the steps below. Stop the service, move away together what is left of `growbridge.sqlite3` and its `-wal` and `-shm` files, and start the service again. Leave the six databases and the files whose names begin with `control_late` alone, and do not raise the recovery number. Only the readings that were not archived yet are lost.

A restore of the other databases and a new write host both end with a higher recovery number, which voids every earlier write right, approval and session.

1. Stop the daemon. If it still runs with the alert `ledger_unwritable` open, first follow that row under "Other alerts" below: the backup ready, and the pump checked at the tent. For a new host, first make sure the old host can no longer write: remove its service and its configuration ([architecture document](../../diagri-agent-architecture.zh-CN.md), section 12.2). The code does not do or check this.
2. Put the databases back. There is no restore command. Move the old `*.sqlite3` files of the six databases and the `-wal` and `-shm` files next to them out of the data directory, then copy the six backup files in. Two more files are in no backup: `growbridge.sqlite3` holds the readings received since the backup, and `control_late.sqlite3` may hold the only record of a pump-off, of an unknown result or of the pump interlock.
   - **Same machine:** leave a sound `growbridge.sqlite3`, `control_late.sqlite3` and the `-wal` and `-shm` files next to them, if they are there, where they are.
   - **New machine:** in every case first check at the tent that the pump is off. Then copy from the old machine once its service is stopped and can no longer write, and before step 3, the first command that opens the control records and takes over what `control_late.sqlite3` holds. Copy every file together with its `-wal` and `-shm` files, if they are there. If all six databases of the old machine are sound, copy those instead of the backup files; otherwise use the six backup files, never a mix. Copy `control_late.sqlite3` in either case. Copy `growbridge.sqlite3` only if it is sound: a damaged one can keep the service from starting, and without it only the readings that were not archived yet are lost. Step 3 is needed with the old machine's own databases too.

   The file list, how to tell whether a database is sound and what to do when `growbridge.sqlite3` is damaged as well are under "Restore a backup" in [Notifications, daily reports and backup](Notifications-Reports-and-Backup.md). Not verified.
3. Raise the recovery number:

   ```sh
   .venv/bin/growbridge recovery bump --reason "restored from backup"
   ```

   You should see `Recovery number is now N; confirm the safety config and review live stages`. `a daemon is running on this data directory; stop it first` means step 1 is not done.
4. New host only: `.venv/bin/growbridge host register`. It is refused with `another host is registered for this device` when the restored control database names the old host. There is **no command** to replace the registered host. The check compares the `host_id` file in the data directory with the control database, so moving that file along with the databases moves the registration. Not verified.
5. Start `serve` and log in again. The old cookie is refused with `session`.
6. Approve the safety configuration again: [Enable DiAGRI](Enable-DiAGRI.md), step 8. The one approved under the old number is not valid.
7. Every unfinished stage is in `recovery_check`. If the device differs from the run sheet it stays there until you send the on-site check. It then returns to `pending_review` with its approvals void. Approve and start it again. Starting sets a new start time, so the stage's duration counts from there.

## A stuck compute attempt

**You see.** `GET /wb/compute` lists the attempt under `stuck` with a `reason`: waiting for reconciliation (the outcome of a submit is unknown), an error from the last poll (`outcome_unknown`: the cluster's job list does not show the job), no refresh for an hour, or results nobody has fetched for an hour (`not_fetched`, also of a failed job; a large transfer that is still running is listed too). `since` is when the wait began; for a job that is not listed, when it was first missed. The quota of an attempt that is not charged yet stays reserved. A finished attempt (`done` or `failed`) is also listed while its directory could not be removed (`cleanup_failed`) or its job may still run (`cancel_failed`, `cancel_unknown`, `orphan_not_cancelled`).

**The system has.** Every minute the tick looks again at attempts nobody has answered for: an unanswered submit older than 5 minutes is looked up by its job name and never submitted twice; a queued or running job is polled and settled when it ends. A job that is not in the list has not failed: it may have finished long ago or still be running. The attempt stays open, nothing is charged, its remote directory is kept, and the tick keeps looking; if the job is listed again, the attempt goes on by itself. Until then exactly the same work is refused with `state` (`attempt_unresolved`). A Slurm state the code does not know cannot be polled: the tick records the error and keeps trying. A remote directory is deleted in two cases only: the results were fetched, verified and recorded, or an operator settled the attempt.

**You do.** First check on CSC (MyCSC or `squeue`/`sacct`) what became of the job named `gb-<attempt id>`. For `not_fetched`, have the researcher call `fetch_compute_artifacts` again with the attempt id: a job that was seen to complete is fetched by its name, listed or not. While a transfer of this attempt is still running, a second fetch is refused (`attempt_fetch_running`) and does no harm. A job never seen to complete is not fetched automatically, as half an output could pass for the whole: before you settle, copy what you need yourself from `gb-<attempt id>/out` under `FIRECREST_WORKDIR`. **Settling deletes that directory, including results that have not been fetched.** Only then settle the attempt:

```http
POST /wb/compute/attempts/ATTEMPT_ID/settle

{"reason": "job 123456 finished on CSC but is no longer listed; outputs copied by hand"}
```

It needs a re-authentication, which your login covers for its whole 8 hours. The attempt becomes `failed`; if its usage was not charged yet, the whole reservation is charged (the real use is unknown), your name and the reason are stored, and the service tries to cancel the job and remove its directory (what fails is written into the attempt's `error`). If the cleanup or the cancel failed, the attempt stays listed: settle it again (**Clean up again** on the Compute page), which repeats only that step and changes neither the phase nor the charge. A failed attempt whose job may still run, or whose files were not fetched, is cleaned up in the same way, and that charges nothing more. Otherwise settling twice is refused with `state`. Nothing retries a failed attempt: if the work is still needed, the researcher submits it as a new job. If the job's outputs are still on CSC you can instead leave the attempt alone and fix the cause (credentials, network); the tick resumes by itself.

## Compute outputs too large

**You see.** `GET /wb/compute` lists the attempt under `stuck` in the phase `needs_review` with a reason that starts with `output limit:`. It names which limit was hit: the number of files, the total listed size against the template's `max_storage_gb`, or the bytes that actually arrived. The researcher's `fetch_compute_artifacts` is refused with `state` and is not retried.

**The system has.** Refused before any download when the listing already breaks a limit, or when one file alone does not fit in what is left. Each download is watched: a quarter of a second at a time the size of the file on disk is checked, and the transfer is cancelled as soon as it passes the limit; then everything that fetch had downloaded is deleted, so the disk of the daemon's machine (which also holds the archive) is not filled. The remote files stay on CSC. Expect the disk to briefly hold somewhat more than the limit before the watchdog reacts: at most what the link carries in 0.25 seconds (about 31 MB at 1 Gbit/s) plus a chunk, and it is deleted again at once.

**You do.** Look at the job's output directory on CSC (`FIRECREST_WORKDIR/gb-<attempt id>/out`). If you need any of the outputs, copy them by hand first: settling deletes them on CSC. If the size is a mistake in the template or a parameter, fix that. Then settle the attempt. Nothing retries a failed attempt: if the work is still needed, the researcher submits it as a new job. To close the attempt:

```http
POST /wb/compute/attempts/ATTEMPT_ID/settle

{"reason": "outputs 80 GB against a 5 GB reservation; template fixed"}
```

Settling marks the attempt `failed` and removes its remote directory. A larger limit needs a new template version with a higher `max_storage_gb`.

## A fetch was refused

**You see.** A literature task ended `needs_attention` with the reason "ended without proposing an evidence card or reporting that no sources were found", or its trace shows `fetch_source` answering with a denial that names a reason. The literature agent reads a page only through `fetch_source`, and a refused fetch archives nothing.

**The system has.** Every refusal names its reason (the `reason` of the denial, registered in [`denial_codes.py`](../../../src/growbridge/denial_codes.py), with a text in the workbench in both languages). A run goes on after a refusal and may try another source. Because a web server can write words even within a host name or a media type, a refusal repeats a host only when it is the host of the address the agent passed (a host that a redirect chose is shown as `redirect`) and a content type only from a fixed list of common types; anything else is shown as `unrecognised`.

| Reason | Meaning | What you can do |
| --- | --- | --- |
| `scheme_not_allowed` | The address is not `http` or `https`, or it carries a user name or password. | Nothing: this is never fetched. Ask for a task on another source. |
| `host_not_resolved` | The host name did not resolve to any address. | Check the spelling; the site may be down or the name wrong. Try again later. |
| `address_not_public` | The host, or a redirect, resolves to an address that is not public (private, loopback, link-local and similar). | Nothing, by design: the server never fetches an internal address. |
| `http_status` | The final answer was not 200; `status` gives the code. | A 404 or 403 means the page is gone or closed to programs. Use another source; a 5xx may pass. |
| `too_many_redirects` | More than 5 redirects. | Find the page's final address and name it in the task. |
| `content_type_not_allowed` | The page is not HTML, plain text or PDF. | Find a text or PDF version of the source. |
| `source_too_large` | The page or file is over the size limit (`max_source_bytes`, 20 MB by default). | Raise the limit in `[literature_limits]`, or use a shorter source. |
| `fetch_timeout` | The server did not answer in time. | Try again later. |
| `fetch_failed` | Any other failure of the fetch: a malformed address, a redirect without a target, a compressed answer that is broken or of an unsupported kind, a connection that failed. | Try again; if it repeats, the page cannot be fetched this way. |
| `no_readable_text` | The page held no text that could be read (an empty page, a page that needs a script, a scanned PDF). | Use another source or a text version. |
| `pdf_unreadable` | The PDF could not be read: damaged, encrypted, too complex, or its text extraction hit the time or memory cap of its child process. | Use another source. |
| `literature_run_limit` | The run already made its `fetches_per_run` fetches (15) or `web_searches_per_run` searches (5); `tool` and `limit` say which. | Raise the limit in `[literature_limits]`, or ask for a narrower task. |
| `page_out_of_range` | `read_source` asked for a page after the last (`pages` is the count). | Nothing: the agent reads again. |
| `source_not_read_in_run` | A card or `read_source` named a source this run did not read. | Nothing: the agent must fetch or search first. |
| `source_file_missing` | A source file a card rests on (or `read_source` needs) is missing from `sources/`, damaged or unreadable; the denial names its `sha256`. Raised when a card is proposed and by the workbench source download. | Restore `sources/` from where it was copied. The database keeps the sha256, so you can tell which file is the one. |
| `source_backend_failed` | A paper or web search failed (OpenAlex or the web search tool; `backend` says which). Not a fetch refusal. | Check that the server reaches the service, then try again. |

If every tool answers `unavailable`, the service is not set up: `literature_search` is `false`, or the source store is missing.

**You do.** Read the denial in the task's trace or in the conversation, apply the row above, and start a new literature task with a better source or a different topic. Verification of what the run did propose is yours too: open the evidence page of the workbench (`/workbench`, Evidence), where a literature card shows its quote, the source address, the three checks (`quote_found`, `value_in_quote`, `doi_matches`) and a button to download the archived source (always as a file, never opened in the page), and verify the card only when the quote supports the claim. Until you do, the other roles see none of its words.

## A model run went wrong: use its trace

**You see.** A model task (orchestrator, planner, researcher, auditor, literature) ended `needs_attention`, gave a wrong answer or called a tool in a way you did not expect, and the log does not say why.

**The system has.** Nothing, unless `model_trace` was on. With `model_trace = true` in the configuration, each model role run writes one JSONL file, `<data_dir>/model_traces/<YYYY-MM-DD>/<task_id>-<HHMMSS>-<4 hex>.jsonl` (directories mode 0700, files mode 0600). Its first line records the run's settings, all but the `token`. A failure to write a trace never changes the run. The trace is not an archive record: see [Data, archive and traceability](Data-Archive-and-Traceability.md).

**You do.**

1. Turn on `model_trace` and restart `serve`. It records runs from then on, not the one that already happened. Traces hold prompts, user messages, web content, thinking and full tool results in clear text. DiAGRI never deletes them.
2. Run the task again, then find the file: the date folder, then the task id from the task list in the workbench.
3. List it with `growbridge trace show FILE` (add `--full` for long values). It needs no configuration and prints the run step by step. If the file is cut off, it prints what it could read and exits 2.
4. Run it again against the current code with `growbridge trace replay FILE`. The model replies come from the file, so there is no model call and no cost. The command works on a temporary copy of the data, under the settings the trace records, and never starts the device link. It reads the configuration file only when it falls back to the configured data directory (or for an older trace that does not record its settings). It prints one line per tool call, `ok` or `DIFFERENT`, and stops at the first difference, with the tool name, input and a diff. Recorded model replies the replay never used are a difference too. Exit 0 means every step was the same, 1 a difference, 2 that the run could not be replayed. `--keep-going` goes on after a difference; `--keep-copy` keeps the copy to look at.
5. Turn `model_trace` off when you are done, and delete the traces you no longer need.

**Which data the replay starts from.** In order: `--data-dir DIR`, the pre-run copy next to the trace (`<trace name>.pre/`), then the configured data directory. Only a pre-run copy gives a reliable replay. With any other source the output says `results are for reference only`: the data have changed since the run, so a step that reads state can differ without the code having changed.

**Why a trace from `serve` replays only for reference.** `serve` does not make pre-run copies, so its trace usually has none. Replaying it against the current data directory often differs from the first step that reads state, for example a task that has ended since. The dev workbench with `--trace` makes a pre-run copy before each run ([Setup, testing and CI](Development-Setup-Testing-and-CI.md)). To get a reliable replay of a run on a real host, copy the data directory before you run the task again and pass it as `--data-dir`.

**Known limitations.**

- Tools that reach outside the machine return their recorded result and their handlers do not run (`search_papers`, `search_web`, `fetch_source`, `submit_compute_job`, `get_compute_job`, `fetch_compute_artifacts`). `read_source` is not one of them: it runs for real, against the archived sources.
- The replay reads the original data directory's `sources/` (the configured or recorded `data_dir`), read-only, and never copies or writes it. Replay with `--data-dir` pointing at a moved or backed-up copy, or on another machine, and `sources/` is not there unless you carried it along: `read_source` then shows an `unavailable` difference that names the sha256 of the missing file (no crash, nothing written). Copy `sources/` together with the data directory. What `submit_compute_job` and `fetch_compute_artifacts` write does not happen in a replay, so a later local step that reads their output can show a difference that is not a change in the code.
- A restored backup is not a supported source: it has no files under `archive/` and `agent_work/`.
- The replay does not change the database contents of its source, but SQLite may create `-wal` and `-shm` side files next to a live database it reads. A pre-run copy stays byte-identical.

## Other alerts

| Alert kind | Meaning | What to do |
| --- | --- | --- |
| `runtime`, key `write_host` | This machine is not the registered write host. BLE stays closed. | [Enable DiAGRI](Enable-DiAGRI.md), step 3, then restart. |
| `run_health` | The message names the failing probes: `growbridge_response`, `executor_evaluation`, `capture`, `archive_write`, `control_write`, `alert_write`, `oldest_undelivered_alert`, `offsite_backup`. | Follow the probe: device link, daemon, notifications or backups. `control_write`: the control records could not be written for 60 seconds; follow the row `ledger_unwritable`, or `database_locked` (key `control`), below. `alert_write`: alerts could not be stored in `observer.sqlite3` for 600 seconds. They show on the workbench, and critical ones are sent to you; milder ones are sent once the file can be written. Close any other program that has it open on the server, and check the disk space. Do not restart the service first: a crash loses the alerts that wait, and so does a stop while the file still cannot be written. Only a damaged file (the log says `observer.sqlite3 is damaged`) needs a restart: note the open alerts, then follow "Restore from backup or a new write host" above. |
| `tick_step` | One step of the tick raised an error; the key is the step. The other steps still run. | Read the log. The alert resolves when the step succeeds again. If `ledger_unwritable` is open too, read that row first and do not restart yet. |
| `samples_waiting` (key `archive`) | Another program has held the write lock of `archive.sqlite3` for 60 seconds or more, so new samples are not in the archive yet. They stay in `growbridge.sqlite3` and none is lost. Warning. The archiving and the backup check do not wait for the lock, so they do not hold up the tick or the pump's switch-off. | Close any other program that has the archive file open on the server. The samples are added within a few ticks, each to the stage it belonged to when it was received, and the alert resolves. After 600 seconds `run_health` names `archive_write` as well. |
| `database_locked` (key `control`) | Another program has held the write lock of `control.sqlite3` for 60 seconds or more, for example a database tool with a change it has not saved. Critical. Pump-offs and protection still reach the device; their records wait in `control_late.sqlite3`. With device control off (`controls_enabled`), protection rules write nothing and the workbench's "Pump off" is refused too (`controls_disabled`): switch the pump off at the tent, on the controller. Every other device action is refused (`ledger_locked`). | Close any other program that has the file open on the server. The next tick adds the records and the alert resolves. Do not restart the service during the lock: a start then waits 5 seconds and fails, and until the lock ends there is no protection and no watchdog, and at most the one pump-off of a failed start. Do not delete or edit `control_late.sqlite3`: it may hold the only record of a pump-off. |
| `database_locked` (key `workflow`) | Another program has held the write lock of `workflow.sqlite3` for 60 seconds or more. Critical. Pump-offs and protection still reach the device; with device control off (`controls_enabled`), protection rules write nothing. A running stage goes on writing its schedule, but pause, stop, takeover and everything else people do is refused (`database_locked`), and nobody can sign in. | Close any other program that has the file open on the server; the alert closes in the next tick. Look at the page before you press again: a device test may have run and lack only its record. To stop the pump, press "Pump off" if you are signed in; otherwise, and always while device control is off (`controls_enabled`; the workbench then sends no pump-off, `controls_disabled`), switch it off at the tent, on the controller. A pump-off pressed in a hand session is in the control records but not in the session's list. Do not restart the service during the lock. What waits in memory would be lost, and while a stage is open or still under care the service does not start again: it waits 5 seconds, then fails. Until the lock ends there is then no protection and no watchdog, and at most the one pump-off of a failed start. |
| `database_locked` (key `agents`) | Another program has held the write lock of `agents.sqlite3` for 60 seconds or more. Warning. Device control still works; the AI roles' work is paused. | Close any other program that has the file open on the server. Do not restart the service meanwhile: the record of an AI answer that has just come in could be lost. The work goes on and the alert resolves by itself. |
| `database_locked` (key `compute`) | Another program has held the write lock of `compute.sqlite3` for 60 seconds or more. Warning. Device control still works; compute jobs and the AI roles' tool calls are paused. | Close any other program that has the file open on the server. The work goes on and the alert resolves by itself. If settling a job was refused meanwhile, or the job is still listed, settle it again. |
| `ledger_unwritable` (key `control`) | The control records cannot be written: the disk is full (`full`), the file is read-only (`readonly`), the disk reports errors (`io`) or the file is damaged (`damaged`). Critical. Pump-offs still reach the device, protection only while a record of it can be kept, and with a damaged file only while the rules can still be read (do not count on it); every other device action is refused. With a full disk this alert still shows and is sent, from memory; nobody who is not signed in yet may be able to sign in. | **Disk full:** free disk space on the server; the alert closes by itself after a write succeeded. **File damaged, or the alert stays open although there is room,** in this order: (1) Treat protection as stopped. Look at the tent's temperature, light and exhaust at once, and set them on the controller itself if needed: the workbench can then only switch the pump off. With device control off (`controls_enabled`) it cannot do even that (`controls_disabled`): use the controller for the pump too. (2) Do not stop or restart the service until a usable backup is ready, or the cause is found and can be removed: the running service can still switch the pump off by itself, and after a restart it may send nothing at all. (3) Check at the tent that the pump is off. If it is on, switch it off there first, on the controller. Then stop the service. (4) Keep a copy of `control.sqlite3` and `control_late.sqlite3`, each with the `-wal` and `-shm` files next to it. (5) For a damaged file, follow "Restore from backup or a new write host" above. There is no protection until you have approved the safety configuration again (step 6 there). For another cause, remove it and start again. Never delete `control_late.sqlite3`: it may hold the only record of a pump-off. |
| `spare_ledger` (key `control`) | At the start, `control_late.sqlite3` could not be read. Warning. With `controls_enabled` on, the pump is locked until a pump-off is confirmed. | Stop the service, keep copies of the files whose names begin with `control_late`, move them away and start again. |
| `action_archive` (key `waiting`) | Copies of device action records into `archive.sqlite3` failed: the file is locked, or the disk is full or cannot be written. The records are safe in `control.sqlite3`, and no device command waits for the copy or fails with it. Warning. | Nothing if it closes by itself: the tick writes the records as soon as the archive takes them. If it stays open, check the disk space and close any other program that has the archive file open. |
| `action_archive` (key `refused`) | The archive refuses single action records, or their row in `control.sqlite3` cannot be read. The research data lacks them; the technical details name up to 20 requests and the first error. Warning. | Send the technical details to an administrator. A record is tried again when its action changes and after each restart; the alert resolves once none is refused. |
| `pump_unexpected` (key `pump`) | The pump read back as on while DiAGRI was not irrigating. The text says whether the switch-off was confirmed. | Critical. Check the pump and the panel: someone or a panel timer switched it on. If the text says unconfirmed, the interlock is set; do an on-site check. |
| `pump_unreadable` (key `pump`) | The pump outlet cannot be read from the device status, so the watchdog cannot tell whether the pump is on. Warning. | Check the device link and that the status contains the outlet block (a firmware or format difference). It resolves when a status can be read again. Latched: see below the table. |
| `pump_watchdog` (key `step` or `intervention`) | `step`: the watchdog itself failed. `intervention`: the `unexpected_watering` intervention could not be recorded (the pump was still switched off). Critical. | Read the log. `step` resolves after a step that read the pump; `intervention` after a later intervention is recorded. Latched: see below the table. |
| `frozen_reading` (key = sensor) | A sensor has reported exactly the same value for longer than its threshold. Critical when a protection rule uses it, otherwise warning. A stage whose rules depend on it is paused (event `alert_pause`, `rule` `frozen:<sensor>`). | Check the probe and its cable. The alert resolves when the value changes or the sensor leaves the check. Resume the stage once the sensor works or the rule is changed. |
| `frozen_watch` (key `check`) | The frozen-reading check itself is failing. Critical. | Read the log. It resolves after a completed check. |
| `light_dark` (key `light`) | Since `since_at` the light's effective level has been at least 10 % while PPFD stayed below 5 µmol m⁻² s⁻¹, for 15 minutes or more. Critical. Informs only: the stage is not paused. | Check that the lamp has power (its plug and the outlet it is on), that the dimmer cable is in the controller's LIGHT port, not LIGHT2, and that the PPFD probe's cover is off and the probe sits under the lamp. It resolves at the first sample with the light on and PPFD at 5 or more; the night does not resolve it. |
| `light_watch` (key `check`) | The light check itself is failing. Critical. | Read the log. It resolves after a completed check. |
| `task_missed` (key `stage:task:due`) | A manual task occurrence is past its on-time deadline and has no record. Warning. | Do the task if it can still be done and enter its record in the console; the alert resolves when a record arrives. |
| `measurement_missing` (key `stage:task:due`) | A measurement task is recorded done, but 2 hours after the record no current measurement of the experiment is timed between an hour before the task was due and its deadline. Warning. | Enter the measurement with its true time, or correct the task record if nothing was measured. The alert resolves when a measurement in the window exists. |
| `measurement_outside_window` (key `stage:measurement`) | A current measurement is timed outside the window, so the snapshot will leave it out. Warning. | Check the time entered. Replace the measurement with a corrected one; the alert resolves when it is replaced. |
| `stage_checks` (key `check`) | The stage checks themselves are failing. Critical. | Read the log. It resolves after a completed check. The other alert rules still run. |
| `audit_finding` | The auditor found something a person should act on. Info or warning; it pauses nothing. The message says what. | Read the finding and the auditor's note in the project conversation, then act on the stage yourself if needed. |
| `audit_schedule` (key `schedule`) | Scheduling the audits raised an error. The other model tasks still ran. | Read the log. Audits resume when scheduling works. |
| `audit_task` (key `audit:stage`) | An auditor run failed or ended needing attention. Warning, one per stage: later failed audits of the same stage add to its count. It pauses nothing; stage execution is not affected. | Read the log and the task the message names, and check the SDK and credentials. It resolves when an audit of that stage ends `done`, or once the stage is no longer the active one. |
| `write_refused` (key `STAGE_ID:CHANNEL:CODE`, or `STAGE_ID:startup:controls_disabled`) | Writes to a channel keep being refused for a lasting reason: `controls_disabled`, `storage_guard`, `readback_failing`, `right_invalid`, `scope` or `host_unregistered`. Critical. | See "Device control switched off" for `controls_disabled`; for the others fix the cause named in the message. Resolves when the channel is written again or the stage is no longer running; a stage that cannot be read keeps it open. The startup alert (channel `*`) resolves at the next start with device control on; while it is open, no per-channel `controls_disabled` alert opens. |
| `safety_below_minimum` (key `safety`) | The safety set in force has rules that set a channel below the controller's minimum, so those protection writes would be refused. Critical. | Approve a safety set whose rules use 0 or the minimum and more (see "An exhaust level the controller does not hold"). Resolves once it is in force. |
| `auto_resume_pending` | A pause that ends by itself is waiting for its stable window. Info. When its text says it does not resume by itself (code `auto_resume_blocked`), a local switch the run sheet needs is off. | Nothing, or press **Keep paused** on the stage page to keep it paused (the alert then closes within about 30 seconds). If a switch is named: switch it on in the local configuration and restart the service, or resume the stage yourself. Resolves when the pause ends. |
| `auto_resumed` | The system resumed the stage and put back the channels the message names. Info. | Check the recorded `outage_realign` intervention if you care what changed. Resolves as soon as it is sent. |
| `auto_resume_expired` | The longest wait ran out before the stage could resume by itself. The message names the condition that failed last (`link`, `readings`, `interlock`, `controls`, `clock`, `state_unreadable`, `unsettled`, `refused` or `window`). Critical. | Fix that condition, check the device and resume by hand. Resolves when the stage moves on. |
| `stage_waiting` | The system paused a stage or put it into the recovery check, and the stage waits for a person (a pause that ends by itself raises `auto_resume_pending` instead, until its longest wait ran out). The message names the event and its detail. | Find the event in the sections above. The alert resolves when the stage leaves that state. |
| `backup`, `backup_unconfigured` | A backup failed, or no `backup_dir` is set. | [Notifications, daily reports and backup](Notifications-Reports-and-Backup.md). |
| `notify_unconfigured` | No notification channel is configured. Alerts are recorded but not sent. | [Notifications, daily reports and backup](Notifications-Reports-and-Backup.md). |
| `monitor_unconfigured` | Neither heartbeat URL is set, so nobody is told if the host or the run stops. | Set `GROWBRIDGE_HEARTBEAT_HOST_URL` and `GROWBRIDGE_HEARTBEAT_RUN_URL`; see [Notifications, daily reports and backup](Notifications-Reports-and-Backup.md). |
| `external_monitor` (key `host` or `run`) | A heartbeat or failure signal was not delivered. | Check the monitor URL and the network; see the same page. |
| `model_client` | Model roles are off. Stage execution is not affected. | Check the SDK and credentials. |
| `task_deadline` (key = task id) | A model task was still open at its deadline, so it was moved to `needs_attention`. Warning. Audits and literature tasks have a deadline. An audit's is a day after it opens: an audit here is one whose run never finished, because the process stopped during the run or the run raised (then `audit_task`, above, says so too). A literature task's starts when its run starts and lies the literature run cap plus 50 minutes later (one hour by default); a task still in the queue has none, so a literature task here is one the process stopped during. The task that depended on it has already been released and goes ahead without its sources (its context says the dependency needs attention); a retry makes a new literature task that nothing waits on. Stage execution is not affected. | Read the log and the task the message names. It resolves at the next tick (within a second) once the task no longer waits on a person: it ended or finished, or it was moved back to `in_progress` and can still be run (it runs while model roles are on). It stays open while the task is in `needs_attention`, or moved back but never run again (the dispatcher runs a task once per trigger, and a task passes its deadline only once). Settle it with `POST /wb/tasks/TASK_ID/end` (with a reason) or `POST /wb/tasks/TASK_ID/retry`, which ends it and creates a new task with the same question and a fresh deadline (a day) that the loop runs; either way the alert closes at the next tick. A retry that passes its deadline again raises its own alert, keyed by the new task's id. |
| `agent_task` (key = task id) | A model task other than an audit failed (code `agent_task_failed`) or ended needing attention (`agent_task_attention`). Critical. Stage execution is not affected. | Read the log and the task the message names, and check the SDK and credentials. It resolves at the next pass of the model loop once the task no longer waits on a person: it ended or finished, or it was moved back to `in_progress` and will be run again. It stays open while the task is in `needs_attention`, still `in_progress` after the run that failed, or moved back but never run again (the dispatcher runs a task once per trigger). A retry that runs and needs attention again opens a new alert. Settle a task in `needs_attention` with `POST /wb/tasks/TASK_ID/end` (with a reason) or `POST /wb/tasks/TASK_ID/retry`, which ends it and creates a new task with the same question that the loop runs; either way the alert closes at the next pass. A retry that needs attention again raises its own alert, keyed by the new task's id. |

**Latched watchdog alerts.** `pump_unreadable` and `pump_watchdog` are stored again every 5 minutes for as long as their cause is there. A read mark is kept, but an alert closed by hand (resolved in the database) while the cause is still there comes back within 5 minutes as a new alert, with a new notification. Fix the cause instead; the alert then resolves by itself. See [Control and safety model](Control-and-Safety-Model.md).

If the workbench cannot be reached at all, the [architecture document](../../diagri-agent-architecture.zh-CN.md) (section 10) gives the last resort: stop the daemon, then use the AC5 panel or cut the power.

## See also

- [Manual takeover, irrigation and handback](Manual-Takeover-and-Irrigation.md)
- [Denial codes and stage events](Denial-Codes-and-Events.md)
- [Control and safety model](Control-and-Safety-Model.md)
- [Workflow and state machines](Workflow-and-State-Machines.md)
- [Notifications, daily reports and backup](Notifications-Reports-and-Backup.md)
