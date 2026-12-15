# 设备能施加的因子（自主模式第 1 块）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 光周期这类"设备能施加"的处理因子变成目录数据：条目写明由哪个通道、按档位还是按每天小时数施加；运行单核对和运行后的设备记录核对都检查它；研究者和引导 AI 都能提议这样的因子。

**Architecture:** 目录条目加可选字段 `applies`（`vocab/catalog.py`）。新模块 `planning/requirements.py` 从处理和目录算出"要求"（因子、通道、方式、值）；新模块 `planning/daily_hours.py` 算运行单每天开几分钟、设备记录每个完整日开几小时。`planning/treatment.py` 按要求逐条核对；报告路径保留样本时间戳。提议检查放开带 `applies` 的因子；引导草稿的处理缺口像测量缺口一样起草条目，页面给"提议"按钮。

**Tech Stack:** Python 3.11+ / FastAPI / pydantic v2 / SQLite；原生 JS 工作台；pytest；`node --test`。

**Spec:** [`docs/superpowers/specs/2026-12-08-agent-autonomy-design.md`](../specs/2026-12-08-agent-autonomy-design.md) §5.3 和 §7 第 1 块（研究者 2026-12-08 批准，65e9782）。第 2、3 块的计划在本块合并后再写，那时能照着已合并的接口写。

## Global Constraints

**分支与提交**
- 从 `docs/agent-autonomy-design`（设计 + 本计划）切 `feat/device-applied-factors`，在新 worktree 里做（`superpowers:using-git-worktrees`）；PR 带上设计和计划。
- 提交信息 `<type>: <description>`，结尾 `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`。不推送、不开 PR，除非研究者说。

**跑测试**
- worktree 里：`PYTHONPATH=src ../../../.venv/bin/pytest …`。用裸 `pytest`（`python -m pytest` 会藏起 sys.path 的导入错误），不用 `-n`。
- 页面：`node --test tests/web/*.test.mjs`（汇总行以 `ℹ` 开头）。
- 3.11 全量照 `.github/workflows/ci.yml`：建 3.11 venv，按 constraints 装 dev extras，再裸 `pytest`。3.11 的 `asyncio.wait_for` 和 3.14 行为不同，必须真跑一遍。
- lint：`../../../.venv/bin/ruff check --no-cache src tests scripts` 和 `../../../.venv/bin/ruff format --no-cache --check src tests scripts`（行宽 100）。

**不变的东西**
- `catalog.toml`、`catalog.lock.json` 不改；`photoperiod` **不**加进随包目录（设计 §5.3）。
- 没有 `applies` 的条目：`model_dump()` 里没有 `applies` 键，`defining_digest()` 和今天相同。所以本地条目的合并摘要、快照里的目录记录、协议摘要逐字节不变。
- 处理里没有带 `applies` 的因子时，`check_treatment`、`delivered`、`unread` 的结果和今天相同：现有 `tests/test_planning_treatment.py` 一行不改照样全过。
- 常数：`TOLERANCE_MINUTES = 5`、`DELIVERED_TOLERANCE_MINUTES = 15`（设计原值）、`MAX_SAMPLE_GAP_SECONDS = 900`（Task 3 定）。
- `daily_hours` 条目：quantity `duration`、unit `h/d`、`min` / `max` 在 0–24 之内；`level` 条目：quantity `level`、unit `%`。`applies` 只能出现在 `factor` 条目上。
- 每个新问题码在 `vocab.en.js` / `vocab.zh.js` 里有 `vocab.problem.<code>`，新的运行单问题在 `codes.en.js` / `codes.zh.js` 里有 `findingProblem.<kind>`，中英文都要。

## Review Focus

1. **跨午夜的时间表**（20:00 开、08:00 关）应算出每天 12 小时，不是负数或 0。→ Task 2 `test_a_schedule_across_midnight_counts_the_night`。
2. **只有一个动作的时间表**：全天 80 是 24 小时，全天 0 是 0 小时。→ Task 2 `test_a_single_action_holds_all_day`。
3. **夏令时切换日**（Europe/Helsinki 2026-03-29，当天只有 23 小时）：设备记录按实际经过的时间算，这一天照样算完整日。→ Task 3 `test_a_dst_day_is_23_hours_long_and_still_counts`。
4. **记录有缺口**：一天里两个样本相隔超过 15 分钟，这天不算完整日；一个完整日都没有时，通道列入 `unread`，既不报已施加也不报偏差。样本没有 `captured_at` 时用 `received_at`。→ Task 3 的三个测试。
5. **改动前确认的本地条目**（存的 JSON 没有 `applies`）照样读出，导出的键和以前完全一样。→ Task 1 `test_a_local_entry_stored_before_applies_still_reads`。

---

### Task 1: 目录条目写明设备怎么施加它

**Files:**
- Modify: `src/growbridge/vocab/catalog.py`（`QUANTITIES`、新 `Applies`、`Variable.applies`、`defining_digest`、`variable_problems`）
- Create: `tests/photoperiod_support.py`（和 `tests/vocab_support.py` 同样放在 `tests/` 下，按 `from photoperiod_support import …` 导入）
- Create: `tests/vocab/test_catalog_applies.py`
- Modify: `docs/wiki/en/Variable-Catalog.md`、`docs/wiki/zh-CN/Variable-Catalog.md`

**Interfaces:**
- Produces:
  - `QUANTITIES` 多一个 `"duration"`；`MEASURES = ("level", "daily_hours")`
  - `class Applies(Model): channel: Channel; measure: Literal["level", "daily_hours"]`（`Channel` 来自 `growbridge.archive.models`）
  - `Variable.applies: Applies | None = None`
  - `variable_problems` 的新问题码：`applies_not_factor`（field `applies_measure`）、`applies_quantity`（field `quantity`，`expected` 是 `duration` 或 `level`）、`applies_unit`（field `unit`，`expected` 是 `h/d` 或 `%`）、`applies_range`（field `min` 或 `max`）
  - `tests/photoperiod_support.py`：`PHOTOPERIOD: dict`（下面的字段）、`PHOTOPERIOD_TOML: str`（同一条目的 `[[variable]]` 表）、`photoperiod_catalog() -> Catalog`（`load_catalog(packaged_text() + PHOTOPERIOD_TOML)`）

- [ ] **Step 1: 写失败的测试**

```python
# tests/photoperiod_support.py
PHOTOPERIOD = {
    "id": "photoperiod", "kind": "factor", "label_en": "Photoperiod", "label_zh": "光周期",
    "quantity": "duration", "unit": "h/d", "min": 0, "max": 24,
    "applies": {"channel": "light", "measure": "daily_hours"},
}
# PHOTOPERIOD_TOML 写同样的字段，applies 用行内表：
# applies = { channel = "light", measure = "daily_hours" }
```

```python
# tests/vocab/test_catalog_applies.py
OLD_KEYS = {"id", "kind", "label_en", "label_zh", "quantity", "unit", "method", "min", "max",
            "aliases", "deprecated", "replaced_by", "refs"}

def test_a_factor_entry_says_which_channel_applies_it_and_how():
    entry = Variable.model_validate(PHOTOPERIOD)
    assert entry.applies == Applies(channel=Channel.LIGHT, measure="daily_hours")
    assert variable_problems(entry, {"photoperiod"}) == ()

def test_an_entry_without_applies_dumps_and_digests_as_before():
    light = packaged_catalog().get("light")
    assert set(light.model_dump(mode="json")) == OLD_KEYS
    assert light.defining_digest() == content_digest(
        {name: getattr(light, name) for name in DEFINING_FIELDS})

def test_applies_is_a_defining_field():
    fan = {**PHOTOPERIOD, "applies": {"channel": "fan", "measure": "daily_hours"}}
    assert (Variable.model_validate(PHOTOPERIOD).defining_digest()
            != Variable.model_validate(fan).defining_digest())

@pytest.mark.parametrize("change, code", [
    ({"kind": "manual", "method": "by hand"}, "applies_not_factor"),
    ({"quantity": "level"}, "applies_quantity"),
    ({"unit": "h"}, "applies_unit"),
    ({"max": 25}, "applies_range"),
    ({"min": -1}, "applies_range"),
    ({"applies": {"channel": "light", "measure": "level"}}, "applies_quantity"),
])
def test_applies_must_agree_with_the_entry(change, code):
    entry = Variable.model_validate({**PHOTOPERIOD, **change})
    assert code in [p.code for p in variable_problems(entry, {"photoperiod"})]

def test_a_catalog_reads_applies_from_an_inline_table():
    assert photoperiod_catalog().get("photoperiod").applies.measure == "daily_hours"

def test_a_local_entry_stored_before_applies_still_reads():
    stored = packaged_catalog().get("light").model_dump_json()  # 改动前存下的样子
    entry = Variable.model_validate_json(stored)
    assert entry.applies is None and set(entry.model_dump(mode="json")) == OLD_KEYS
```

- [ ] **Step 2: 跑测试，确认失败**

Run: `PYTHONPATH=src ../../../.venv/bin/pytest tests/vocab/test_catalog_applies.py -q`
Expected: FAIL（`ImportError: cannot import name 'Applies'`）

- [ ] **Step 3: 在 `vocab/catalog.py` 实现**
  - `Applies` 和 `Variable.applies` 照上面的接口。
  - `Variable` 加 `@model_serializer(mode="wrap")`：`applies` 是 None 时把这个键从结果里去掉（所有 `model_dump` 都经过这里：快照记录、合并摘要、提议存储、`Model.digest`）。
  - `defining_digest()`：在 `DEFINING_FIELDS` 七个字段之外，`applies` 不是 None 时加上 `"applies": self.applies.model_dump(mode="json")`。`DEFINING_FIELDS` 元组本身不改。
  - `variable_problems` 加四条规则：`applies` 在非 `factor` 条目上 → `applies_not_factor`；`daily_hours` 要 quantity `duration` / unit `h/d`，`level` 要 quantity `level` / unit `%`；`daily_hours` 的 `min < 0` 或 `max > 24` → `applies_range`。

- [ ] **Step 4: 跑测试，确认通过**

Run: `PYTHONPATH=src ../../../.venv/bin/pytest tests/vocab tests/test_planning_treatment.py -q`
Expected: 全部 PASS（`test_vocab_lock.py` 不改照样过）

- [ ] **Step 5: 写 wiki**：两份 `Variable-Catalog.md` 各加一节 `applies`：两种方式、各自要求的物理量和单位、0–24 的范围、它是定义字段；附光周期的 TOML 例子（标明只是例子，不在随包目录里）。

- [ ] **Step 6: 提交**：`feat: a catalog factor can say which channel applies it and how`

---

### Task 2: 运行单核对认得每天小时数

**Files:**
- Create: `src/growbridge/planning/requirements.py`
- Create: `src/growbridge/planning/daily_hours.py`
- Modify: `src/growbridge/planning/treatment.py`（`applies`、`check_treatment`、`_describe`、`_problem_texts`）
- Modify: `src/growbridge/agents/handlers_common.py:118`（传 `deps.workflow.catalog`）
- Modify: `src/growbridge/web/workbench/i18n/codes.en.js`、`codes.zh.js`（`findingProblem.daily_hours`）
- Modify: `tests/photoperiod_support.py`（加 `photoperiod_protocol()`）
- Create: `tests/planning/test_planning_daily_hours.py`

**Interfaces:**
- Consumes: Task 1 的 `Variable.applies`、`Applies`、`photoperiod_catalog()`
- Produces:
  - `class Requirement(Model): factor: str; channel: Channel; measure: Literal["level", "daily_hours"]; value: float`
  - `requirements(treatment: Treatment, catalog: Catalog | None) -> tuple[Requirement, ...]`：键是通道名、值是数字的因子 → `level`（今天的规则，不看目录）；其他键在目录里有 `applies` → 按它的方式；其余什么也不产生。顺序同 `treatment.factors`。
  - `minutes_on(actions: Sequence[TimedAction]) -> int`（`daily_hours.py`）：一天 1440 分钟里 `scheduled_level > 0` 的分钟数（午夜前最后一个动作延续到第二天第一个动作，和 `scheduled_level` 一样）。
  - `TOLERANCE_MINUTES = 5`（`daily_hours.py`）
  - `applies(sheet: RunSheet, treatment: Treatment, catalog: Catalog | None = None) -> list[Problem]`
  - `check_treatment(sheet, protocol, round_number, catalog: Catalog | None = None) -> tuple[Finding, ...]`
  - 新问题：`{"kind": "daily_hours", "channel": "light", "level": None, "other": None, "hours": 18.0, "wanted": 9.0}`；通道不归主机控制时照旧是 `not_host`。
  - `photoperiod_protocol() -> ResearchProtocol`：`make_protocol(treatments=…, allocations=…, control_treatment_id="short")`，处理 `short = {"light": 80, "photoperiod": 9}`、`long = {"light": 80, "photoperiod": 18}`，第 1 轮 `short`、第 2 轮 `long`；同一模块导出 `SHORT`、`LONG` 两个 `Treatment`，供 Task 3 和 Task 7 用。

- [ ] **Step 1: 写失败的测试**

```python
def hours(*pairs):  # ("06:00", 80), ("15:00", 0) → 一张只有灯的运行单
    ...

def test_minutes_on_counts_the_minutes_the_light_is_on():
    assert minutes_on(actions(("06:00", 80), ("15:00", 0))) == 540

def test_a_schedule_across_midnight_counts_the_night():
    assert minutes_on(actions(("20:00", 80), ("08:00", 0))) == 720

def test_a_single_action_holds_all_day():
    assert minutes_on(actions(("06:00", 80))) == 1440
    assert minutes_on(actions(("06:00", 0))) == 0

def test_a_photoperiod_treatment_needs_its_hours_on_the_sheet():
    sheet, protocol, catalog = hours(("06:00", 80), ("15:00", 0)), photoperiod_protocol(), photoperiod_catalog()
    assert check_treatment(sheet, protocol, 1, catalog) == ()
    (finding,) = check_treatment(sheet, protocol, 2, catalog)
    assert finding.code == "treatment_not_applied" and finding.blocking
    assert {"kind": "daily_hours", "channel": "light", "level": None, "other": None,
            "hours": 9.0, "wanted": 18.0} in finding.params["problems"]

def test_five_minutes_off_is_within_tolerance():
    protocol, catalog = photoperiod_protocol(), photoperiod_catalog()
    assert check_treatment(hours(("06:00", 80), ("15:05", 0)), protocol, 1, catalog) == ()
    assert check_treatment(hours(("06:00", 80), ("15:06", 0)), protocol, 1, catalog) != ()

def test_without_the_catalog_a_photoperiod_is_not_checked():
    assert check_treatment(hours(("06:00", 80), ("15:00", 0)), photoperiod_protocol(), 2) == ()

def test_a_photoperiod_on_a_device_owned_light_is_not_applied():
    # ChannelPlan(light, DEVICE)；期望的问题 kind 是 "not_host"
```

- [ ] **Step 2: 跑测试，确认失败**（`ModuleNotFoundError: growbridge.planning.daily_hours`）

- [ ] **Step 3: 实现**
  - `requirements.py`、`daily_hours.minutes_on` 照接口。
  - `treatment.applies`：对每个 `level` 要求照旧调 `_problems`；对每个 `daily_hours` 要求，先要求通道归主机控制，再拿这个通道的定时动作算 `minutes_on`，和 `value * 60` 相差超过 `TOLERANCE_MINUTES` 就产生 `daily_hours` 问题（`hours` = 分钟 / 60）。
  - 运行单这一层不看灯的插座：设计 §5.3 写了"灯还要满足插座有电"，但今天的档位核对在运行单上也不看插座（`switch_light_outlet` 开着时插座跟着灯走）。插座有没有电只在运行后的设备记录里核对（Task 3 沿用 `_recorded`）。（计划的决定，PR 里写明。）
  - `check_treatment`：可核对的处理 = `requirements(t, catalog)` 非空的处理（原来是 `levels(t)` 非空），其余流程不变。
  - `_describe` 写出小时（`photoperiod 9 h/d`）；`_problem_texts` 的英文是 `light is on 18 h a day, not 9 h`。
  - i18n：`findingProblem.daily_hours` 英文 `{channel} is on {hours} h a day; the treatment wants {wanted} h`，中文 `{channel}每天开 {hours} 小时，处理要求 {wanted} 小时`。
  - `handlers_common.check_sheet` 把 `deps.workflow.catalog` 传给 `check_treatment`。

- [ ] **Step 4: 跑测试，确认通过**

Run: `PYTHONPATH=src ../../../.venv/bin/pytest tests/planning tests/test_planning_treatment.py tests/workbench/test_console_known_codes.py tests/workbench/test_message_codes.py -q`
Expected: 全部 PASS

- [ ] **Step 5: 提交**：`feat: the sheet check counts the hours a day a photoperiod factor asks for`

---

### Task 3: 运行后的设备记录核对每天小时数

**Files:**
- Modify: `src/growbridge/planning/daily_hours.py`（`hours_by_day`）
- Modify: `src/growbridge/planning/treatment.py`（`delivered_hours`、`unread_hours`）
- Modify: `src/growbridge/workflow/store.py`（`experiment_timezone`）
- Modify: `src/growbridge/agents/handlers_report.py`（`_samples` 保留时间，`_treatment_check`）
- Modify: `tests/agents/test_report_light_power.py`（假 `_samples` 改成返回带时间的样本；假 `deps` 加 `workflow`）
- Test: `tests/planning/test_planning_daily_hours.py`、`tests/agents/test_report_light_power.py`、`tests/workflow/` 下现有的 store 测试文件

**Interfaces:**
- Consumes: Task 2 的 `requirements`、`Requirement`
- Produces:
  - `TimedSample = tuple[float, Mapping[str, Any]]`（UTC 秒、样本 `data`）
  - `MAX_SAMPLE_GAP_SECONDS = 900`、`DELIVERED_TOLERANCE_MINUTES = 15`（`daily_hours.py`）
  - `hours_by_day(points: Sequence[tuple[float, int | None]], timezone: str) -> dict[date, float]`：参数是已读出的（时间，档位）；只返回完整日。它不读样本，所以不会和 `treatment.py` 互相导入。
  - `delivered_hours(samples: Sequence[TimedSample], treatment: Treatment, catalog: Catalog, light_outlet: int | None, timezone: str) -> list[dict]`：每个偏差是 `{"channel", "kind": "daily_hours", "hours": 要求值, "days": [{"date": "YYYY-MM-DD", "hours": 记录值}]}`，只列相差超过 15 分钟的日子。
  - `unread_hours(samples, treatment, catalog, light_outlet, timezone) -> list[str]`：一个完整日都没有的 `daily_hours` 通道。
  - `WorkflowStore.experiment_timezone(experiment_id: str) -> str | None`：这个实验最早一个阶段的运行单的 `timezone`。

- [ ] **Step 1: 写失败的测试**

```python
HEL = "Europe/Helsinki"

def test_recorded_hours_count_complete_days_only():
    # 2026-12-09 00:00 前一刻到 2026-12-11 12:00（赫尔辛基），每 10 分钟一个点，06:00–15:00 为 80
    assert hours_by_day(points_between(...), HEL) == {date(2026, 12, 9): 9.0, date(2026, 12, 10): 9.0}

def test_a_day_with_a_long_gap_is_not_counted():
    # 同上，但 12-10 当天删掉 16 分钟的点 → 只剩 12-09
    ...

def test_a_dst_day_is_23_hours_long_and_still_counts():
    # 2026-03-29 赫尔辛基，06:00–15:00 为 80 → {date(2026, 3, 29): 9.0}
    ...

def test_delivered_hours_report_days_off_by_more_than_15_minutes():
    # 要求 9：一天记录 9.25 小时不报；一天 9.5 小时报
    (problem,) = delivered_hours(samples, SHORT, photoperiod_catalog(), None, HEL)
    assert problem["kind"] == "daily_hours" and problem["days"] == [{"date": "2026-12-10", "hours": 9.5}]

def test_no_complete_day_leaves_the_channel_unread():
    assert unread_hours(six_hours_of_samples, SHORT, photoperiod_catalog(), None, HEL) == ["light"]
    assert delivered_hours(six_hours_of_samples, SHORT, photoperiod_catalog(), None, HEL) == []

def test_samples_without_a_capture_time_use_the_receive_time(tmp_path):
    # 写一个 samples.jsonl，一行 captured_at = null、received_at = 100.0
    assert handlers_report._samples(deps_with_archive(tmp_path), snap)[0][0] == 100.0
```

- [ ] **Step 2: 跑测试，确认失败**

- [ ] **Step 3: 实现**
  - `hours_by_day` 的算法（时间点和测试一起决定不了这一部分）：

```
按时间排序；相邻两点 (t0, l0)、(t1, _)：t1 - t0 <= MAX_SAMPLE_GAP_SECONDS 且 l0 不是 None 时，
[t0, t1) 是"已知"区间，档位 l0。
在 ZoneInfo(timezone) 的每个本地午夜处切开已知区间。
对每个本地日期：known = 落在 [当天午夜, 次日午夜) 的已知秒数，on = 其中档位 > 0 的秒数。
known 等于这一天的实际长度（23、24 或 25 小时）时，这一天完整，返回 on / 3600。
```
  - `delivered_hours` / `unread_hours`：对每个 `daily_hours` 要求，用现有的 `_recorded`（灯照旧看插座有电）把样本读成（时间，档位），交给 `hours_by_day`。
  - `_samples` 返回 `list[TimedSample]`，时间取 `captured_at`，它是 None 时取 `received_at`。`_treatment_check` 把样本的 `data` 交给现有的 `delivered` / `unread`。处理有 `daily_hours` 要求时，再用 `deps.workflow.catalog` 和 `store.experiment_timezone(snap.experiment_id)` 调 `delivered_hours` / `unread_hours`，结果并进同一个 `details` / `unverified`。时区是 None 时，这些通道列入 `unverified`。

- [ ] **Step 4: 跑测试，确认通过**

Run: `PYTHONPATH=src ../../../.venv/bin/pytest tests/planning tests/agents tests/workflow tests/observer/test_observer_report.py -q`
Expected: 全部 PASS

- [ ] **Step 5: 提交**：`feat: the round report checks the hours a day the device kept a photoperiod`

---

### Task 4: 研究者能提议设备能施加的因子

**Files:**
- Modify: `src/growbridge/vocab/proposal_checks.py`
- Modify: `src/growbridge/vocab/desk.py`（`_entry_fields` 把 `applies` 摊成两个平的字段）
- Modify: `src/growbridge/workbench/catalog.py`（`ProposalIn`、`_has_draft`、`_origin`）
- Modify: `src/growbridge/web/workbench/i18n/vocab.en.js`、`vocab.zh.js`
- Test: `tests/vocab/test_proposal_checks.py`、`tests/vocab/test_catalog_desk.py`、`tests/workbench/test_workbench_catalog.py`

**Interfaces:**
- Consumes: Task 1 的 `Applies`、`MEASURES` 和新问题码
- Produces:
  - `ENTRY_FIELDS` 末尾加 `"applies_channel", "applies_measure"`；`PROPOSABLE_KINDS = frozenset({"manual", "factor"})`
  - `proposed_entry(fields)`：两个平的字段都有时生成 `applies=Applies(...)`
  - 问题码：不带 `applies` 的因子仍是 `factor_deferred`（field `kind`，英文 `a factor entry needs the channel and the measure the device applies it by`）；`applies_channel_unknown`、`applies_measure_unknown`（字段同名）
  - `ProposalIn.applies_channel: str | None = None`、`ProposalIn.applies_measure: str | None = None`
  - `CatalogRoutes._has_draft(session_id: str, draft_id: str, *, gap_step: StepId | None = None) -> bool`：`factor` 条目要求草稿的 `treatments` 块是缺口，`manual` 条目要求 `measures` 块是缺口

- [ ] **Step 1: 写失败的测试**
  - `test_proposal_checks.py`：
    - 光周期的平字段 → `proposal_problems(...) == ()`，`proposed_entry(...).applies == Applies(channel=Channel.LIGHT, measure="daily_hours")`；
    - 去掉两个 `applies_*` → `("kind", "factor_deferred")`；
    - `applies_channel="lamp"` → `applies_channel_unknown`；
    - `quantity="level"` → `applies_quantity`；
    - manual 带 `applies_*` → `applies_not_factor`。
    - 原来的参数 `({"kind": "factor"}, ("kind", "factor_deferred"))` 保留。
  - `test_catalog_desk.py`：`test_confirming_a_photoperiod_installs_a_factor_with_applies`。确认后装进的目录 `get("photoperiod").applies.measure == "daily_hours"`。
  - `test_workbench_catalog.py`：
    - `test_a_drafted_factor_needs_a_draft_whose_treatments_block_is_a_gap`；
    - `test_a_drafted_manual_entry_from_a_treatments_gap_is_refused`（`unknown guide_draft`）。

- [ ] **Step 2: 跑测试，确认失败**

- [ ] **Step 3: 实现**：照接口。`_candidate` 只在两个字段都是已知值时组装 `Applies`，否则留 None，问题由 `_own_problems` 报。`_origin` 按 `body.kind` 选 `gap_step`。i18n 加三个问题码的说明，`vocab.problem.factor_deferred` 改成"处理因子要写明由哪个通道、按什么方式施加。"/ "A treatment factor needs the channel and the measure the device applies it by."。

- [ ] **Step 4: 跑测试，确认通过**

Run: `PYTHONPATH=src ../../../.venv/bin/pytest tests/vocab tests/workbench/test_workbench_catalog.py tests/workbench/test_message_codes.py -q`
Expected: 全部 PASS

- [ ] **Step 5: 提交**：`feat: a factor the device applies can be proposed to the catalog`

---

### Task 5: 引导为处理缺口起草因子条目

**Files:**
- Modify: `src/growbridge/guide/draft_tool.py`（处理缺口的 schema、`_read_entries`、`_kind_problem`、`_gap_block`、`_treatments`）
- Modify: `src/growbridge/guide/draft_prompt.py:25-33`
- Test: `tests/guide/test_guide_draft_tool.py`

**Interfaces:**
- Consumes: Task 4 的 `ENTRY_FIELDS`、`proposal_problems` 对因子的规则
- Produces:
  - `_TREATMENTS_GAP`：和 `_MEASURES_GAP` 同样的结构。条目字段是 `id`、`label_en`、`label_zh`、`quantity`（枚举 `QUANTITIES`）、`unit`、`min`、`max`、`applies_channel`（枚举 `Channel` 的值）、`applies_measure`（枚举 `MEASURES`）。必填项是除 `min` / `max` 外的全部；`method` 可选。
  - `_read_entries(raw, catalog, kind: Literal["manual", "factor"])`、`_kind_problem(item, kind)`、`_gap_block(gap, catalog=None, kind="manual")`。留下的条目是平的字段字典（因子带 `kind: "factor"` 和两个 `applies_*`）。

- [ ] **Step 1: 写失败的测试**
  - `test_a_treatments_gap_keeps_drafted_factor_entries`：缺口带光周期条目 → `block.entries[0]["applies_measure"] == "daily_hours"`，`block.entries[0]["kind"] == "factor"`；
  - `test_a_treatments_gap_drops_a_factor_without_applies` → dropped 是 `kind: factor_deferred`；
  - `test_a_treatments_gap_drops_a_manual_entry` → `kind: kind_not_allowed`；
  - 原来测量缺口里 `("factor", "kind: factor_deferred")` 那条保留（测量缺口仍不起草因子）。

- [ ] **Step 2: 跑测试，确认失败**

- [ ] **Step 3: 实现**：`"treatments": _with_gap(_TREATMENTS, _TREATMENTS_GAP)`；`_treatments` 读到缺口时调 `_gap_block(read.gap, catalog, "factor")`。提示词第 25–33 行改成：处理块是缺口时，在 `entries` 里起草缺的处理因子（最多 3 个），写明 `applies_channel` 和 `applies_measure`。日长用 `daily_hours`、quantity `duration`、unit `h/d`、范围 0–24；档位用 `level`、quantity `level`、unit `%`。设备施加不了的因子（例如营养液 EC）只写缺口，不起草。测量块照旧只起草人工测量变量。

- [ ] **Step 4: 跑测试，确认通过**

Run: `PYTHONPATH=src ../../../.venv/bin/pytest tests/guide -q`
Expected: 全部 PASS

- [ ] **Step 5: 提交**：`feat: the guide drafts the factor a treatments gap is missing`

---

### Task 6: 引导页和目录表单提议因子

**Files:**
- Modify: `src/growbridge/web/workbench/pages/catalog-entry.js`（`entryForm` 的 `kind` 选项、`entrySummary`）
- Modify: `src/growbridge/web/workbench/pages/guide-gap.js`（`measuresGapParts` → `gapParts`，删掉 `factorWait`）
- Modify: `src/growbridge/web/workbench/pages/guide-sheet.js:111`
- Modify: `src/growbridge/web/workbench/pages/catalog.js`（自己填的表单可选种类）
- Modify: `src/growbridge/web/workbench/i18n/vocab.en.js`、`vocab.zh.js`
- Test: `tests/web/guide-sheet.test.mjs`、`tests/web/catalog.test.mjs`

**Interfaces:**
- Consumes: Task 4 的路由字段、Task 5 的草稿条目字段
- Produces:
  - `entryForm(ctx, { initial, quantities, onSubmit, onCancel, kind = "manual" })`：`kind` 是 `"factor"` 时多两个必填下拉框 `applies_channel`（light / exhaust / fan / pump）和 `applies_measure`（level / daily_hours）；`kind` 是 `null` 时先给一个种类下拉框（测量变量 / 处理因子）。提交的值带 `kind`。
  - `gapParts(ctx, block, gap)`：`block.step` 是 `measures` 时按 `manual`，是 `treatments` 时按 `factor`；其余和今天的 `measuresGapParts` 一样（起草的条目、各自的提议状态、提议按钮、自己填按钮）。`openForm` 不再写死 `kind: "manual"`。
  - i18n 新键：`vocab.field.applies_channel`、`vocab.field.applies_measure`、`vocab.measure.level`、`vocab.measure.daily_hours`、`vocab.quantity.duration`、`vocab.kind.manual`、`vocab.kind.factor`；删掉 `vocab.guide.factorWait`。

- [ ] **Step 1: 写失败的测试**
  - `guide-sheet.test.mjs` 第 697 行那条换成 `"a treatments gap lists the drafted factors with a propose button"`：缺口带光周期条目时，页面上有它的摘要（含"每天小时数"）和"提议"按钮；按下后发出的请求带 `kind: "factor"`、`applies_channel: "light"`、`applies_measure: "daily_hours"`；不再出现"要等'人工施加的处理'"那句。
  - `catalog.test.mjs`：`"a factor form asks for the channel and the measure"`：`kind: "factor"` 的表单缺 `applies_measure` 时不提交，填齐后提交的值带这两个字段。

- [ ] **Step 2: 跑测试，确认失败**

Run: `node --test tests/web/guide-sheet.test.mjs tests/web/catalog.test.mjs`

- [ ] **Step 3: 实现**：照接口。

- [ ] **Step 4: 跑全部页面测试，确认通过**

Run: `node --test tests/web/*.test.mjs`
Expected: `ℹ fail 0`

- [ ] **Step 5: 提交**：`feat: the guide page proposes the factor a treatments gap drafted`

---

### Task 7: 端到端：光周期从提议到报告，再全量验证

**Files:**
- Create: `tests/planning/test_photoperiod_end_to_end.py`

**Interfaces:**
- Consumes: Task 1–4 的全部接口；`CatalogDesk`、`CatalogProposals`（照 `tests/vocab/test_catalog_desk.py` 的 `db` / `clock` 夹具）；`check_protocol(protocol, catalog, declared_before)`

- [ ] **Step 1: 写测试 `test_a_proposed_photoperiod_is_checked_from_protocol_to_report`**
  1. 用光周期的平字段提议并确认，拿到装进来的目录。
  2. 在这个目录下，`check_protocol(photoperiod_protocol(), catalog, frozenset()) == []`。
  3. 06:00–15:00 的运行单：第 1 轮 `check_treatment` 为空，第 2 轮报 `daily_hours`。
  4. 按这张运行单生成两天的样本（每 10 分钟一点），第 1 轮的 `delivered_hours` 为空，第 2 轮列出两天。
  5. 在随包目录下，同一份协议的 `check_protocol` 报 `factor photoperiod is not a factor in the catalog`。今天的行为不变。

- [ ] **Step 2: 跑这个测试，确认通过**（它只把前几个任务连起来；某一步失败说明前面的任务漏了东西，回到那个任务修）

- [ ] **Step 3: 全量验证**
  - `PYTHONPATH=src ../../../.venv/bin/pytest -q`：全部 PASS
  - `node --test tests/web/*.test.mjs`：`ℹ fail 0`
  - 3.11：照 `ci.yml` 跑一遍，全部 PASS
  - `ruff check --no-cache` 和 `ruff format --no-cache --check`（`src tests scripts`）：干净
  - `git diff main -- src/growbridge/vocab/catalog.toml src/growbridge/vocab/catalog.lock.json`：没有输出

- [ ] **Step 4: 提交**：`test: a photoperiod goes from proposal to the round report`

- [ ] **Step 5: 交给研究者**：列出分支、提交和验证结果。推送和开 PR 等研究者说。
