# Light Outlet Power Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** With `switch_light_outlet = true`, a light action also switches the lamp's mains outlet, and every place that says "the light is at L" counts L only while that outlet is on.

**Architecture:** One leaf module (`growbridge/outlets.py`) decides "is the lamp powered" from a raw sample; the control layer (read-back, write, snapshot/restore), the treatment check and the workbench reading all use it. The switch adds `light_power_outlet` to `Capabilities`, and adds it to the capability digest only when on, so unswitched deployments keep their version.

**Tech Stack:** Python 3.11+, Pydantic, pytest (asyncio auto), the simulated AC5 (`growbridge/sim/device.py`), workbench i18n in JS.

**Spec:** `docs/superpowers/specs/2026-12-01-light-outlet-power-design.md`

## Global Constraints

- Setting: `switch_light_outlet: bool = False` in `Settings`; the switched outlet is `light_outlet`.
- `Capabilities.light_power_outlet: int | None = None`; the capability digest gains the key `"light_power"` only when it is not `None`. Default settings must keep version `5bbbde88322624c9`.
- Write order when switched: level > 0 → dimmer, then outlet on; level 0 → outlet off, then dimmer. Each step is read back before the next is sent.
- A second-step failure whose code is in `CODES_THAT_CHANGED_NOTHING` becomes FAILED with the new receipt code `partial_write` (params `("channel",)`); other failures are returned as they are.
- Switch off → writes, read-back, snapshots, digests and readings exactly as today.
- Raw data is never reinterpreted: CSV export, archive snapshot statistics and observer metrics stay unchanged.
- Run Python from the worktree with `PYTHONPATH=src ../../../.venv/bin/python` (the venv's editable install points at the main checkout). Lint: `ruff check` and `ruff format --check` (line length 100).
- Commits are local on `fix/light-outlet`, conventional format, ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Nothing is pushed.

## Review Focus

1. A stage re-asserting light 50 after deploy while O1 is off: the executor's `_verified` must see a difference (light reads 0) so its re-send powers the lamp. Pinned by `test_the_light_reads_back_off_while_its_outlet_is_off` (Task 3).
2. The outlet left in the AC5's own program (CTRL lit, `modeType` ≠ 0): must read as a mode difference, never as manual. Pinned by `test_light_mode_reports_an_outlet_in_its_own_program` (Task 2).
3. A write whose first step gets no answer (restart, BLE drop): it must stop there and later settle by the powered reading. Pinned by `test_an_unanswered_dimmer_write_stops_and_settles_by_the_powered_reading` (Task 3).
4. A device test on a switched light must leave the outlet exactly as found, including an outlet in its own program. Pinned by Task 4's restore tests.
5. Rounds recorded before the switch was turned on are re-read with it (intended by spec 4.5): dimmer 50 with O1 off is "never at 50". Pinned by `test_a_light_without_power_counts_as_off` (Task 5).

---

### Task 0: Baseline

- [ ] **Step 1: Check the worktree's code is the one imported**

Run: `PYTHONPATH=src ../../../.venv/bin/python -c "import growbridge; print(growbridge.__file__)"`
Expected: a path under `.claude/worktrees/light-outlet/src/`.

- [ ] **Step 2: Run the suites once**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest -q -x -p no:cacheprovider` and `node --test tests/web/*.test.mjs`
Expected: all pass (record the counts).

### Task 1: Setting, capability and the powered-light helper

**Files:**
- Create: `src/growbridge/outlets.py`, `tests/test_outlets.py`
- Modify: `src/growbridge/config.py` (`Settings`, next to `fan_outlet`), `src/growbridge/ports.py` (`Capabilities`), `src/growbridge/control/device.py` (`capabilities`, `_outlet_on` moves out), `docs/wiki/en/Configuration-Reference.md`, `docs/wiki/zh-CN/Configuration-Reference.md`
- Test: `tests/test_outlets.py`, `tests/control/test_control_submit.py`

**Interfaces:**
- Produces: `outlet_on(block: object) -> bool | None` (the body of today's `control/device._outlet_on`, moved); `outlet_state(data: Mapping[str, Any], number: int) -> bool | None` (`outlet_on` of `data["outlet"]["O<number>"]`, `None` when any level is missing or not a dict); `light_powered(data: Mapping[str, Any], outlet: int | None) -> bool | None` (`True` when `outlet is None`, else `outlet_state(data, outlet)`); `DeviceIO.light_power_outlet() -> int | None` (`settings.light_outlet` when `settings.switch_light_outlet`, else `None`); `Capabilities.light_power_outlet: int | None = None`.

- [ ] **Step 1: Write the failing tests**

`tests/test_outlets.py`:
- `test_outlet_state_reads_one_outlet`: `outlet_state({"outlet": {"O1": {"on": 1}}}, 1) is True`; `{"on": 0}` → `False`; `{"outlet": {"O1": {"on": "x"}}}`, `{"outlet": None}`, `{}` → `None`.
- `test_an_unswitched_light_is_always_powered`: `light_powered({}, None) is True`.
- `test_a_switched_light_follows_its_outlet`: `light_powered({"outlet": {"O1": {"on": 0}}}, 1) is False`; on 1 → `True`; no outlet block → `None`.

`tests/control/test_control_submit.py`:
- `test_an_unswitched_light_keeps_the_capability_version(rig)`: `caps = rig.service.capabilities()`; `caps.light_power_outlet is None` and `caps.version == "5bbbde88322624c9"`.
- `test_switching_the_light_outlet_changes_the_capability_version(rig, settings)`: set `rig.bridge.settings = settings.model_copy(update={"switch_light_outlet": True})`; `caps.light_power_outlet == 1` and the version differs from `"5bbbde88322624c9"`.

- [ ] **Step 2: Run them to see them fail**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/test_outlets.py tests/control/test_control_submit.py -q`
Expected: FAIL (`ModuleNotFoundError: growbridge.outlets`, unknown field `switch_light_outlet`).

- [ ] **Step 3: Implement**

Add the setting, the `Capabilities` field, `growbridge/outlets.py`, `DeviceIO.light_power_outlet()`. In `DeviceIO.capabilities()` add `"light_power": outlet` to the digested dict only when `light_power_outlet()` is not `None`, and pass `light_power_outlet=` to `Capabilities`. Replace `_outlet_on` uses in `control/device.py` with `outlets.outlet_on`.

Docs: add a `switch_light_outlet` row after `light_outlet` in both pages, and change "There are 33 fields" → 34, "共 33 个字段" → 34. Row text (en): `| switch_light_outlet | boolean | false | true or false | The light's mains plug is in light_outlet, and DiAGRI switches that outlet with the light: on when the light is set above 0, off at 0. Readings count the light as 0 while that outlet is off. Turning it on changes the device capabilities, so a running stage needs approving again. Leave it off unless the light's plug is in that outlet and nothing else is. | no |`. zh: `| switch_light_outlet | 布尔 | false | true 或 false | 灯的市电插头插在 light_outlet 上，DiAGRI 随灯光开关这个插座：灯设到大于 0 时打开，设到 0 时关掉。这个插座关着时，读数把灯算作 0。打开它会改变设备能力，正在运行的 stage 需要重新批准。只有确认灯插在这个插座上、而且这个插座上没有别的东西时才打开。 | 否 |`

- [ ] **Step 4: Run the tests and the docs test**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/test_outlets.py tests/control tests/docs/test_docs_reference.py -q`
Expected: PASS.

- [ ] **Step 5: Commit** — `feat: a switch_light_outlet setting and the powered-light helper`

### Task 2: Read-back counts an unpowered light as 0

**Files:**
- Modify: `src/growbridge/control/device.py` (`levels_from`, `modes_from`)
- Test: create `tests/control/test_control_light_power.py`

**Interfaces:**
- Consumes: `light_powered`, `outlet_state`, `DeviceIO.light_power_outlet()` (Task 1).
- Produces: `levels_from(data)[Channel.LIGHT]` is 0 when the outlet is off, absent when its state cannot be read; `modes_from(config)[Channel.LIGHT]` is the outlet's `modeType` when the dimmer is manual and the outlet is not, absent when the outlet block or its `modeType` is missing.

- [ ] **Step 1: Write the failing tests** (unit tests on `DeviceIO(SimpleNamespace(settings=SimpleNamespace(pump_outlet=4, light_outlet=1, switch_light_outlet=<flag>)))`)

- `test_a_switched_light_reads_0_while_its_outlet_is_off`: data `{"light": {"on": 1, "level": 50}, "outlet": {"O1": {"on": 0}, "O4": {"on": 0}}}` → `levels_from(...)[Channel.LIGHT] == 0`; with `O1` on 1 → `50`.
- `test_a_switched_light_with_an_unreadable_outlet_is_left_out`: `O1` missing, or `{"on": "x"}` → `Channel.LIGHT not in levels_from(...)`.
- `test_an_unswitched_light_ignores_its_outlet`: flag false, `O1` off → `50`.
- `test_light_mode_reports_an_outlet_in_its_own_program`: config `{"device": {"light": {"modeType": 0}}, "outlet": {"O1": {"modeType": 1}, "O4": {"modeType": 0}}}` → `modes_from(...)[Channel.LIGHT] == 1`; both 0 → `0`; `O1` without `modeType` → `Channel.LIGHT not in modes_from(...)`.

- [ ] **Step 2: Run them to see them fail**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/control/test_control_light_power.py -q`
Expected: FAIL (light reads 50, mode 0).

- [ ] **Step 3: Implement** the two rules in `levels_from` and `modes_from`, only when `light_power_outlet()` is not `None`.

- [ ] **Step 4: Run** `tests/control` — Expected: PASS.

- [ ] **Step 5: Commit** — `fix: an unpowered light reads back as off`

### Task 3: A light action switches its outlet

**Files:**
- Modify: `src/growbridge/control/device.py` (`write`), `src/growbridge/sim/device.py` (`SimulatedTransport`), `src/growbridge/codes.py` (receipt `partial_write`), `src/growbridge/web/workbench/i18n/messages.en.js`, `messages.zh.js`, `tests/web/fixtures/message-codes.json` (regenerated)
- Test: `tests/control/test_control_light_power.py`

**Interfaces:**
- Consumes: Task 1 and 2.
- Produces: `SimulatedTransport.reject_keys: set[str]` (a `setConfigField` to a key in it is answered with `code: 500` and changes nothing); receipt code `partial_write` with params `("channel",)`; `DeviceIO.write(Channel.LIGHT, level)` does the ordered two-step write when switched. Each step is read back with up to `READBACK_POLLS` polls of `getDevSta`: the dimmer step until the dimmer block shows `level` (on when `level > 0`), the power step until `outlet_state(data, n) == (level > 0)`. The final result is `confirm(Channel.LIGHT, level)`.

- [ ] **Step 1: Write the failing tests** (rig tests; switch on with `rig.bridge.settings = settings.model_copy(update={"switch_light_outlet": True})`; start dark with `rig.sim.external_change("outlet", "O1", mOnOff=0)`; send through `rig.service.submit(rig.request(rig.stage_right(), Channel.LIGHT, level))`; key paths are `[w["params"]["keyPath"] for w in rig.writes()]`)

- `test_turning_the_light_on_dims_first_then_powers_the_outlet`: level 50 → record CONFIRMED; key paths `[["device", "light"], ["outlet", "O1"]]`; `sim.config["outlet"]["O1"]["mOnOff"] == 1`.
- `test_turning_the_light_off_cuts_power_first`: after the above, level 0 → the new key paths are `[["outlet", "O1"], ["device", "light"]]`; O1 off; CONFIRMED.
- `test_a_refused_outlet_after_the_dimmer_is_a_partial_write`: `rig.sim.reject_keys = {"O1"}`; level 50 → FAILED, `error_code == "partial_write"`, `error_params == {"channel": "light"}`, `changed_nothing(record.state, record.error, record.error_code) is False`.
- `test_a_refused_first_step_changes_nothing_and_skips_the_second`: `reject_keys = {"light"}`, level 50 → FAILED `device_rejected`; one key path only, `["device", "light"]`.
- `test_a_dimmer_that_does_not_take_never_powers_the_lamp`: `rig.sim.ignore_writes = True`, level 50 → FAILED `readback_level`; no `["outlet", "O1"]` key path.
- `test_an_unanswered_dimmer_write_stops_and_settles_by_the_powered_reading`: `rig.sim.lose_replies = True`, level 50 → UNKNOWN, no O1 write; then `lose_replies = False`, `await rig.service.reconcile_unsettled()` settles it with `error_code == "settled_not_applied"` (dimmer 50, O1 off).
- `test_an_unswitched_light_never_touches_its_outlet`: switch off, level 50 → key paths `[["device", "light"]]`.
- `test_the_light_reads_back_off_while_its_outlet_is_off`: switched, dimmer 50 set with `external_change("device", "light", mLevel=50)`, O1 off → `await rig.service.differences({Channel.LIGHT: 50})` has one level difference with `actual == 0`.

- [ ] **Step 2: Run them to see them fail** — `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/control/test_control_light_power.py -q` — Expected: FAIL.

- [ ] **Step 3: Implement**

Build both steps' params from one `configuration()` read before sending anything (so `not_sent` can only happen before the first send). Send with the existing `_send_field`. The `partial_write` rule from Global Constraints applies to the second step only. Add `"partial_write": Code(("channel",))` to the receipt section of `codes.py`; messages: en `"msg.receipt.partial_write": "{channel}: only one part of the command took effect, so the dimmer and its power outlet may not match."`, `".action": "Check the light and its outlet on site."`; zh `"{channel}：命令只执行了一半，调光和电源插座可能不一致。"`, `".action": "到现场核对灯和它的插座。"`. Regenerate the fixture: `PYTHONPATH=src ../../../.venv/bin/python scripts/export_message_codes.py`.

- [ ] **Step 4: Run** `tests/control tests/workbench/test_message_codes.py` and `node --test tests/web/*.test.mjs` — Expected: PASS.

- [ ] **Step 5: Commit** — `fix: a light action switches the light's outlet`

### Task 4: Device tests snapshot and restore the outlet too

**Files:**
- Modify: `src/growbridge/ports.py` (`ChannelSnapshot`), `src/growbridge/control/service.py` (`snapshot`, `restore`, `snapshot_digest`, `_check_snapshot`), `src/growbridge/control/device.py` (`read_power_block`, `write_block`)
- Test: `tests/control/test_control_snapshot.py`

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces: `ChannelSnapshot.power_block: dict[str, Any] | None = None`; `snapshot_digest(channel, block, power_block=None)` (adds `"power_block"` to the digested dict only when not `None`); `DeviceIO.read_power_block() -> dict[str, Any]` (a copy of the light outlet's config block; raises `BridgeError` when absent); `DeviceIO.write_block(channel, block, level, power_block=None) -> Outcome`. With `power_block`, the order is "outlet last when the power block is on, first when it is off", the `partial_write` rule applies to the second write, and confirmation is: dimmer `modeType` equals `block`'s, outlet `modeType` equals `power_block`'s, and, when both are 0, `levels_from` LIGHT equals `level`.

- [ ] **Step 1: Write the failing tests** (switch on as in Task 3; test right from the file's `grant_test`)

- `test_a_switched_light_snapshot_keeps_its_outlet_block`: `snapshot.power_block == rig.sim.config["outlet"]["O1"]`.
- `test_an_unswitched_light_snapshot_has_no_outlet_block`: switch off → `power_block is None` and `snapshot.block_digest == snapshot_digest(Channel.LIGHT, snapshot.block)`.
- `test_restore_turns_the_outlet_back_off_after_a_light_test`: O1 off, snapshot, `submit` LIGHT 100 (O1 now on), restore → CONFIRMED; `sim.config["outlet"]["O1"] == snapshot.power_block`, `sim.config["device"]["light"] == snapshot.block`.
- `test_restore_puts_back_an_outlet_in_its_own_program`: `external_change("outlet", "O1", modeType=1)`, snapshot, test write 100, restore → CONFIRMED and `O1["modeType"] == 1`.
- `test_restore_refuses_a_tampered_outlet_block`: `power_block` changed in a `model_copy` → `Denied` (`restore_invalid`).

- [ ] **Step 2: Run them to see them fail** — `tests/control/test_control_snapshot.py` — Expected: FAIL.

- [ ] **Step 3: Implement** as in Interfaces; `ControlService.snapshot` reads the power block only for `Channel.LIGHT` when `self.device.light_power_outlet()` is not `None`; `restore` passes `snapshot.power_block`.

- [ ] **Step 4: Run** `tests/control tests/workflow` — Expected: PASS.

- [ ] **Step 5: Commit** — `fix: a light device test puts the light's outlet back`

### Task 5: The treatment check counts an unpowered light as off

**Files:**
- Modify: `src/growbridge/planning/treatment.py` (`_recorded`, `delivered`, `unread`), `src/growbridge/agents/handlers_report.py` (`_treatment_check`)
- Test: `tests/test_planning_treatment.py`, create `tests/agents/test_report_light_power.py`

**Interfaces:**
- Consumes: `light_powered` (Task 1), `Capabilities.light_power_outlet`.
- Produces: `delivered(samples, treatment, light_outlet: int | None = None)`, `unread(samples, treatment, light_outlet: int | None = None)`. For LIGHT: `light_powered(row, light_outlet)` False → 0, None → not recorded, True → the level as today.

- [ ] **Step 1: Write the failing tests**

- `test_a_light_without_power_counts_as_off`: rows `{"light": {"level": 70, "on": 1}, "outlet": {"O1": {"on": 0}}}` × 10 → `delivered(rows, HIGH, light_outlet=1) == [{"channel": "light", "kind": "never_at", "level": 70, "recorded": [0], "share": 0.0}]`; `delivered(rows, HIGH) == []`.
- `test_a_light_outlet_that_cannot_be_read_leaves_the_light_unread`: rows without `outlet` → `delivered(rows, HIGH, light_outlet=1) == []` and `unread(rows, HIGH, light_outlet=1) == ["light"]`.
- `tests/agents/test_report_light_power.py::test_the_report_checks_delivery_with_the_light_outlet`: monkeypatch `handlers_report._samples` to return the unpowered rows and `handlers_report.allocated` to return `HIGH` (import it from `tests.test_planning_treatment` or rebuild it the same way); `deps = SimpleNamespace(control=SimpleNamespace(capabilities=lambda: SimpleNamespace(light_power_outlet=1)))`, `frozen = SimpleNamespace(snaps=[SimpleNamespace(experiment_id="e1")], round_of={"e1": 1})` → `check = _treatment_check(deps, None, frozen)`; `check.failed == frozenset({"e1"})` and `check.details[0]["problems"][0]["recorded"] == [0]`.

- [ ] **Step 2: Run them to see them fail** — Expected: FAIL (unexpected keyword `light_outlet`).

- [ ] **Step 3: Implement**; `_treatment_check` reads `deps.control.capabilities().light_power_outlet` once and passes it to both calls.

- [ ] **Step 4: Run** `tests/test_planning_treatment.py tests/agents tests/research` — Expected: PASS.

- [ ] **Step 5: Commit** — `fix: the treatment check counts an unpowered light as off`

### Task 6: The workbench shows the light's effective level

**Files:**
- Modify: `src/growbridge/workbench/environment.py` (`_channels`, `latest_reading`, its caller)
- Test: `tests/workbench/test_workbench_environment.py`

**Interfaces:**
- Consumes: `light_powered`, `Capabilities.light_power_outlet`.
- Produces: `_channels(data, outlets, light_outlet: int | None = None)`, `latest_reading(archive, outlets, now, light_outlet: int | None = None)`; the view passes `caps.light_power_outlet`. LIGHT: powered False → `{"level": 0.0, "on": False}`; None → `{"level": None, "on": None}`; True → as today.

- [ ] **Step 1: Write the failing test** `test_a_switched_light_without_power_reads_off(bench, operator, monkeypatch)`: caps `model_copy(update={"outlets": {Channel.PUMP: 4}, "light_power_outlet": 1})`; `reading(..., light=70, outlet={"O1": {"on": 0}, "O4": {"on": 1}})` → `channels["light"] == {"level": 0.0, "on": False}`; a newer reading with O1 on → `{"level": 70.0, "on": True}`.

- [ ] **Step 2: Run it to see it fail** — Expected: FAIL (`level 70.0`).

- [ ] **Step 3: Implement.**

- [ ] **Step 4: Run** `tests/workbench` — Expected: PASS.

- [ ] **Step 5: Commit** — `fix: the workbench shows an unpowered light as off`

### Task 7: Whole-branch verification

- [ ] **Step 1:** `ruff check src tests scripts` and `ruff format --check src tests scripts` (venv's ruff) — Expected: clean.
- [ ] **Step 2:** `PYTHONPATH=src ../../../.venv/bin/python -m pytest -q -p no:cacheprovider` — Expected: all pass, count = baseline + new tests.
- [ ] **Step 3:** `node --test tests/web/*.test.mjs` and `node --check` over `src/growbridge/web/**/*.js` — Expected: pass.
- [ ] **Step 4:** whole-branch review (`git diff origin/main...HEAD`) by a fresh reviewer; fix CRITICAL/HIGH.

### Task 8: Deploy to the RTX3090 (needs the researcher)

- [ ] **Step 1:** The researcher confirms on site: the lamp's mains plug is in O1 and nothing else is. Without this, stop.
- [ ] **Step 2:** Code-only update as on 2026-11-30: this branch's tree plus the uncommitted split overlay, verify payload against a manifest, back up, swap, restart, roll back on a failed HTTP check or a Traceback; add `switch_light_outlet = true` to `~/.config/diagri-server/config.toml` (backup first); record commit/tree/overlay in `DEPLOYED_FROM.txt`.
- [ ] **Step 3:** Verify: service active, workbench HTTP 200, BLE reconnected, samples advancing, `capabilities().version` ≠ `5bbbde88322624c9`.
- [ ] **Step 4:** (corrected after the final review) A stage approved before the switch cannot be re-approved, resumed or handed back. As the researcher decided before deploying: stop it and start a new stage, or take it over and set light 50 by hand (O1 should switch on). Check in the samples: `light.level == 50`, `outlet.O1.on == 1`, and whether `sensor.ppfd` > 0.
- [ ] **Rollback note:** the old build refuses a `config.toml` that contains `switch_light_outlet` (`extra="forbid"`), so a rollback restores the config backup together with the code.
