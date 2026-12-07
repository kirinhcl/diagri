# Manual device panel: design

Approved by the user on 2026-12-07 (design note in the side-session notes, "Approve"). Marks:
**[user]** decided by the user, **[design]** my call while writing this up.

## 1. Intent

During the 2026-12-07 demo rehearsal the exhaust and fan device tests got no response: their mains
outlets O2/O3 had been off since the 23 November move, and nothing in the workbench could switch
them. The old local dashboard had sliders and outlet switches, but its device routes are closed
while `auto_research` is on (`api.py` `writes_closed` → `use_workbench`). The user asked to put
the manual panel back **[user]**, in the workbench and through its own control path, not by
reopening the old routes.

## 2. Goals, non-goals, anti-goals

Goals
- G1 The lock holder of the greenhouse this server drives can, from the browser, set light 0–100,
  exhaust 0–100 and fan 0–10 with sliders, run the pump for a few seconds and switch it off, and
  switch the AC5 power outlets that belong to the exhaust and the fan (and the light's, when the
  light does not switch it) **[user]**.
- G2 Next to each control the controller's read-back; "power outlet is off" under a fan whose
  outlet is off **[user]**.
- G3 Every write is an action record with read-back, like device tests **[user]**.
- G4 English and Chinese **[user]**.

Non-goals
- Unassigned outlets (O5 on the production tent): shown, not switched **[user: approved with O5
  read-only]**.
- Switching the fans' outlets automatically with their level: a separate proposal (§7).
- The single-user workbench (`multi_user = false`): no locks there, like device tests **[design]**.
- Changing the stage page's existing manual form and irrigation form.

Anti-goals
- A model can write through it. Models never get this control **[user]**.
- A write that bypasses the control service (rights, priority gate, interlock, stored intent).
- Idle levels silently undoing what the operator set.
- A pump run beyond `max_pump_seconds` or inside `pump_cooldown_seconds`.
- An outlet switch read anywhere (training export, logs) as a level of 0 or 1.

## 3. Constraints (from the code, main 7d78a4e)

- `ControlService` is the only checkpoint for BLE writes. `DeviceIO.write(channel, level)` writes
  the light/blower/fan modules and the pump outlet; nothing writes another outlet today.
- Write rights: `STAGE`, `MANUAL` (stage takeover), `CARE`, `TEST` (device tests), `PROTECTION`.
  An ordinary right is refused while a stage right is active (`right_held`).
- Idle care (`workflow/idle.py`) holds a CARE right on an idle device and the executor aligns the
  idle levels with it; device tests pause it.
- Idle = the device's latest started stage is none, or its care was released (device tests' rule).
- Action records are JSON in `control_actions`; an added optional field reads old rows fine.
  The training export (`dataset/rows_records.py`) writes channel + planned level per action.
- `workbench/api.py` (792 lines), `control/service.py` (791), `runtime.py` (800) and
  `workflow/service.py` (888) are at or over the 800-line limit: add only a few lines there.
- `en.js`/`zh.js` are over 800 lines: the panel's texts go in `devices.en.js`/`devices.zh.js`.

## 4. Approaches

| Approach | What it does | Trade-off |
|---|---|---|
| A Reopen `/control`, `/outlet`, `/pump` for the lock holder | Old routes, no workbench path | No rights, no records, bypasses the lock; rejected |
| B One-shot writes on an idle greenhouse | A short right per write | Idle care puts its idle levels back unannounced; rejected |
| **C Hand control (chosen)** | "Take the devices by hand" grants a `hand` right and pauses idle care until "Hand back"; during a stage takeover the panel uses the stage's manual right | Mirrors the stage takeover people know; one more right kind and a session table |

## 5. Design

### 5.1 Two ways a write is allowed (decided by the server)

1. **Idle greenhouse, hand control.** `POST /wb/greenhouses/{id}/hand` (asks for the password
   again, like the stage takeover) grants a new right kind `RightKind.HAND` bound to the operator,
   channels light, exhaust, fan, pump, and holds idle care back (its right handed back, none
   granted) until the session ends. A session ends by "Hand back", by the greenhouse's release
   (hands back on its own), or when its right is no longer valid (a restart revokes every right; the
   runtime tick closes the session, reason `right_lost`). The device stays as the operator set it
   **[design]**.
2. **Stage taken over by this operator.** When the device's latest started stage is `manual` and
   its `manual_operator` is the caller, the panel writes under that stage's manual right, with
   `stage_id`, `experiment_id` and trigger `manual` / `manual: <note>` exactly as the stage page's
   manual form does; it is an intervention of that stage.

### 5.2 Refusals (checked in this order, nothing written or stored before)

| Reason (coarse code) | When |
|---|---|
| `greenhouse_not_held` (`not_lock_holder`) | caller does not hold the greenhouse |
| `devices_not_local` (`state`) | the greenhouse's device is not this server's |
| `devices_stage_running` (`state`), params `stage_id` | latest stage is live and not taken over by the caller → "Take over by hand" on the stage page |
| `devices_not_idle` (`state`) | a round ended but the greenhouse is not released |
| `device_test_running` / `device_test_unsettled` (existing) | a device test is running or unsettled |
| `hand_not_taken` (`state`) | idle, but the caller has no open hand session |
| `hand_taken` (`state`) | taking hand control while a session is open |
| `devices_protected` (`state`), params `channel` | a protection rule holds the channel now |
| `outlet_not_switchable` (`param`), params `outlet`, `role` | pump outlet, outlet switched with the light, unassigned outlet |
| `level_out_of_range` (existing) | level outside the channel's range |
| control's own refusals (existing) | `controls_disabled`, interlock, no/stale link, unknown results, pump seconds, cooldown, `pump_on_forbidden` |

A stage start is refused while a hand session is open (`hand_open`, params `greenhouse_id`), and a
device test is refused while one is open (same reason). Model sessions are refused by the
operator dependency on every route; no model tool is added.

### 5.3 Outlets **[design]**

One function gives each outlet O1–O5 a role from the device capabilities:
`switch` (with the channel it powers), `with_light` (the light's outlet while
`switch_light_outlet` is on), `pump` (only `irrigate` runs it), `none` (assigned to nothing).
Switchable: the exhaust's and fan's outlets, and the light's when the light does not switch it.
The proposal to switch the fans' outlets with their level only adds roles `with_exhaust` /
`with_fan` to this one function; the panel then shows those outlets without a switch.

An outlet switch is an `ActionRequest`/`ActionRecord` with the new optional field `outlet`
(number), `channel` = the channel it powers and `level` 1 (on) / 0 (off). The control service
checks it in `_authorize` (operator right MANUAL or HAND, level 0/1, outlet switchable for that
channel) and writes it with `DeviceIO.write_outlet` (forces the outlet's `modeType` 0, reads back
its on/off and its mode). A protection write voids queued outlet writes of its channel like any
queued ordinary write.

### 5.4 Read-back **[design]**

`DeviceState` gains `outlets: dict[int, bool]` (from the same `getDevSta`); `read_state` fills
it. `GET /wb/greenhouses/{id}/devices` reads the device once (two BLE requests) when the panel
opens, after each write, and on "Refresh"; no polling. When the device cannot be read the panel
says so and keeps its controls closed.

### 5.5 Routes (under `/wb`, built with `auto_research` and `multi_user`)

| Route | Dependency | Body |
|---|---|---|
| `GET /greenhouses/{id}/devices` | operator (holder or admin) | — |
| `POST /greenhouses/{id}/hand` | fresh (password again) | — |
| `POST /greenhouses/{id}/hand/back` | operator | — |
| `POST /greenhouses/{id}/devices/level/{channel}` | operator | `level`, `request_id`, `note` |
| `POST /greenhouses/{id}/devices/outlet/{number}` | operator | `on`, `request_id`, `note` |
| `POST /greenhouses/{id}/devices/pump` | on-site entry | `seconds`, `request_id`, `note` |
| `POST /greenhouses/{id}/devices/pump/off` | operator | `request_id` |

`channel` is light, exhaust or fan (the pump only through the pump routes). The pump route is
shielded like device tests, so a closed page does not cut the run short of its pump-off.

`GET …/devices` answers: `mode` (`hand`, `takeover` or `closed`), `refusal` (the code and params
a write would get now, or null), `session` (id, operator, started), `stage_id` (takeover),
`state` (levels, modes, outlets, read time) or `state_error`, `outlets` (number, role, channel),
`ranges`, `max_pump_seconds`, `pump_cooldown_seconds`, `protected` channels, and the session's
latest actions.

### 5.6 Records

- Every write goes through `ControlService` (`submit`, `irrigate`) as an `ActionRecord`: operator,
  right kind `hand` or `manual`, trigger `hand:<session_id>` (plus `: <note>`) or the stage's
  `manual` trigger, read-back confirmed level.
- Table `hand_controls(session_id, greenhouse_id, device_id, operator, right_number, started_at,
  ended_at, end_reason, ended_by)` and `hand_control_actions(session_id, request_id, at)`.
- Lock log events `hand` and `hand_back` (note: the end reason).
- Training export: `actions.csv` gains column `outlet` (empty for a level write); its
  `planned_level`/`confirmed_level` descriptions say 1 = on, 0 = off for an outlet switch.

### 5.7 Page

A "Devices by hand" section on the Greenhouses page for each greenhouse the caller holds and this
server drives. Closed: the reason and, when it is `hand_not_taken`, the "Take the devices by
hand" button; `devices_stage_running` links to the stage. Open: three sliders (sent on release,
each with its read-back and the outcome of its last write), "Run pump for N s" (N at most
`max_pump_seconds`, on-site entry only) and "Pump off", one switch per switchable outlet, the
other outlets shown with their role, "power outlet is off" under exhaust or fan, "Refresh", "Hand
back", and the session's writes. Each write asks to confirm only for the pump and for switching an
outlet off **[design]**.

## 6. Tests

Control: outlet roles; outlet write and read-back; outlet request checks (right kind, level,
role); `outlet` stored and exported; `DeviceState.outlets`. Workflow: take/hand back; idle care
held and restored; every refusal in §5.2; release hands back; restart closes; stage start and
device test refused while open; takeover writes carry the stage. Routes: dependencies (fresh,
on-site, model refused), answers. Web: node tests for the panel's rendering, closed reasons and
outlet roles, en/zh keys present in both catalogs.

## 7. Coordination

The fans'-outlet proposal (switch O2/O3 with the exhaust and fan level, like
`switch_light_outlet`) needs only new roles in the outlet-role function and the
`DeviceIO.write` power step; the panel and the records stay as they are.

## 8. Left to the builder

Wiring places (`runtime_access.py`, `workbench/greenhouses.py`), exact message texts, CSS.
