# 运行单里超过水泵单次上限的浇水在审阅时就拦下（设计）

**日期：** 2026-12-18 · **状态：** 团队设计（T-0073） · **分支：** `feat/run-sheet-pump-limit-finding`（从 `origin/main` 117c74ca 开）

## 为什么

运行单的计划浇水（`ManualTask.seconds`）在模型层只限到 60 秒（`MAX_PLANNED_IRRIGATION_SECONDS`，即设置里 `max_pump_seconds` 能取的上限），而设备实际配置的 `max_pump_seconds`（默认 5，最多 60）可以更低。控制服务在浇水那一刻才按这个上限检查（`control/service.py` 的 `_check_irrigation`，拒绝为 `irrigation_seconds_range`）。于是一张计划 10 秒浇水的运行单能通过审阅、被批准、开始运行，直到浇水到点才被拒：现场的人按"计划浇水"被拒，自动浇水同样被拒，那次浇水就没浇。批准了一张设备注定会拒的运行单，等于一个兑现不了的承诺；应当在审阅时就说清楚。

## 现状

- 运行单的程序检查在 `planning/validate.py` 的 `validate_run_sheet(sheet, capabilities, safety, catalog)`，纯函数。`runtime.py` 交给 `WorkflowService` 的 `validate` 每次调用都现读 `control.capabilities()` 和 `control.safety()`；提交、重新检查、批准、换运行单、续批都走它，模型角色里的规划者提交前也走同一个检查（`agents/handlers_common.py`）。
- **`max_pump_seconds` 不在 `Capabilities`（`ports.py`）里。** 它只出现在工作台的 `GET /wb/capabilities` 视图里，由 `workbench/environment.py` 从设置直接拼进去，不经过设备能力。所以检查函数今天拿不到它，能力版本也不随它变。
- 已有的"设备能力"类检查（`level_range`、`level_below_minimum`）都是阻断（`blocking=True`）。`exhaust_min_level` 的先例：设置写进 `Capabilities`，只有偏离默认值时才进入能力版本摘要（没设的部署版本不变），改了它已批准的阶段要人确认续批，而运行单仍违反时续批被拒。

## 改什么（用户和设备看得到的）

1. **`Capabilities` 多一个字段 `max_pump_seconds: float | None = None`。** 真设备（`control/device.py`）总是填入设置里的值；`None` 表示没有说明（只有测试替身会这样），此时不做这项检查。规划者读的设备能力（`handlers_planner.py` 直接输出 `Capabilities`）因此也看得到这个上限，无需另改。
2. **能力版本：** `max_pump_seconds` 只在不等于默认值 5 时写进摘要（键 `max_pump`）。默认部署升级后能力版本不变；改了这个设置（任何方向）版本就变，已批准的阶段按现有续批流程由人确认（`capabilities_changed`，`renewable`），运行单若仍有超长浇水，续批被拒（`renewable_approval` 遇阻断发现返回 None），只能换运行单。
3. **新的阻断发现 `irrigation_too_long`：** `validate_run_sheet` 对每个 `seconds` 不为空、且 `seconds > caps.max_pump_seconds` 的手动任务给一条阻断发现。等于上限不报；没 `seconds` 的手浇水不报；自动和非自动一样报。参数：`task_id`、`at_local`、`seconds`、`max_seconds`。英文 message（给 API 客户端）：`irrigation {task_id} at {at}: a {seconds:g} s pump run is longer than this device allows ({max:g} s); it would be refused when due`。原有的 `manual_task` 提示照旧。
4. **工作台审阅页显示：**
   - 标签：en `Irrigation longer than the pump limit` / zh `浇水超过水泵单次上限`
   - 正文 en：`Irrigation {task_id} at {at_local} plans a {seconds} s pump run, but this device runs the pump for at most {max_seconds} s at a time, so it would be refused when due.`
   - 正文 zh：`浇水任务{task_id}（{at_local}）计划让水泵运行 {seconds} 秒，但这台设备一次最多运行 {max_seconds} 秒，到时会被拒绝。`
   - 处理 en：`Shorten it to at most {max_seconds} s, or split the watering into several tasks at different times.`
   - 处理 zh：`改成不超过 {max_seconds} 秒，或分成不同时间的几次浇水任务。`
5. **规划者说明（`agents/roles.py`）** 加一句：计划浇水的 `seconds` 不得超过设备能力里的 `max_pump_seconds`，否则被拦（`irrigation_too_long`）。
6. 批准被拒走现有路径（阻断发现 → 不能批准、不能续批、换运行单拒为 `approval_blocking_findings`），不新增拒绝码。控制服务在浇水时的检查保持不变，作为最后一道。

## 预计改动的文件（开发者的认领）

产品代码：
- `src/growbridge/ports.py`（`Capabilities.max_pump_seconds`）
- `src/growbridge/control/device.py`（填值；非默认时进摘要）
- `src/growbridge/sim/control.py`（模拟控制可设 `max_pump_seconds`，默认 None）
- `src/growbridge/planning/validate.py`（`_check_irrigation_limit`，接入 `validate_run_sheet`）
- `src/growbridge/codes.py`（`CODES["finding"]` 登记 `irrigation_too_long` 及参数）
- `src/growbridge/agents/roles.py`（规划者说明）
- `src/growbridge/web/workbench/i18n/codes.en.js`、`codes.zh.js`、`messages.en.js`、`messages.zh.js` —— **热点文件**
- `tests/web/fixtures/known-codes.json`、`tests/web/fixtures/message-codes.json` —— 后者是**热点文件**

测试：
- `tests/planning/test_planning_validate.py`、`tests/planning/test_planning_finding_params.py`
- `tests/control/test_pump_limit_capability.py`（新）
- `tests/workflow/test_workflow_stage.py`
- `tests/agents/test_agents_roles.py`

Wiki（同一提交改两种语言）：
- `docs/wiki/en/Configuration-Reference.md`、`docs/wiki/zh-CN/Configuration-Reference.md`：`max_pump_seconds` 一行补上：也限制运行单里的计划浇水（审阅时 `irrigation_too_long` 阻断）；改它会改变设备能力，已批准的阶段要人确认续批。
- `docs/wiki/en/Control-and-Safety-Model.md`、`docs/wiki/zh-CN/Control-and-Safety-Model.md`：水泵一节说明运行单检查先按同一上限拦下。

变更记录：`changelog.d/feat-run-sheet-pump-limit-finding.md`（`### Changed` 一条：审阅时就指出超过设备水泵单次上限的计划浇水，这样的运行单不能批准；改 `max_pump_seconds` 后已批准的阶段要确认续批）。

**不改**（热点文件中本任务不需要碰的）：`runtime.py`（`validate` 已每次现读能力）、`workflow/service.py`、`workbench/api.py`、`denial_codes.py`、`archive/models.py`（60 秒上限保留为模型上界）、`docs/wiki/*/API-Reference.md`（`/wb/capabilities` 的 `max_pump_seconds` 仍从设置读，含义不变）。

## 测试计划（先写，先失败）

全部是同步代码，不涉及 asyncio 时序；3.11 与 3.14 行为一致。工作流测试用 `growbridge.sim.control` 的模拟控制。

1. `test_planning_validate.py`
   - 上限 5，计划浇水 10 秒 → 恰有一条 `irrigation_too_long`，`blocking` 为真，参数 `task_id`、`at_local`、`seconds=10`、`max_seconds=5`。
   - 正好 5 秒 → 无此发现；手浇水（无 `seconds`）→ 无；`max_pump_seconds=None` → 无；自动浇水 10 秒 → 有。
2. `test_planning_finding_params.py`：新发现的参数与 `CODES["finding"]` 登记一致（沿用现有参数化方式）。
3. `test_pump_limit_capability.py`（新，仿 `test_exhaust_minimum.py`）：设置默认 5 时能力版本与改动前相同（钉住旧摘要）；设成 10 时 `capabilities().max_pump_seconds == 10` 且版本改变；能力总带着设置值。
4. `test_workflow_stage.py`：模拟控制上限 5、运行单计划 10 秒 → 提交后审阅有阻断发现，`approve` 被拒；已批准的暂停阶段在模拟控制把上限降到低于计划值并改版本后，`renewable_approval` 为 None。
5. `test_agents_roles.py`：规划者说明提到 `max_pump_seconds`。
6. `tests/web`（node 测试）：两份 fixture 与 i18n 文件里的新代码、参数、动作文本一致。

## 不覆盖

- 自动浇水执行时的行为、控制服务的运行时上限、冷却时间检查：不变。
- 两次计划浇水间隔短于 `pump_cooldown_seconds` 的冲突：另一个问题，本任务不查。
- 工作台运行单编辑表单里浇水秒数输入框按上限限制：表单已从 `/wb/capabilities` 拿得到上限，不在本任务内。
- 已存的旧审阅结果不回溯重算；下一次检查（重新检查、批准、续批）才会出现新发现。

## 决定

1. 新发现阻断批准，而不是提醒：设备注定拒绝的浇水不该被批准；与 `level_range`、`level_below_minimum` 等设备能力类发现一致。
2. 代码名 `irrigation_too_long`，参数 `task_id`、`at_local`、`seconds`、`max_seconds`（与 `manual_task` 提示和 `irrigation_seconds_range` 拒绝的参数名对齐）。
3. 上限进 `Capabilities`，而不是另给 `validate_run_sheet` 传参：这样所有检查路径（含规划者自检、续批）自动拿到现值，规划者也看得到。
4. 能力版本只在值不等于默认 5 时包含它，沿用"未设置的部署版本不变"的约定；改值即改版本，靠现有续批流程让人确认。
5. `max_pump_seconds=None` 时跳过检查，只用于测试替身；真设备总是填值。
6. 等于上限不报（控制服务允许 `seconds <= limit`）。
7. 不新增拒绝码，不改 `workflow/service.py`：阻断发现已经让批准、续批、换运行单被拒。
