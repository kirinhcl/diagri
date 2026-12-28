# Manual takeover, irrigation and handback

[简体中文](../zh-CN/Manual-Takeover-and-Irrigation.md)

This page is for an operator who needs to take over a live stage, write to the device by hand, irrigate, and hand control back. It gives the request for each step, what comes back, and what to do when a request is refused.

> Tested on the simulated AC5 only. Nothing here has been run against a real pump or a real device. See [Status and known limitations](Status-and-Known-Limitations.md).

## Before you start

- You are logged in to the workbench and know how to send requests to it: see "What the workbench is" in [Run a research round](Run-a-Research-Round.md). The console at `/workbench` does the same steps with buttons.
- The stage is `running` or `paused`. Check with `GET /wb/stages/STAGE_ID`.
- For irrigation you are on site and logged in on the LAN entry (`http://YOUR_LAN_HOST:LAN_PORT`). A session from the overlay entry cannot irrigate.
- A manual write can reach only the channels the run sheet marks as host-controlled. To irrigate, `pump` must be one of them.

The reasons behind these rules are on [Control and safety model](Control-and-Safety-Model.md).

## 1. Re-authenticate

Takeover needs a re-authentication within the last 8 hours (`REAUTH_SECONDS` in [`workflow/permissions.py`](../../../src/growbridge/workflow/permissions.py)). Logging in counts, and a login lasts 8 hours as well, so nothing asks for your password again while you are logged in; once the session ends, log in again. A model role is refused takeover whatever it sends (`model_role`), and pump-off and a handback that renews no approval never wait for a re-authentication. Only when a request is refused with `reauth_required` does the console ask for your password, and it then sends:

```http
POST /wb/reauth

{"secret": "YOUR_OPERATOR_SECRET"}
```

You should get `{"reauth_seconds": 28800}`.

## 2. Take over

```http
POST /wb/stages/STAGE_ID/takeover
```

You should get `"state": "manual"`, a `manual_right` number, and `right_number` and `care_right` set to `null`.

What the system has done by then ([`workflow/service.py`](../../../src/growbridge/workflow/service.py), `takeover`):

- It read the device back to settle earlier writes with an unknown result, where that was possible.
- It revoked the stage write right and the care write right. Timed actions, feedback rules and care rules stop. Queued writes under those rights are voided.
- It granted a manual write right bound to your operator name. Another operator's manual writes are refused with `scope`.
- It recorded a `takeover` intervention for the experiment.

Protection rules keep running during a takeover, and sampling continues.

## 3. Write by hand

```http
POST /wb/manual/light

{"stage_id": "STAGE_ID", "request_id": "manual-0001", "level": 40, "note": "dim the lamp"}
```

| Field | Rule |
| --- | --- |
| channel (in the path) | `light`, `exhaust`, `fan` or `pump` |
| `level` | `light` and `exhaust` 0 to 100, `fan` 0 to 10, `pump` 0 only. With `exhaust_min_level` set, the exhaust is 0 (off) or that minimum and more; 1 up to below it is refused (`level_below_minimum`) and nothing is sent. |
| `request_id` | 8 to 100 characters: letters, digits, `_` and `-`. Use a new one for every write. |
| `note` | Optional, up to 200 characters. It is stored as the trigger of the action. |

You should get the action record. Look at `state`:

| `state` | Meaning |
| --- | --- |
| `confirmed` | The device was read back and shows the level. |
| `failed` | The write was not sent, was rejected, or the read-back shows another level. Nothing is pending. You may write again with a new `request_id`. |
| `unknown` | The write may or may not have taken effect. Further manual writes are refused with `unsettled`, except pump-off. See "A write with result unknown" in the [Troubleshooting runbook](Troubleshooting-Runbook.md). |

Sending the same `request_id` with the same body again returns the first record and writes nothing. `GET /wb/receipts/REQUEST_ID` returns the record at any time. Manual writes work on both entries.

When the server stops while a write is on its way, the stop waits for the write and its read-back, for 12 seconds at most and after any pump-off. A write still without an answer then is recorded as `unknown`, at the latest when the server starts again, and is never sent a second time.

Switching the pump off needs no takeover. The stage page has the button "Switch the pump off" in every state of the stage, also in `recovery_check` and once the stage has ended or was stopped. It asks you to confirm, changes nothing about the stage, and writes what came of it under "Results of your actions". Every press is a new `POST /wb/pump/off`, also after no answer came. While no answer has come the entry says that the pump-off is being sent, and after three seconds you can press again. An automatic irrigation that is due when you press and has not started its pump is not started any more; one due later still runs.

## 4. Irrigate

Irrigation is for operators only and is offered on the LAN entry only. It is the only path that switches the pump on: the executor never does, and `POST /wb/manual/pump` accepts level 0 only. The system also uses it for a planned irrigation marked `automatic` (see below).

> **Watering the run sheet plans needs no takeover.** When the run sheet has an irrigation task with `seconds`, start it from the stage page's **Manual tasks** (`POST /wb/stages/STAGE_ID/manual-tasks/irrigate`, also LAN only) while the stage keeps running. A takeover is recorded as an intervention and counts as a protocol deviation in the report; the planned run is recorded as the task done (partial when it was cut short or not confirmed). See [Run a research round](Run-a-Research-Round.md#manual-tasks).

> **Automatic irrigation.** A planned irrigation marked `automatic` is started by the system at its time, with the operator `system:auto-irrigation`, when both switches are on: `auto_irrigation = true` in the configuration file and the task's mark. The window is the due time to two hours after. The checks are the same as for your start: stage `running`, the time limit, the cooldown, the interlock. While `auto_irrigation` is off, a run sheet with an automatic task is refused at start, resume and handback (`auto_irrigation_disabled`). If the window ends with no run, the task has a `not_run` record with the reason, and a critical alert `auto_irrigation_missed` is raised unless an operator had paused or taken over the stage or the switch was off. A pause the system made (an outage, stale readings, a panel change, a restart's recovery check) raises it. You can still make it up from the stage page when the task allows (`make_up_allowed`); your record replaces the `not_run` one. A takeover while an automatic run waits is a deliberate state: it only gets the record. Behind an SSH edge, every pump run, yours or the system's, is stored on the edge as a pump-off before the pump goes on; if the edge cannot take it, the request is refused with `edge_guard`. If the edge then loses the server, it switches the pump off and the run is recorded as partial with `edge_pump_off`. It cannot do so for a Bluetooth drop between the Pi and the AC5, or a Pi crash: go to the pump if the link was lost during a run.

```http
POST /wb/irrigation

{"stage_id": "STAGE_ID", "request_id": "water-0001", "seconds": 2, "note": "tray 3"}
```

Limits, from [`workbench/api.py`](../../../src/growbridge/workbench/api.py) and [`control/service.py`](../../../src/growbridge/control/service.py):

| Limit | Value | When exceeded |
| --- | --- | --- |
| `seconds` in the request | more than 0, at most 60 | `422` |
| `seconds` against the configuration | at most `max_pump_seconds` (default 5) | `scope` |
| Time since the last irrigation started | at least `pump_cooldown_seconds` (default 60) | `cooldown` |
| Irrigations at the same time | one | `cooldown` |

The control service switches the pump on, waits `seconds`, switches it off and reads the off state back, trying twice. The request answers only after that, so it takes about as long as `seconds`. A handback, a stop or a protection write during the wait ends the wait early and the pump is switched off. The pump run goes on in the control service's own task, so a request that is cancelled (the browser closed, the server stopping) ends the run early with `request_cancelled` but never cuts its pump-off short. When the server stops (SIGTERM, SIGINT, also a forced second signal), the control service ends the run at once with `serve_stopping`, and the shutdown waits for its pump-off before the bridge closes, within the shutdown hook's time (12 s). A run still waiting for the SSH edge to arm its pump-off when the server stops is refused with `serve_stopping` (no intent) once the arm succeeds; a failed arm is refused with `edge_guard_unavailable`, and a cancelled request ends with a cancellation. The shutdown waits, within the same 12 s, until that run's edge guard is ended. If the drop fails, or the request is cancelled while the edge stores or drops the pump-off, the pump-off stays on record and the edge sends it when its session ends (it can only switch the pump off). A pump-off that is not confirmed sets the interlock and leaves the edge's pump-off armed. A forced exit (a second Ctrl-C) still runs the shutdown hook and waits for the pump-off within the same 12 s. Only when those 12 s run out, the shutdown hook fails before the pump-off (an error logged once, with the warning that the pump may still be on), or a third Ctrl-C comes after a forced exit, does the bridge close while the pump-off may still be on its way: the edge's pump-off and the interlock then cover the pump. After any stop, no irrigation starts (refusal `unsettled`, reason `serve_stopping`) until the server has started again. A run ended before its pump-on was written is `void` (receipt code `void_cycle_ended`) and the pump never ran. A pump-off (a pump-off command, the interlock or the watchdog) or a protection write ends every accepted irrigation this way, also one still waiting to start; a pump-off from the interlock or the watchdog does so even when the bridge is disconnected and nothing can be written to the device.

| `state` in the answer | Meaning |
| --- | --- |
| `confirmed` | The pump ran and pump-off was confirmed. |
| `failed` | The start failed: it was not sent, was rejected, or the read-back did not show the pump on. Pump-off was still sent and confirmed. |
| `unknown` | Either the start could not be confirmed, or pump-off could not: then `error` says `pump off unconfirmed; interlock set`. Go to the device and see "Pump-off unconfirmed" in the [Troubleshooting runbook](Troubleshooting-Runbook.md). |

## 5. Hand back

```http
POST /wb/stages/STAGE_ID/handback

{"accept_as_intervention": false}
```

The body is optional; the default is `false`. Handback needs no re-authentication, except to renew the approval (step 1).

You should get `{"stage": {...}, "differences": [...]}` with the stage in `running`. Each difference has `channel`, `field` (`level` or `mode`), `expected` and `actual`: it compares the device now with what the run sheet wants at this moment.

What the system does ([`workflow/service.py`](../../../src/growbridge/workflow/service.py), `handback`):

1. It makes the checks of a resume first: a valid approval, device control on when the run sheet writes, no pump interlock, no unsettled action. A refusal leaves the stage `manual`, where you can still stop it. When only the device capabilities outdated the approval (refusal `approval_invalid` with `capabilities_changed` and `renewable` true), hand back with `"renew_approval": true`, which needs the re-authentication of step 1 (your login covers it, so no password is asked). In the console, the hand-back dialog then names the renewal and asks you to confirm it; confirming hands back with the renewal. The same run sheet then gets a new approval, and the device change is recorded as the intervention `approval_renewed`, both with the handback.
2. It reads the device. If the device cannot be read, the request is refused with `not_connected` and the stage keeps its manual right.
3. It revokes the manual right and grants a new stage write right and care write right.
4. With `accept_as_intervention` set to `true` and at least one difference, it records the differences as an `accepted` intervention. With `false` nothing more is recorded.
5. The stage goes to `running`, also when it was `paused` before the takeover.

In both cases the executor brings every host-controlled channel back to the run sheet's level on its next tick. `accept_as_intervention` decides what is recorded, not what the device does next.

Any operator may hand a stage back, not only the one who took over.

## If the daemon restarts during a takeover

The stage goes to `recovery_check` and the manual right is void. Once the checks pass, the stage returns to `manual` with a new manual right for the same operator. If the device capabilities changed meanwhile, confirm the renewal when you hand back (step 1). See "Process restart" in the [Troubleshooting runbook](Troubleshooting-Runbook.md).

## Refusals and what to do

A refusal has the body `{"detail": {"code": "...", "message": "..."}}`.

| Code | Why | What to do |
| --- | --- | --- |
| `entry` | Irrigation was sent on the overlay entry, the session belongs to the other entry, or the `Origin` or `x-growbridge-ui` header is missing. | Go on site and log in on the LAN address. |
| `reauth_required` | Takeover with no re-authentication in the last 8 hours. | Step 1 (or log in again), then repeat. |
| `state` | The stage is not `running` or `paused` (takeover) or not `manual` (write, irrigation, handback), or it changed while the request ran. | Read the stage, then repeat or take over first. |
| `approval_invalid` | Handback: the stage has no approval that fits. With `capabilities_changed` and `renewable` true, only the device capabilities changed. | Hand back with `"renew_approval": true` (step 1). Without `renewable` the run sheet has blocking findings or no longer matches its approval: stop the stage, then choose how the round goes on. |
| `pump_on_forbidden` | `POST /wb/manual/pump` with a level other than 0. | Use `POST /wb/irrigation`. |
| `cooldown` | The last irrigation started less than `pump_cooldown_seconds` ago, or one is running. | Wait and send it again with a new `request_id`. |
| `scope` | `seconds` is above `max_pump_seconds`, the channel is not host-controlled in the run sheet, or another operator holds the manual right. | Shorten the run, or have the operator who took over send the request. |
| `interlock` | Pump-off is unconfirmed. Ordinary writes are blocked; your pump-off is not. | Check the pump on site. See the runbook. |
| `unsettled` | An earlier write has an unknown result, the old write path is not confirmed stopped, or the control service is still starting. Only the last one holds a pump-off back. | See "A write with result unknown" in the runbook. |
| `stale` | No fresh device telemetry within `stale_seconds` (default 20). A pump-off is not refused for this. | Wait for telemetry. If it does not return, treat it as a BLE outage. |
| `not_connected` | No live BLE connection, or the device state could not be read. | Wait for the reconnect, then repeat. |
| `right_invalid` | The manual right was revoked: the stage left `manual`, or the daemon restarted. | Read the stage. Take over again if it is not `manual`. |
| `right_held` | A stage write right is still active on the device. Takeover revokes the stage's own right first, so this is not expected through the workbench. | Read the stage and repeat once. If it stays, report it. |
| `request_id_reused` | The `request_id` was used before with other arguments. | Use a new `request_id`. |
| `controls_disabled` | `controls_enabled` is `false`. | Set it to `true` and restart `serve`. |
| `host_unregistered` | This machine is not the registered write host. | See [Enable DiAGRI](Enable-DiAGRI.md), step 3. |
| `session` | The session expired or the recovery number changed. | Log in again. |

A `422` means the body is malformed: an unknown channel, a level outside the range, `seconds` outside 0 to 60, or a `request_id` in the wrong form. All codes are listed in [Denial codes and stage events](Denial-Codes-and-Events.md).

## Test the devices before a round

With several users (`multi_user` on), whoever holds a greenhouse can check its devices on site before a round starts: the light, the exhaust, the fan and the pump. Open the Greenhouses page in the console; under the list there is a "Device test" block for each greenhouse you hold that this installation drives.

- Each button runs one device for a short time and then puts its settings back exactly as they were, including a timer or program the controller runs by itself. Light and exhaust go to 100, the fan to 10, for 10 seconds. The pump runs for 3 seconds (less if `max_pump_seconds` is lower), after asking you to confirm.
- The pump test lets water flow even in an empty chamber. Have something to catch it.
- The server keeps time. Closing the page or losing the connection does not stop the device from being put back.
- Tests are possible only before a round starts in that greenhouse. During a round, use the takeover above.
- While you have the devices by hand (next section), tests wait until you hand them back.
- A device a safety rule is controlling cannot be tested. If a safety rule takes over during a test, the device is left to the rule.
- The page lists the last 20 tests with who ran them and what happened.

If a test could not put the settings back, the block says so and the greenhouse is held back: no new test, no stage start, and you cannot release it. Check the device on site, then either press "Retry restore" or write what you did and press "I handled it on site". An administrator's forced release also clears it. If the daemon restarts in the middle of a test, it puts the settings back by itself once the device is reachable.

The routes are listed under "Multi-user routes" in [API reference](API-Reference.md).

## Devices by hand

With several users (`multi_user` on), whoever holds a greenhouse can also set its devices by hand while no round is running there: to prepare the chamber, to check a device for longer than a test, or to water by hand. The "Devices by hand" block sits on the Greenhouses page above "Device test", one for each greenhouse you hold that this installation drives.

1. Press "Take the devices by hand". Your login counts as the re-authentication this needs (see [step 1](#1-re-authenticate)), so no password is asked while you are logged in. This works only on an idle greenhouse: no stage started since its last release, and no device test running or waiting to be settled. While a stage runs, the block links to the stage page instead; press "Take over by hand" there (see [Take over](#2-take-over)) and the block then writes under that takeover.
2. While you have the devices by hand, the idle settings leave them alone, and no stage and no device test starts in this greenhouse.
3. Drag the sliders for the light (0 to 100), the exhaust (0 to 100) and the fan (0 to 10). Letting go of a slider sends one write; while a write is on its way, only the latest value waits behind it. Next to each slider is what the controller read back. When `exhaust_min_level` is set, an exhaust level from 1 up to below it is not sent: the panel says the controller runs the exhaust only from that level and asks for 0 (off) or that level or more.
4. The exhaust and the fan have their own power outlets, O2 and O3. You can switch these two off and on; switching off asks first and reminds you that safety rules cannot run the device while it is off. When one is off, the block says "Power outlet is off" under its device, whatever its level, and keeps warning about it after you hand back, while the block is closed. The light's outlet (O1) switches with the light, O4 powers the pump and O5 is not used: they have no switch here.
5. "Run the pump" runs it for a few seconds, at most `max_pump_seconds`, after asking you to confirm, and it then rests for `pump_cooldown_seconds`. Running it needs the on-site address. "Pump off" works from anywhere, even when the last readings are old or while the pump interlock is set. It then stops the water but does not clear the interlock, also when it is confirmed. You need not have taken the devices by hand: the button is always there, also while a stage runs or waits in `recovery_check`, while a device test is on, and when the panel could not be read. It needs a live connection. The line beside it says whether the read-back showed the pump off, the pump-off was not confirmed, none was sent, or no answer came; until then it says that the pump-off is being sent. Quick presses are joined into one more pump-off, for three seconds at most: a request that gets no answer never holds the next press back for longer. When it was not confirmed, the system keeps repeating the pump-off while the connection works; go and look at the pump all the same. It also ends a run in progress, and that run's record says how long the pump really ran.
6. A channel a safety rule is holding cannot be set. Every write goes through the same checks as any other write against the approved safety configuration.
7. Every change is recorded as an action with the controller's read-back; an outlet switch records the outlet's number. The block lists your latest writes and how each ended.
8. Press "Hand back" when you are done. Nothing is written back: the devices stay as you set them until the idle settings align them again. Releasing the greenhouse also hands them back, and so does a daemon restart.

Models never get this control: only an operator signed in to the console can use it. The routes are listed under "Multi-user routes" in [API reference](API-Reference.md).

## See also

- [Run a research round](Run-a-Research-Round.md)
- [Troubleshooting runbook](Troubleshooting-Runbook.md)
- [Control and safety model](Control-and-Safety-Model.md)
- [Denial codes and stage events](Denial-Codes-and-Events.md)
- [HTTP, workbench and MCP interfaces](API-Reference.md)
