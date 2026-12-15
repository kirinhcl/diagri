# Light-Dark Alert Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When the light's effective level is ≥ 10 % and PPFD stays below 5 µmol m⁻² s⁻¹ for 15 minutes, the observer opens one critical `light_dark` alert that only a lit sample closes. The alert informs and never pauses a stage.

**Architecture:** A pure detector (`observer/light_dark.py`) classifies stored samples as unknown, off, dark or lit, and finds the trailing dark run. `LightWatch` (`observer/light_watch.py`) runs next to `FrozenWatch`. Every 5 minutes it reads a new archive query (`Archive.light_points`) and opens, re-raises or resolves the alert. The effective light level comes from a new `outlets.light_level`, which gives the same answer as the control read-back (`DeviceIO.levels_from`).

**Tech Stack:** Python 3.11+, SQLite JSON functions, pytest (asyncio auto), the simulated AC5 (`growbridge/sim/device.py`), workbench i18n in JS (`node --test`).

**Spec:** `docs/superpowers/specs/2026-12-01-light-dark-alert-design.md`

## Global Constraints

- Thresholds are module constants in `growbridge/observer/light_dark.py`. They are not configurable:
  - `MIN_LEVEL = 10`
  - `FLOOR = 5.0`
  - `DURATION_SECONDS = 900.0`
  - `MAX_GAP_SECONDS = 600.0`
  - `WINDOW_SECONDS = 1800.0`
  - `LOOKBACK_SECONDS = 86400.0`
- Inform only. `LightWatch` takes no stage port, reports no `StageEvent` and never writes the device. Raw samples are never changed.
- The effective light level is computed like `DeviceIO.levels_from`:
  - when the light block's `on` is truthy, its `level` (0 if the level is missing); otherwise 0;
  - with a switched outlet: off counts as 0, and unreadable counts as unknown.
- The `light_dark` alert:
  - kind and code `light_dark`, key `light`, severity `critical`, listed in `DEVICE_KINDS`;
  - params are exactly `sensor` (`"ppfd"`), `value` (max PPFD), `level`, `since_at`, `channel` (`"light"`), `outlet` (int or `None`), `min_level` (10), `floor` (5.0) and `duration_seconds` (900.0);
  - `channel` is this plan's addition. Without it, `{level}` renders as a bare number instead of "50 %" (`levelText` needs a channel).
- The failure alert: kind and code `light_watch`, key `check`, severity `critical`, params `{}`, server message `"The light check is failing"`. It resolves only after a completed check, like `frozen_watch`.
- Every `raise_alert` call passes a literal `code="..."`. `tests/workbench/test_message_codes.py` finds codes by scanning the source for literals, so the three `_watch_*` handlers stay separate rather than sharing one helper.
- Workbench copy (spec §5). One deviation: the English text is split into two sentences, so that `{sensor}`, whose label is "Light intensity", starts a sentence.
  - en `msg.alert.light_dark`: `The light is at {level}. {sensor} has read at most {value} since {since_at}.`
  - zh `msg.alert.light_dark`: `灯在{level}，但{sensor}自{since_at}以来最高只有{value}。`
  - `.action`: the spec's advice text, verbatim.
  - `light_watch`: `The light check could not run.` / `光照检查没能运行。`; `.action` same as `frozen_watch` (`Ask an administrator to look at the server log.` / `请管理员查看服务器日志。`).
  - Kind labels: `Light on, no PPFD` / `灯开着但测不到光`; `Light check failure` / `光照检查故障`.
- Run Python from the worktree root:
  - tests: `PYTHONPATH=src ../../../.venv/bin/python -m pytest`
  - lint: `../../../.venv/bin/ruff check src tests` and `../../../.venv/bin/ruff format --check src tests` (line length 100)
  - JS: `node --test tests/web/*.test.mjs`
- Commits stay local on `feat/light-dark-alert`, in conventional format, ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Nothing is pushed or deployed.

## Review Focus

1. **A night between two dark days.** Lamp off for 8 h, then dark again: still one alert (same `event_id`), with `since_at` unchanged. Pinned by `test_a_night_of_off_samples_keeps_the_alert_open_with_its_start` (Task 5).
2. **A restart while the alert is open.** A new `LightWatch` takes `since_at` from the open alert's params, not from its 30-min window. Pinned by `test_a_new_watch_keeps_the_start_of_an_alert_already_open` (Task 5).
3. **The service starting mid-darkness.** The dark run began hours before the first check, so `since_at` must come from the 24 h lookback. Pinned by `test_a_run_older_than_the_window_is_dated_from_the_lookback` (Task 5).
4. **The PPFD probe unplugged.** The field disappears or is not a number while the light is on: the sample is unknown, not dark, and an unknown stretch longer than 10 min breaks a run. Pinned by `test_samples_without_ppfd_are_not_evidence` (Task 5) and `test_unknown_samples_are_skipped_but_a_gap_over_ten_minutes_breaks` (Task 3).
5. **A switched outlet that is off.** With dimmer 50 and O1 off, the light is off, not dark: no alert. An unreadable O1 is unknown. Pinned by `test_a_switched_outlet_that_is_off_is_not_dark` (Task 5).

---

### Task 1: `light_level` — the effective light level of a raw sample

**Files:**
- Modify: `src/growbridge/outlets.py`
- Test: `tests/test_outlets.py`

**Interfaces:**
- Produces: `light_level(data: Mapping[str, Any], outlet: int | None) -> int | None`. It returns `None` when the sample has no `light` dict, when the level is unknown, or when `light_powered(data, outlet)` is `None`.

- [ ] **Step 1: Write the failing tests**

```python
def _device(switched):
    settings = SimpleNamespace(pump_outlet=4, light_outlet=1, switch_light_outlet=switched)
    return DeviceIO(SimpleNamespace(settings=settings))

@pytest.mark.parametrize("switched", [False, True])
@pytest.mark.parametrize("data", [
    {"light": {"on": 1, "level": 50}, "outlet": {"O1": {"on": 1}}},
    {"light": {"on": 1, "level": 50}, "outlet": {"O1": {"on": 0}}},
    {"light": {"on": 1, "level": 50}, "outlet": {}},
    {"light": {"on": 0, "level": 50}, "outlet": {"O1": {"on": 1}}},
    {"light": {"on": 1}, "outlet": {"O1": {"on": 1}}},
    {"outlet": {"O1": {"on": 1}}},
])
def test_light_level_matches_the_control_read_back(data, switched):
    expected = _device(switched).levels_from(data).get(Channel.LIGHT)
    assert light_level(data, 1 if switched else None) == expected

@pytest.mark.parametrize("level", ["x", True, float("nan"), None])
def test_light_level_is_unknown_for_a_level_that_is_not_a_number(level):
    assert light_level({"light": {"on": 1, "level": level}}, None) is None
```

- [ ] **Step 2: Run and see them fail** — `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/test_outlets.py -q`. Expected: ImportError, because `light_level` does not exist yet.

- [ ] **Step 3: Implement `light_level` in `outlets.py`, next to `light_powered`.** A level that is not a finite non-bool number is unknown (`None`), where `_module_level` would raise. `levels_from` is left unchanged, so the control layer is untouched. The parity test pins the two together.

- [ ] **Step 4: Run and see them pass** (same command).

- [ ] **Step 5: Commit** — `feat: one function gives the light level a raw sample shows`.

### Task 2: `Archive.light_points` — the light, outlets and PPFD of stored samples

**Files:**
- Modify: `src/growbridge/archive/store.py` (next to `sensor_points`)
- Test: `tests/archive/test_archive_light_points.py` (new; copy the `sample()` helper and `archive` fixture use from `test_archive_frozen_marks.py`)

**Interfaces:**
- Produces: `Archive.light_points(since: float) -> tuple[tuple[float, dict[str, Any]], ...]`.
  - It covers every sample at or after `since`, across experiments, ordered by `at, id`.
  - Each dict is `{"light": dict | None, "outlet": dict | None, "ppfd": int | float | None}`.
  - `light` and `outlet` are kept only when they are JSON objects. `ppfd` is kept only when its `json_type` is `integer` or `real`, so a JSON `true` never becomes 1.

- [ ] **Step 1: Write the failing tests**
  - `test_light_points_carry_the_light_outlet_and_ppfd_in_time_order`:
    - store samples at 20, 10 and 1 with data `{"light": {"on": 1, "level": 50}, "outlet": {"O1": {"on": 1}}, "sensor": {"ppfd": 0}}`;
    - `light_points(5.0)` gives ats `[10.0, 20.0]`;
    - the first dict is `{"light": {"on": 1, "level": 50}, "outlet": {"O1": {"on": 1}}, "ppfd": 0}`.
  - `test_light_points_leave_out_values_of_the_wrong_shape`:
    - data `{}` gives `{"light": None, "outlet": None, "ppfd": None}`;
    - `{"light": "x", "outlet": [1], "sensor": {"ppfd": "0"}}` gives all `None`;
    - `{"sensor": {"ppfd": True}}` gives `ppfd` `None`;
    - `{"sensor": "x"}` gives `ppfd` `None`.
- [ ] **Step 2: Run and see them fail** — `... -m pytest tests/archive/test_archive_light_points.py -q`.
- [ ] **Step 3: Implement it with one SELECT**, using the `CASE WHEN json_type(...)` form of `sensor_points`.
- [ ] **Step 4: Run and see them pass.**
- [ ] **Step 5: Commit** — `feat: the archive reads the light, outlets and PPFD of stored samples`.

### Task 3: The dark-run detector (pure)

**Files:**
- Create: `src/growbridge/observer/light_dark.py`
- Test: `tests/observer/test_light_dark.py`

**Interfaces:**
- Consumes: `light_level` (Task 1). The rows come from `Archive.light_points` (Task 2).
- Produces:
  - the constants listed in Global Constraints;
  - `Kind = Literal["unknown", "off", "dark", "lit"]`;
  - `@dataclass(frozen=True) class LightPoint: at: float; kind: Kind; level: int | None; ppfd: float | None`;
  - `classify(level: int | None, ppfd: object) -> Kind`: unknown when the level is `None` or the PPFD is not a finite non-bool number; otherwise off when `level < MIN_LEVEL`, dark when `ppfd < FLOOR`, else lit;
  - `light_series(rows: Sequence[tuple[float, Mapping[str, Any]]], outlet: int | None) -> list[LightPoint]`;
  - `latest_evidence(points: Sequence[LightPoint]) -> LightPoint | None`: the last dark or lit point;
  - `@dataclass(frozen=True) class DarkRun: first_at: float; last_at: float; level: int; max_ppfd: float; open_start: bool`;
  - `dark_run(points: Sequence[LightPoint]) -> DarkRun | None`.

`dark_run` is the algorithm the tests below pin:
1. Return `None` unless `latest_evidence` is dark.
2. From that point, walk back:
   - skip unknown points;
   - stop at an off or lit point;
   - stop when the earlier dark point lies more than `MAX_GAP_SECONDS` before the dark point already in the run (gaps are measured between the run's own dark points, so a long unknown stretch breaks it).
3. `level` is the latest dark point's level, and `max_ppfd` the run's maximum.
4. `open_start` is `True` when the walk reached the first point of `points` without stopping.

- [ ] **Step 1: Write the failing tests.** Use a helper that builds rows one minute apart:
  - `test_classify_needs_a_known_level_and_a_number`:
    - `(50, 0)` and `(50, 4.9)` are dark; `(50, 5)` is lit;
    - `(9, 0)` is off; `(10, 0)` is dark;
    - `(None, 0)`, `(50, None)`, `(50, float("nan"))` and `(50, True)` are unknown.
  - `test_fifteen_dark_minutes_make_a_run_of_fifteen`: dark at minutes 0–15 gives `first_at` 0, `last_at` 900 and `open_start` True.
  - `test_a_lit_sample_ends_the_run`:
    - dark 0–20, then lit at 21, gives `None`;
    - dark 0–10, lit 11, dark 12–20 gives `first_at` 720 and `open_start` False.
  - `test_the_lamp_going_off_after_the_run_does_not_hide_it`: dark 0–16, then off 17–30, gives `first_at` 0 and `last_at` 960.
  - `test_off_samples_break_a_run`: off 0–5, then dark 6–14, gives `first_at` 360 and `last_at` 840 (shorter than 15 min).
  - `test_unknown_samples_are_skipped_but_a_gap_over_ten_minutes_breaks`:
    - dark 0–5, unknown 6–10, dark 11–20 gives `first_at` 0;
    - dark 0–5, unknown 6–16, dark 17–25 gives `first_at` 1020.
  - `test_level_and_max_ppfd_come_from_the_run`: PPFD 0, 3, 1 at levels 40, 40, 60 gives `level` 60 and `max_ppfd` 3.
  - `test_the_series_follows_the_switched_outlet`: `light_series` with outlet 1 classifies O1 off with dimmer 50 as off, and a missing O1 as unknown.
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement `light_dark.py`.**
- [ ] **Step 4: Run and see them pass.**
- [ ] **Step 5: Commit** — `feat: find a trailing run of light-on-but-dark samples`.

### Task 4: The alert vocabulary — registry, catalogs, device ownership

**Files:**
- Modify:
  - `src/growbridge/codes.py`: add `"light_dark": Code(("sensor", "value", "level", "since_at", "channel", "outlet", "min_level", "floor", "duration_seconds"))` and `"light_watch": Code()` after `frozen_reading`
  - `tests/web/fixtures/message-codes.json`: regenerate it with `PYTHONPATH=src ../../../.venv/bin/python scripts/export_message_codes.py`
  - `src/growbridge/web/workbench/i18n/messages.en.js` and `messages.zh.js`: add the texts and `.action` texts from Global Constraints, next to `frozen_reading`
  - `src/growbridge/web/workbench/i18n/codes.en.js` and `codes.zh.js`: add `alert.kind.light_dark` and `alert.kind.light_watch` after line 224
  - `tests/web/fixtures/known-codes.json`: add `"light_dark"` and `"light_watch"` to `"alert.kind"` (alphabetical), and add `observer/light_watch.py KIND (light_dark)` and `light_watch` under `observer/service.py` to the `_sources` `"alert.kind"` text
  - `src/growbridge/observer/alerts.py`: add `"light_dark"` to `DEVICE_KINDS`
- Test:
  - `tests/observer/test_alert_scope.py` (`test_device_kinds_cover_every_device_producer` gains `"light_dark"`)
  - `tests/web/messages.test.mjs` (a new render test)

- [ ] **Step 1: Write the failing tests.**
  - Add `"light_dark"` to the expected set in `test_device_kinds_cover_every_device_producer`.
  - Add `test("the light_dark alert reads as a percentage, a labelled PPFD and a time", ...)`:
    - call `messageParts(testCtx({ lang: "en" }), "alert", "light_dark", { sensor: "ppfd", value: 0, level: 50, channel: "light", since_at: <a fixed epoch>, outlet: null, min_level: 10, floor: 5, duration_seconds: 900 })`;
    - expect the text to match `/^The light is at 50 %\. Light intensity has read at most 0 µmol\/m²\/s since /`;
    - expect `action` to contain `LIGHT2`.
- [ ] **Step 2: Run and see them fail** — `... -m pytest tests/observer/test_alert_scope.py -q` and `node --test tests/web/messages.test.mjs`.
- [ ] **Step 3: Make the registry, export, catalog and `DEVICE_KINDS` edits listed above.**
- [ ] **Step 4: Run the drift tests and see them pass.**
  - `... -m pytest tests/observer/test_alert_scope.py tests/workbench/test_message_codes.py tests/workbench/test_console_known_codes.py -q`
  - `node --test tests/web/*.test.mjs`
  - Not yet: `test_observer_and_watchdog_alerts_name_registered_codes` stays unchanged until Tasks 5–6 add the calls.
- [ ] **Step 5: Commit** — `feat: codes, texts and device ownership for the light-dark alert`.

### Task 5: `LightWatch` — open, keep and close the alert

**Files:**
- Create: `src/growbridge/observer/light_watch.py`
- Test: `tests/observer/test_light_watch.py`. Build a `Rig` on the pattern of `test_frozen_watch.py`:
  - `feed(minutes, *, on=1, level=50, ppfd=0, o1=None)` appends one sample a minute and leaves out keys whose value is `None`;
  - `check()` advances `clock.mono` by `CHECK_SECONDS` and calls `tick()`.
- Modify: `tests/workbench/test_message_codes.py` (the scanned set gains `"light_dark"`)

**Interfaces:**
- Consumes: `Archive.light_points` (Task 2), and `light_series`, `latest_evidence`, `dark_run` and the constants (Task 3).
- Produces: `class LightWatch` and module constants `KIND = "light_dark"`, `KEY = "light"`, `CHECK_SECONDS` (imported from `frozen_watch`).
  - `LightWatch.__init__(self, archive: Archive, book: AlertBook, outlet: Callable[[], int | None], clock: Clock)`.
  - `async LightWatch.tick(self) -> bool`. It is skipped, returning `False`, when it ran less than `CHECK_SECONDS` ago (by `clock.monotonic()`). It returns `True` when a check completed.

What one check does:
1. Read `light_points(now - WINDOW_SECONDS)` and build the series with `self.outlet()`.
2. **When a `light_dark`/`light` alert is open:**
   - no evidence → nothing;
   - the latest evidence is lit → `book.resolve(KIND, KEY)`;
   - it is dark → raise again with:
     - `since_at` = the open alert's `params["since_at"]` (if that is not a number, the run's `first_at`);
     - `value` = max(the open alert's `value`, `run.max_ppfd`);
     - `level` = the run's `level`.
3. **When none is open:** take `run = dark_run(...)`.
   - If `run.open_start`, recompute it from `light_points(now - LOOKBACK_SECONDS)`.
   - Raise when `run.last_at - run.first_at >= DURATION_SECONDS`.
4. **The server message** (it goes to Telegram):
   `f"Light at {level}% but PPFD at most {value:g} µmol/m²/s for {minutes:.0f} min. Check the lamp's power and outlet, that the dimmer cable is in LIGHT (not LIGHT2), and the PPFD probe's cover and position."`
   Here `minutes = (last dark at - since_at) / 60`.

- [ ] **Step 1: Write the failing tests**
  - `test_fifteen_dark_minutes_raise_one_critical_alert`:
    - `feed(16)`, then `check()`;
    - exactly one open `("light_dark", "light")`: critical, code `light_dark`;
    - params `== {"sensor": "ppfd", "value": 0, "level": 50, "since_at": DAY_START, "channel": "light", "outlet": None, "min_level": 10, "floor": 5.0, "duration_seconds": 900.0}`.
  - `test_fourteen_dark_minutes_raise_nothing`.
  - `test_lights_off_at_night_raise_nothing`: `feed(60, on=0)` and checks → no alert.
  - `test_a_lit_sample_resolves_the_alert`: open it, then `feed(1, ppfd=272)` and `check()` → no open alert.
  - `test_a_night_of_off_samples_keeps_the_alert_open_with_its_start`:
    - open it, then feed 8 h of `on=0`, with a check every 5 fed minutes, then `feed(20)` and `check()`;
    - the same `event_id`, `count > 1`, and `since_at == DAY_START`.
  - `test_a_new_watch_keeps_the_start_of_an_alert_already_open`: open it, `feed(60)`, replace `rig.watch` with a new `LightWatch`, `check()` → `since_at == DAY_START`.
  - `test_a_run_older_than_the_window_is_dated_from_the_lookback`: `feed(120)` with no checks, then `check()` → `since_at == DAY_START`.
  - `test_samples_without_ppfd_are_not_evidence`: `feed(60, ppfd=None)` and checks → no alert.
  - `test_a_switched_outlet_that_is_off_is_not_dark`:
    - with the outlet getter returning 1, `feed(30, o1=0)` → no alert, and `feed(30, o1=None)` → no alert;
    - `feed(16, o1=1)` → an alert with `params["outlet"] == 1`.
  - `test_checks_at_most_every_five_minutes`: the first `tick()` returns True, the next returns False until `CHECK_SECONDS` have passed.
  - In `test_message_codes.py`, add `"light_dark"` to the set in `test_observer_and_watchdog_alerts_name_registered_codes`.
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement `light_watch.py`.** Call `self.book.raise_alert(KIND, KEY, "critical", message, code="light_dark", params=...)` with the literal code.
- [ ] **Step 4: Run and see them pass**, together with `tests/workbench/test_message_codes.py`.
- [ ] **Step 5: Commit** — `feat: LightWatch alerts when the light is on but PPFD stays dark`.

### Task 6: Wire `LightWatch` into the observer, and test it with the simulated AC5

**Files:**
- Modify: `src/growbridge/observer/service.py`
  - `Observer.__init__` gains the keyword `light: LightWatch | None = None`.
  - Add `_watch_light()`, a copy of `_watch_frozen` with the `light_watch` kind, code and message.
  - `tick()` awaits `_watch_light()` right after `_watch_frozen()`.
  - `build_observer` passes `light=LightWatch(archive, book, control.device.light_power_outlet, clock)` and its docstring names the light watch.
- Test: `tests/observer/test_observer_service.py`
- Modify: `tests/workbench/test_message_codes.py` (the scanned set gains `"light_watch"`)

**Interfaces:**
- Consumes: `LightWatch` (Task 5), `FakeFrozen` (already in the test file), `SimulatedTransport` (`set_sensor`, `external_change`, `status`).
- Produces: `Observer.light`.

- [ ] **Step 1: Write the failing tests**
  - `test_a_failing_light_watch_raises_a_critical_alert_without_params`: `rig.observer.light = FakeFrozen(RuntimeError("secret detail"))`, then `tick()` → `("light_watch", "check")` is open: critical, code `light_watch`, params `{}`.
  - `test_the_light_check_alert_resolves_only_after_a_completed_check`: outcomes `(RuntimeError, False, True)`, mirroring the frozen test.
  - `test_the_observer_alerts_when_the_simulated_ac5_lights_without_ppfd` (the observer-level test):
    - set up the simulated AC5: `transport = SimulatedTransport()`, then `transport.external_change("device", "light", mOnOff=1, mLevel=50)` and `transport.set_sensor("ppfd", 0)`;
    - store 16 samples one minute apart whose `data` is `transport.status()` (via the `make_sample` fixture), set `clock.wall = DAY_START + 15 * 60` so the window covers them, then set `rig.observer.light = LightWatch(Archive(db, tmp_path / "archive", clock), rig.book, lambda: None, clock)`;
    - `await rig.observer.tick()` → `light_dark` is open, and `rig.outbox.status(alert.event_id, "telegram") == "pending"`;
    - then `transport.set_sensor("ppfd", 272)`, store one more sample, advance the clock by `CHECK_SECONDS` and tick again → the alert is resolved.
  - `test_build_observer_gives_the_light_watch_the_switched_outlet`:
    - call `build_observer(...)` with `control = SimpleNamespace(readings=lambda: (), safety=lambda: None, device=SimpleNamespace(light_power_outlet=lambda: 1))`;
    - expect `observer.light.outlet() == 1`.
  - In `test_message_codes.py`, add `"light_watch"` to the scanned set.
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Make the `service.py` edits.**
- [ ] **Step 4: Run and see them pass**, with `tests/observer` and `tests/workbench/test_message_codes.py`.
- [ ] **Step 5: Commit** — `feat: the observer runs the light check and reports its failures`.

### Task 7: Wiki (en, zh-CN)

**Files (each in `docs/wiki/en/` and `docs/wiki/zh-CN/`):**
- `The-Five-Agents.md`: a **Light without PPFD** paragraph after the **Frozen readings** paragraph.
- `Troubleshooting-Runbook.md`: rows for `light_dark` (key `light`) and `light_watch` (key `check`) after the `frozen_watch` row. The action column holds the spec's advice.
- `Glossary.md`: a row after `frozen reading`, with term `light on, no PPFD` / `灯开着但测不到光`, code `LightWatch`, `light_dark` alert.
- `Control-and-Safety-Model.md`: a paragraph after the frozen-reading paragraph. It says this alert informs and never pauses, and why: a pause revokes the stage right, which stops the run's lights-off and feedback and still gives no light.

Each text states:
- the trigger: effective level ≥ 10 % and PPFD < 5 µmol m⁻² s⁻¹ for 15 min;
- that samples are checked every 5 min, and the alert opens 15–20 min after the dark begins;
- that it informs only and never pauses;
- that only a lit sample closes it, and the night does not;
- that `since_at` is the first dark sample (looked up as far as 24 h back);
- that the level counts the switched outlet.

- [ ] **Step 1: Write the en pages, then the zh-CN pages.** Match each page's existing table columns and tone.
- [ ] **Step 2: Run** `... -m pytest tests/docs -q`. Expected: pass.
- [ ] **Step 3: Commit** — `docs: the light-on-but-dark alert in the wiki`.

### Task 8: Full verification

- [ ] **Step 1:** `../../../.venv/bin/ruff check src tests && ../../../.venv/bin/ruff format --check src tests` → clean.
- [ ] **Step 2:** `PYTHONPATH=src ../../../.venv/bin/python -m pytest -q` (in the background; it takes minutes) → all pass.
- [ ] **Step 3:** `node --test tests/web/*.test.mjs` → all pass.
- [ ] **Step 4:** If a lint fix changed files, commit it as `chore: format`. Do not push.
