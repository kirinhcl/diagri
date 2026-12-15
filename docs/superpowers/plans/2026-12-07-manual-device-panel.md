# Manual Device Panel Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The lock holder sets light, exhaust and fan with sliders, runs the pump for a few seconds and switches the exhaust's and fan's power outlets from the workbench Greenhouses page, every write an action record with read-back.

**Architecture:** A new `RightKind.HAND` and an optional `outlet` field on action requests/records carry outlet switches through `ControlService` (`DeviceIO.write_outlet`). A new `workflow/hand_control.py` (`HandControl`) owns hand sessions on an idle greenhouse (holds idle care back), resolves whether a write goes under its session's right or a stage takeover's manual right, and makes every refusal. Routes in a new `workbench/devices.py`; a section `pages/greenhouse-devices.js` on the Greenhouses page.

**Tech Stack:** Python 3.12 (CI also 3.11), FastAPI, SQLite (`archive.db.Database`), pytest + pytest-asyncio, vanilla ES modules with `node --test`.

**Spec:** `docs/superpowers/specs/2026-12-07-manual-device-panel-design.md`

## Global Constraints

- Exists only when `settings.auto_research and settings.multi_user` (assembled in `runtime_access.build_access`); otherwise nothing new is built.
- Outlets O1–O5 (`OUTLET_COUNT = 5`). Roles: `switch`, `with_light`, `pump`, `none`. Only `switch` outlets are written.
- An outlet switch: `ActionRequest.outlet = n`, `channel` = the channel it powers, `level` 1 on / 0 off; only rights `MANUAL` and `HAND`.
- Levels: light 0–100, exhaust 0–100, fan 0–10 (`LEVEL_RANGES`); pump only via `irrigate` (seconds ≤ `max_pump_seconds`, cooldown `pump_cooldown_seconds`) or a level-0 write.
- New refusal reasons: `devices_not_local`, `devices_stage_running` (`greenhouse_id`, `stage_id`), `devices_not_idle`, `hand_not_taken`, `hand_taken`, `devices_protected` (`greenhouse_id`, `channel`), `hand_open` (`greenhouse_id`): coarse `state`, params `greenhouse_id` unless listed; `outlet_not_switchable` (coarse `param`, `outlet`, `role`).
- Session end reasons: `hand_back`, `release`, `right_lost`. Lock-log actions `hand`, `hand_back` (note = end reason).
- Triggers: `hand:<session_id>` or `hand:<session_id>: <note>`; under a takeover `manual` or `manual: <note>`.
- Routes: `GET /wb/greenhouses/{id}/devices` (operator), `POST …/hand` (fresh), `POST …/hand/back`, `POST …/devices/level/{channel}`, `POST …/devices/outlet/{number}`, `POST …/devices/pump/off` (operator), `POST …/devices/pump` (on-site).
- Files at the line limit: `workbench/api.py` (792), `control/service.py` (791), `runtime.py` (800, do not touch), `workflow/service.py` (888, at most 3 lines). Functions ≤ 30 lines, nesting ≤ 3. New files ≤ 400 lines.
- Panel texts in new `i18n/devices.en.js` / `devices.zh.js` (spread into `en.js`/`zh.js`); refusal texts in `denials.en.js`/`denials.zh.js`.
- Run from the worktree root: `PYTHONPATH=$PWD/src ../../../.venv/bin/python -m pytest …` (the shared venv's editable install points at the main checkout). Lint: `../../../.venv/bin/ruff check --no-cache src tests scripts && ../../../.venv/bin/ruff format --check --no-cache src tests scripts`. After a new denial code: `PYTHONPATH=src ../../../.venv/bin/python scripts/export_message_codes.py`.
- Commit after each task; never push.

## Review Focus

1. A slider dragged again while its write is in flight: only the latest value is sent after the first settles, never two writes racing (Task 8 `queues only the latest value while one is in flight`).
2. A page left open after a hand back (another tab, a release): its next write is refused `hand_not_taken`, and the page closes its controls (Task 7 `test_write_after_hand_back_is_refused`, Task 8 `closed reason replaces the controls`).
3. A restart during a hand session: the session ends `right_lost` and idle care runs again (Task 6 `test_restart_ends_the_session_and_idle_care_resumes`).
4. Switching an exhaust/fan outlet off asks to confirm and says protection rules cannot run that fan while it is off (Task 8 `switching an outlet off asks first`).
5. The browser goes away during a pump run: the run still ends with its pump-off (Task 7 `test_pump_run_survives_a_client_disconnect`).

---

### Task 1: Outlet roles, the `hand` right and the `outlet` field

**Files:**
- Create: `src/growbridge/control/outlet_roles.py`
- Modify: `src/growbridge/archive/models.py` (`RightKind`, `ActionRecord`), `src/growbridge/ports.py` (`ActionRequest`, `DeviceState`), `src/growbridge/control/rights.py`, `src/growbridge/denial_codes.py`
- Test: `tests/control/test_outlet_roles.py`

**Interfaces:**
- Produces: `OUTLET_COUNT = 5`; `class OutletRole(NamedTuple): number: int; role: str; channel: Channel | None`; `outlet_roles(capabilities: Capabilities) -> tuple[OutletRole, ...]` (O1..O5 in order); `switchable(capabilities: Capabilities, number: int) -> OutletRole | None`; `RightKind.HAND = "hand"` (in `ORDINARY_KINDS` and `OPERATOR_KINDS`); `OUTLET_KINDS = (RightKind.MANUAL, RightKind.HAND)`; `rights.check_outlet(right: WriteRight, request: ActionRequest, capabilities: Capabilities) -> None`; `ActionRequest.outlet: int | None = None`; `ActionRecord.outlet: int | None = None` (copied by `rights.intent`); `DeviceState.outlets: dict[int, bool] = {}` (Field default_factory).

- [ ] **Step 1: Write the failing tests** in `tests/control/test_outlet_roles.py`:
  - `test_production_tent_roles`: capabilities outlets `{light: 1, exhaust: 2, fan: 3, pump: 4}`, `light_power_outlet=1` → `[(1, "with_light", LIGHT), (2, "switch", EXHAUST), (3, "switch", FAN), (4, "pump", PUMP), (5, "none", None)]`.
  - `test_an_unswitched_light_outlet_is_a_switch`: `light_power_outlet=None` → O1 is `(1, "switch", LIGHT)`; `switchable(caps, 1).channel is LIGHT`; `switchable(caps, 4) is None`.
  - `test_check_outlet_accepts_a_hand_right`: HAND right, request `channel=EXHAUST, level=1, outlet=2` → no raise.
  - `test_check_outlet_refusals` (parametrized): STAGE right → `right_wrong_kind`; outlet 4 → `outlet_not_switchable` params `{"outlet": 4, "role": "pump"}`; outlet 1 with `light_power_outlet=1` → role `with_light`; level 2 → `right_value`; channel FAN with outlet 2 → `right_value`.
  - `test_a_hand_right_needs_an_operator`: `build_right(HAND, scope, None, …)` → `right_needs_operator`.
  - `test_intent_keeps_the_outlet`: `rights.intent(request with outlet=2, …).outlet == 2`.
- [ ] **Step 2: Run** `PYTHONPATH=$PWD/src ../../../.venv/bin/python -m pytest tests/control/test_outlet_roles.py -q` → FAIL (import error).
- [ ] **Step 3: Implement** the Interfaces above; register `outlet_not_switchable` in `denial_codes.py` under `"param"` with `("outlet", "role")`; run `scripts/export_message_codes.py`.
- [ ] **Step 4: Run** the new tests and `tests/control tests/workbench/test_message_codes.py -q` → PASS.
- [ ] **Step 5: Commit** `feat: outlet roles, the hand write right and an outlet field on actions`.

### Task 2: Writing and reading outlets through the control service

**Files:**
- Modify: `src/growbridge/control/device.py`, `src/growbridge/control/service.py` (≤ 6 lines), `src/growbridge/sim/control.py` (`FakeControl`)
- Test: `tests/control/test_control_outlet.py`, `tests/control/test_fake_control_port.py`

**Interfaces:**
- Consumes: Task 1.
- Produces: `DeviceIO.write_outlet(channel: Channel, number: int, on: bool) -> Outcome` (forces the outlet's `modeType` 0 via `bridge.outlet_params`, reads back `outlet_state(data, number) == on`, then the outlet's mode is 0; failures as `write`: `not_sent`, `device_rejected`, `readback_level`, `readback_mode`); `DeviceIO.outlets_from(data) -> dict[int, bool]` (O1..O5 that the status shows); `read_state` fills `DeviceState.outlets`; `ControlService.submit` writes `request.outlet` requests with `write_outlet` after `rights.check_outlet` in `_authorize`; `FakeControl` stores `outlet` on its records and has `outlet_states: dict[int, bool]` returned by `read_state`.

- [ ] **Step 1: Write the failing tests** in `tests/control/test_control_outlet.py` (use the `rig` fixture; a helper `hand_right(rig)` grants `RightKind.HAND` for all four channels to operator `alice`):
  - `test_switching_the_exhaust_outlet_on`: `rig.sim.external_change("outlet", "O2", mOnOff=0)`; submit `rig.request(right, EXHAUST, 1, outlet=2)` → `CONFIRMED`, `outlet == 2`, `confirmed_level == 1`, writes' keyPaths `[["outlet", "O2"]]`, `rig.sim.config["outlet"]["O2"]` has `mOnOff == 1` and `modeType == 0`.
  - `test_switching_an_outlet_off`: then level 0 → `CONFIRMED`, `mOnOff == 0`; the exhaust module block is unchanged.
  - `test_a_rejected_outlet_write_changed_nothing`: `rig.sim.reject_keys = {"O2"}` → `FAILED`, `error_code == "device_rejected"`.
  - `test_an_outlet_switch_under_a_stage_right_is_refused`: `pytest.raises(Denied)` with reason `right_wrong_kind`, no `setConfigField` sent.
  - `test_read_state_reports_the_outlets`: O2 off → `(await rig.service.read_state()).outlets == {1: True, 2: False, 3: True, 4: False, 5: False}` (the simulator's start values: O1–O3 on).
  - in `test_fake_control_port.py`: `test_fake_control_keeps_the_outlet_and_its_states`.
- [ ] **Step 2: Run** them → FAIL.
- [ ] **Step 3: Implement** per Interfaces. In `service.py`: `_authorize` calls `rights.check_outlet` when `request.outlet is not None`; `_send` passes `sent.outlet` to `_write(channel, level, outlet=None)`.
- [ ] **Step 4: Run** `tests/control -q` → PASS; `wc -l src/growbridge/control/service.py` ≤ 800.
- [ ] **Step 5: Commit** `feat: the control service switches a power outlet with read-back`.

### Task 3: Outlet column in the training export

**Files:**
- Modify: `src/growbridge/dataset/rows_records.py`, `src/growbridge/dataset/schema.py`, `tests/dataset/golden/actions.csv`, `tests/dataset/golden/croissant.json`
- Test: `tests/dataset/test_dataset_rows_records.py`

**Interfaces:** Consumes `ActionRecord.outlet`. Produces column `outlet` right after `channel`.

- [ ] **Step 1: Write the failing test** `test_an_outlet_switch_names_its_outlet`: an action with `channel=EXHAUST, planned_level=1, outlet=2` → row `outlet == 2`; a level write → `outlet is None`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement**: row key `"outlet": action.outlet`; schema `_i("outlet", "Power outlet this request switched; planned_level 1 is on, 0 is off. Empty for a level write.")`; `planned_level` text becomes "Level the request asked for (1 on, 0 off for an outlet switch). Empty when not a level."; rewrite both goldens from the built output of `test_golden`'s archive and check `git diff` shows only the new column and texts.
- [ ] **Step 4: Run** `tests/dataset -q` → PASS.
- [ ] **Step 5: Commit** `feat: the training export names the outlet an action switched`.

### Task 4: Hand sessions on an idle greenhouse

**Files:**
- Create: `src/growbridge/workflow/hand_control.py`, `src/growbridge/workflow/hand_denials.py`
- Modify: `src/growbridge/workflow/idle.py`, `src/growbridge/denial_codes.py`
- Test: `tests/workflow/test_hand_control.py` (rig built like `tests/workflow/device_test_support.py`)

**Interfaces:**
- Consumes: Task 1 (`RightKind.HAND`).
- Produces: `IdleCare.hold() -> Awaitable[None]` (hands the idle right back; none granted or used until `unhold()`), `IdleCare.unhold() -> None`; `class HandSession(Model)`: `session_id, greenhouse_id, device_id, operator, right_number: int, started_at: float, ended_at: float | None, end_reason: str | None, ended_by: str | None`; `class HandControl(db, clock, control, locks, access, store, idle)` with attributes `tests: Any = None`, `protected: Callable[[], frozenset[Channel]]`; methods `open_session(device_id) -> HandSession | None`, `async take(greenhouse_id, actor) -> HandSession` (idempotent for the same operator), `async back(greenhouse_id, actor) -> HandSession`, `async end_for_release(device_id, actor_id: str) -> None`, `async resume() -> None`; tables `hand_controls`, `hand_control_actions` (namespace `hand_controls`, like `device_tests`); `hand_denials`: `not_local`, `stage_running`, `not_idle`, `not_taken`, `taken`, `protected`, `hand_open`, each returning a `Denied` with the Global Constraints reason.

- [ ] **Step 1: Write the failing tests**:
  - `test_taking_hand_control_grants_a_hand_right_and_holds_idle_care`: right kind `hand`, operator `alice`, channels all four; idle right handed back; `idle.runtime() is None`; lock log has `hand`.
  - `test_taking_twice_returns_the_open_session`.
  - `test_hand_back_ends_the_session_and_idle_care_returns`: right handed back, `end_reason == "hand_back"`, `idle.restore()` grants again, lock log `hand_back`.
  - `test_take_refusals` (parametrized): not holder → `greenhouse_not_held`; other device → `devices_not_local`; latest stage running → `devices_stage_running` with `stage_id`; round ended unreleased → `devices_not_idle`; device test open → `device_test_unsettled`.
  - `test_a_refused_grant_leaves_idle_care_running`: `control.grant` raises → `idle` not held.
  - `test_release_hands_back`: `end_for_release` → `end_reason == "release"`, `ended_by == "alice"`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** per Interfaces; register the seven reasons in `denial_codes.py` (`state` family, next to the device-test ones); export message codes.
- [ ] **Step 4: Run** `tests/workflow -q` → PASS.
- [ ] **Step 5: Commit** `feat: hand sessions take an idle greenhouse's devices by hand`.

### Task 5: Writes under a hand session or a stage takeover

**Files:**
- Modify: `src/growbridge/workflow/hand_control.py`
- Test: `tests/workflow/test_hand_control_writes.py`

**Interfaces:**
- Consumes: Tasks 1, 2, 4.
- Produces: `class WriteContext(NamedTuple): right: int; trigger: str; stage_id: str | None; experiment_id: str | None; session_id: str | None`; `HandControl.context(greenhouse_id, actor) -> WriteContext` (takeover when the latest started stage is `manual` with `manual_operator == actor.id`, else the caller's open session, else the refusal); `refusal(greenhouse_id, actor) -> Denied | None`; `async set_level(greenhouse_id, channel, level, request_id, note, actor) -> ActionRecord`; `async switch_outlet(greenhouse_id, number, on: bool, request_id, note, actor) -> ActionRecord`; `async run_pump(greenhouse_id, seconds, request_id, note, actor) -> ActionRecord` (`control.irrigate`); `async pump_off(greenhouse_id, request_id, actor) -> ActionRecord` (pump level 0); `recent_actions(session_id, limit=20) -> list[ActionRecord]`. Every write: `devices_protected` when its channel is in `protected()`, then `control.submit`/`irrigate`; a hand-session write's request id goes into `hand_control_actions`.

- [ ] **Step 1: Write the failing tests** (with `FakeControl`):
  - `test_a_level_write_carries_the_session`: trigger `hand:<id>: dim`, `right_number` = session right, operator `alice`, no stage.
  - `test_an_outlet_write_names_the_outlet`: exhaust outlet 2 on → request `outlet=2, channel=EXHAUST, level=1`.
  - `test_unknown_outlet_roles_are_refused`: outlet 4 → `outlet_not_switchable` (role `pump`), outlet 5 → role `none`.
  - `test_a_protected_channel_is_refused`: `protected = lambda: frozenset({Channel.EXHAUST})` → `devices_protected` for exhaust level and outlet 2.
  - `test_without_a_session_writes_are_refused`: `hand_not_taken`.
  - `test_a_takeover_writes_under_the_stage`: stage `manual`, `manual_operator="alice"` → right = `manual_right`, `stage_id`, `experiment_id`, trigger `manual: note`.
  - `test_a_running_stage_refuses_with_its_id`: `devices_stage_running`.
  - `test_pump_run_uses_irrigate_with_the_seconds` and `test_pump_off_writes_level_0`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** per Interfaces.
- [ ] **Step 4: Run** `tests/workflow -q` → PASS.
- [ ] **Step 5: Commit** `feat: hand writes go under the session or the stage takeover`.

### Task 6: Stage start, device tests, release and restart

**Files:**
- Modify: `src/growbridge/workflow/service.py` (`_check_startable`, ≤ 3 lines), `src/growbridge/workflow/device_test.py` (`_check_state`), `src/growbridge/workflow/locks.py` (`release`), `src/growbridge/runtime_access.py`
- Test: `tests/workflow/test_hand_control_interlocks.py`, `tests/test_runtime_size.py` unchanged

**Interfaces:**
- Consumes: Task 4.
- Produces: `WorkflowService.hand_control: Any = None`; `GreenhouseLocks.hand: Any = None`; `AccessParts.hand: HandControl`; `device_test_step` also awaits `parts.hand.resume()`; `wire_device_tests` sets `parts.hand.protected`; `workbench_access` adds `"hand"`.

- [ ] **Step 1: Write the failing tests**: `test_a_stage_start_is_refused_while_hand_control_is_open` (`hand_open`); `test_a_device_test_is_refused_while_hand_control_is_open`; `test_release_ends_hand_control` (lock released, session `release`, HAND right handed back); `test_restart_ends_the_session_and_idle_care_resumes` (revoke the right as a restart does, `resume()` → `right_lost`, idle held no longer); `test_build_access_wires_hand_control`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement**; `wc -l src/growbridge/workflow/service.py` grows by ≤ 3.
- [ ] **Step 4: Run** `tests/workflow tests/test_runtime_size.py -q` → PASS.
- [ ] **Step 5: Commit** `feat: hand control blocks stage starts and device tests and ends with a release or a restart`.

### Task 7: Workbench routes

**Files:**
- Create: `src/growbridge/workbench/devices.py`
- Modify: `src/growbridge/workbench/greenhouses.py`, `src/growbridge/workbench/api.py` (pass `hand` and `self.on_site`; `create_workbench(..., hand=None)`), `src/growbridge/workbench/visibility.py` if it lists routes
- Test: `tests/workbench/test_workbench_devices.py` (fixtures as in `tests/workbench/test_workbench_device_tests.py`)

**Interfaces:**
- Consumes: Tasks 4–6.
- Produces: `add_device_routes(router, operator, fresh, on_site, locks, access, hand, control, settings) -> None`; `devices_view(...) -> dict` with keys `greenhouse_id, mode, refusal, session, stage_id, state, state_error, outlets, ranges, max_pump_seconds, pump_cooldown_seconds, protected, actions`. Bodies: `LevelIn(level: int, request_id: str, note: str = "")`, `OutletIn(on: bool, request_id: str, note: str = "")`, `PumpIn(seconds: float, request_id: str, note: str = "")`, `PumpOffIn(request_id: str)`. A level outside its range → `level_out_of_range` (as `/manual/{channel}`); `channel` `pump` on the level route → 422.

- [ ] **Step 1: Write the failing tests**: `test_devices_view_closed_until_taken` (`mode == "closed"`, `refusal.reason == "hand_not_taken"`, outlet roles); `test_take_needs_a_fresh_sign_in` (`reauth_required`); `test_level_outlet_and_pump_off_round_trip` (`mode == "hand"`, actions listed); `test_pump_needs_the_on_site_entry` (`onsite_only`); `test_a_model_token_is_refused_everywhere` (every route); `test_write_after_hand_back_is_refused` (`hand_not_taken`); `test_pump_run_survives_a_client_disconnect`; `test_routes_absent_without_multi_user`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement**; `wc -l src/growbridge/workbench/api.py` ≤ 800.
- [ ] **Step 4: Run** `tests/workbench -q` → PASS.
- [ ] **Step 5: Commit** `feat: workbench routes for the manual device panel`.

### Task 8: The panel on the Greenhouses page

**Files:**
- Create: `src/growbridge/web/workbench/pages/greenhouse-devices.js`, `src/growbridge/web/workbench/i18n/devices.en.js`, `devices.zh.js`
- Modify: `pages/greenhouses.js` (render the section for held, controlled greenhouses), `i18n/en.js`, `i18n/zh.js` (spread), `i18n/denials.en.js`, `denials.zh.js` (the eight reasons, each with `.action`), `pages.css` (`.device-panel`)
- Test: `tests/web/greenhouse-devices.test.mjs`

**Interfaces:**
- Consumes: Task 7's answer.
- Produces: `devicesSection(ctx, row, view) -> Element`, `hasDevices(row) -> boolean` (`state == "mine" && controlled`).

- [ ] **Step 1: Write the failing tests** (`node --test`): `closed reason replaces the controls` (hand_not_taken → take button, no sliders; devices_stage_running → link to the stage); `renders three sliders with their ranges and read-back`; `power outlet is off under exhaust and fan`; `only switch outlets get a switch` (O1 with_light, O4 pump, O5 none shown as text); `switching an outlet off asks first`; `queues only the latest value while one is in flight`; `every devices.* key exists in both catalogs`.
- [ ] **Step 2: Run** `node --test tests/web/greenhouse-devices.test.mjs` → FAIL.
- [ ] **Step 3: Implement**: sliders send on `change` with a fresh `request_id` (`newRequestId` as stage writes use); one write per channel in flight, the latest pending value sent after it; pump seconds input `max = max_pump_seconds`; after each write and on "Refresh" re-read `GET …/devices`.
- [ ] **Step 4: Run** `node --test tests/web` → PASS; open the dev workbench (`scripts/dev_workbench.py`) and drive the panel in the browser pane once, en and zh.
- [ ] **Step 5: Commit** `feat: manual device panel on the greenhouses page`.

### Task 9: Docs and full verification

**Files:**
- Modify: `docs/wiki/en/API-Reference.md`, `docs/wiki/zh-CN/API-Reference.md` (the eight routes, next to the device-test rows), the en/zh wiki page that describes device tests (find with `grep -rl "device test\|设备测试" docs/wiki`), `docs/wiki/*/Data-*` page listing `actions.csv` columns if any

- [ ] **Step 1:** Write the doc rows and a "Devices by hand" section (en + zh), same facts in both.
- [ ] **Step 2:** Full suite 3.14: `PYTHONPATH=$PWD/src ../../../.venv/bin/python -m pytest -q -p no:cacheprovider` → all pass (baseline 5000 passed, 1 skipped).
- [ ] **Step 3:** Full suite 3.11 in a uv env built in the worktree (`uv venv -p 3.11 .venv311 && uv pip install -p .venv311 -c constraints-tested.txt -e '.[dev]'`) → all pass.
- [ ] **Step 4:** `ruff check --no-cache` and `ruff format --check --no-cache` clean; `node --test tests/web` passes.
- [ ] **Step 5: Commit** `docs: manual device panel in the wiki`.
