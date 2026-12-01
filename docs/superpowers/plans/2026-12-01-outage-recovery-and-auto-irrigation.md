# 设备控制关闭不再静默、断网与重启后自动恢复、自动浇水 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 设备控制关闭时，需要写设备的阶段不能开始；写入被持续拒绝时告警。断网、读数过期和重启造成的暂停，在链路稳定后自动恢复并改回运行单。两道开关都打开时，计划浇水可以由系统自动执行；Pi 丢失服务器时，用预存指令关泵并回报。

**Architecture:**
- **第 0 阶段**：在单独的分支上，把生产环境正在运行的拆分部署代码清理后合进 main。
- **第 1 阶段**：`planning/writes.py` 判断运行单是否要写设备，工作流在开始、恢复、交还前检查。执行器在 `TickReport` 里给出结构化的拒绝和成功写入，`runtime_refusals.py` 据此开关告警。
- **第 2 阶段**：`workflow/auto_resume.py` 根据阶段历史判断一次暂停能否自动恢复；`WorkflowService` 增加一个由系统调用的恢复入口；`runtime_auto.py` 里的 `AutoResume` 每 30 秒检查一次条件并计算稳定窗口；`recovery.py` 放宽退出条件。
- **第 3 阶段**：Pi 端协议 2（arm、disarm、事件回报）；控制服务开泵前先在 Pi 上预存关泵指令；`auto_irrigation.py` 到点执行计划浇水，错过时写一条 `not_run` 记录。

**Tech Stack:** Python 3.12 / FastAPI / pydantic / SQLite；asyncio；SSH stdio 边缘协议（`remote_ble.py`）；原生 JS 工作台；pytest（`asyncio_mode = "auto"`）；`node --test`。

**Spec:** [`docs/superpowers/specs/2026-12-01-outage-recovery-and-auto-irrigation-design.md`](../specs/2026-12-01-outage-recovery-and-auto-irrigation-design.md)

## Global Constraints

- **环境和检查。** 每个工作树单独建环境：`python3 -m venv .venv && .venv/bin/python -m pip install -c constraints-tested.txt -e '.[dev,docs]'`。每次提交前，`.venv/bin/pytest -q`、`node --test tests/web/*.test.mjs`、`.venv/bin/ruff check src tests` 必须全部通过。
- **runtime.py 行数。** `src/growbridge/runtime.py` 不得超过 800 行（由 `tests/test_runtime_size.py` 检查；现在是 796 行）。新的运行时行为放在各自的模块里：
  - 第 1 阶段在 runtime.py 只加 1 行 import、1 行启动调用，并改动 1 行步骤；
  - 第 2 阶段只加 1 行 import、1 行步骤；
  - 第 3 阶段不改 runtime.py。
- **新拒绝码**都要做齐：在 `denial_codes.py` 注册；在 `web/workbench/i18n/denials.en.js` 和 `denials.zh.js` 加 `msg.denial.<reason>` 和 `.action`；加进 `tests/web/fixtures/known-codes.json`。
- **新告警码**都要做齐：加进 `codes.py` 的 `CODES["alert"]`；在 `messages.en.js` 和 `messages.zh.js` 加 `msg.alert.<code>` 和 `.action`；加进 `known-codes.json`。
- **新历史事件或干预类型**：在 `codes.en.js` 和 `codes.zh.js` 加 `history.event.<event>` 或 `history.kind.<kind>`；新的 detail 字段加 `history.field.<key>`。
- **wiki**：改动必须在 `docs/wiki/en` 和 `docs/wiki/zh-CN` 同步。
- **系统身份**：自动恢复用 `Actor(kind="workflow", id="auto-resume")`。自动浇水的 `ActionRequest.operator` 和 `TaskRecord.operator` 都用 `"system:auto-irrigation"`。
- **绝不**：
  - 设备状态读不到时继续运行；
  - 断网后重放写入；
  - 只开一道开关就开泵；
  - 做了自动动作却不留记录；
  - 同一告警在一次开启期间通知不止一次（依靠 `AlertBook` 去重；告警只在条件消失时关闭）。
- **提交**用约定式格式，结尾加 `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`。推送和开 PR 之前先问研究者。

## Review Focus

1. **只观察的运行单**（全部通道 `ownership: device`，没有带 `seconds` 的浇水任务）：设备控制关闭时必须照常开始。见任务 1 的 `test_observe_only_sheet_starts_with_controls_disabled`。
2. **稳定窗口里时钟不可信**（主机报告未同步，或时间跳变）：不能自动恢复。见任务 6 的 `test_no_resume_while_clock_untrusted`。
3. **SSH 在一次浇水中途断开，几秒内又重连**：旧会话的预存指令把泵关了，服务器的计时继续，最后再关一次。结果应是一条更正过的 partial 任务记录，且没有触发联锁。见任务 10 的 `test_edge_cut_off_mid_run_corrects_the_task_record`。
4. **两个自动浇水同时到期**：第二个因冷却被拒，冷却过后要在准时窗口内补上，而不是记为 `not_run`。见任务 12 的 `test_second_due_irrigation_runs_after_cooldown`。
5. **自动浇水进行中服务重启**：重启后不能为同一次任务再开泵。请求 ID 由这次任务派生，`_run_once` 会找到已有的回执。见任务 12 的 `test_restart_mid_run_does_not_water_twice`。

## 文件结构

| 文件 | 职责 | 任务 |
|---|---|---|
| `src/growbridge/planning/writes.py`（新） | `needs_device_writes(sheet)`、`has_automatic_irrigation(sheet)` | 1, 8 |
| `src/growbridge/executor/engine.py` | `WriteRefusal`、`TickReport.refusals` / `written` | 2 |
| `src/growbridge/runtime_refusals.py`（新） | 执行器步骤、拒绝告警、启动检查 | 2, 3 |
| `src/growbridge/executor/freshness.py`（新） | `readings_fresh(...)`，执行器和自动恢复共用 | 6 |
| `src/growbridge/workflow/auto_resume.py`（新） | `auto_resume_reason(history)` 及常量 | 4 |
| `src/growbridge/workflow/service.py` | 控制检查、放宽 `resume_stage`、新增 `auto_resume_stage` | 1, 4 |
| `src/growbridge/workflow/recovery.py` | 放宽 `_may_exit` | 5 |
| `src/growbridge/runtime_auto.py`（新） | `AutoResume`、`auto_step(runtime)`；第 3 阶段再接上 `AutoIrrigation` | 6, 10, 12 |
| `src/growbridge/remote_ble.py` | 边缘协议 2：arm、disarm、事件 | 9 |
| `src/growbridge/control/service.py`、`service.py`（Bridge） | 开泵前预存、关泵后撤销、接收边缘事件 | 10 |
| `src/growbridge/irrigation_run.py`（新） | 从浇水路由抽出来的"跑一次并记录" | 12 |
| `src/growbridge/auto_irrigation.py`（新） | `AutoIrrigation`：到点执行和写 `not_run` | 12 |

---

## 第 0 阶段：把拆分部署代码合进 main

### Task 0: 清理并提交拆分部署代码

在工作树 `.claude/worktrees/split-deployment` 里做，分支 `feat/split-deployment`，从 `origin/main` 开出。源文件在 `/Users/chenghao/Downloads/diagri_project/diagri_main`（下文称 MAIN）。

**Files:**
- Create（从 MAIN 复制）：`src/growbridge/remote_ble.py`、`scripts/bootstrap_split.py`、`scripts/deploy_split.py`、`tests/test_split_deployment.py`、`tests/transport/test_transport_ssh.py`、`deploy/SPLIT-DEPLOYMENT.zh-CN.md`
- Modify：`src/growbridge/config.py`、`src/growbridge/transport.py`、`docs/wiki/en/Configuration-Reference.md`、`docs/wiki/zh-CN/Configuration-Reference.md`

**Interfaces:**
- Produces：
  - `Settings.ble_ssh_host`、`ble_ssh_python`、`ble_ssh_identity`、`ble_ssh_known_hosts`
  - `make_transport(settings)`：`ble_ssh_host` 非空时返回 `remote_ble.SSHTransport`
  - `deploy_split.py --pi --server --admin`（三个都必填）
  - `bootstrap_split.py --admin`（必填）

- [ ] **Step 1：搬代码。**
  - 建工作树和环境（见 Global Constraints），复制上面 6 个文件。
  - 用 `git -C MAIN diff -- src/growbridge/config.py src/growbridge/transport.py | git apply --3way` 应用代码改动。MAIN 的 `config.py` 比 main 旧，有冲突时只保留三样：`ble_ssh_*` 四个字段、"`ble_ssh_python` 必须是绝对路径"的校验、`load()` 里的路径展开。不要回退 main 的其他字段。
  - `git -C MAIN diff -- docs/wiki` 里 `ble_ssh_*` 的表格行，按 main 当前的页面手工移植（中英文都做），并更新页面上说明条目数的那句话。
- [ ] **Step 2：写失败测试**（`tests/test_split_deployment.py`）：
  - `test_deploy_requires_explicit_hosts`：缺 `--pi`、`--server` 或 `--admin` 时，`deploy_split` 的参数解析抛 `SystemExit`，代码 2。
  - `test_bootstrap_uses_the_given_admin`：传 `--admin alice` 时，创建的管理员是 `alice`。
  - `test_split_files_name_no_private_hosts`：在上面 6 个文件和两个 Configuration-Reference 页面里，正则 `10\.235\.|192\.168\.|/Users/|8d1c312afa|\bchenghao\b|\blu@` 零命中。
- [ ] **Step 3：** 运行 `.venv/bin/pytest -q tests/test_split_deployment.py`，三个新测试应失败。
- [ ] **Step 4：清理。**
  - `deploy_split.py`：去掉 `--pi`、`--server` 的默认值；新增必填的 `--admin` 并传给 bootstrap；用法说明改成 `<pi-user>@<pi-host>`、`<server-user>@<server-host>`；打印口令的那行改用 admin 参数。
  - `bootstrap_split.py`：管理员名取自必填的 `--admin`。
  - `SPLIT-DEPLOYMENT.zh-CN.md`：地址和用户名改成占位符，脚本路径改成相对仓库根目录。
- [ ] **Step 5：** `.venv/bin/pytest -q`、`node --test tests/web/*.test.mjs`、`.venv/bin/ruff check src tests scripts` 全部通过。
- [ ] **Step 6：** `shasum -a 256 src/growbridge/remote_ble.py` 必须等于 `5775502f247239ee97681aac0f0826d3c89d4dcd781365eed1c16a223b09d057`。这是服务器 `DEPLOYED_FROM.txt` 记录的值，可以证明合进去的正是生产在跑的边缘代码。
- [ ] **Step 7：** 提交 `feat: the split deployment (SSH edge radio, bootstrap and deploy scripts) with hosts and admin as parameters`。
- [ ] **Step 8：** 问研究者是否推送并开 PR。合并后，在 `feat/outage-recovery-auto-irrigation` 上执行 `git rebase origin/main`（必须在第 3 阶段开始前完成）。

---

## 第 1 阶段：设备控制关闭时不再静默

### Task 1: 运行单要写设备而设备控制关闭时，拒绝开始、恢复、交还

**Files:**
- Create：`src/growbridge/planning/writes.py`、`tests/planning/test_planning_writes.py`
- Modify：`src/growbridge/ports.py`（`ControlPort`）、`src/growbridge/control/service.py`、`src/growbridge/sim/control.py`、`src/growbridge/workflow/denials.py`、`src/growbridge/workflow/service.py`（`_check_startable`、`_check_returnable`）
- Test：`tests/workflow/test_workflow_denial_reasons.py`

**Interfaces:**
- Produces：
  - `needs_device_writes(sheet: RunSheet) -> bool`
  - `ControlPort.controls_enabled() -> bool`：`ControlService` 返回 `self.bridge.settings.controls_enabled`；`FakeControl` 有属性 `controls: bool = True`
  - `denials.controls_disabled() -> Denied`：code 和 reason 都是 `"controls_disabled"`，没有参数，沿用已注册的码和文案

- [ ] **Step 1：写失败测试。**

  `test_planning_writes.py`：
  - `test_host_timed_action_needs_writes` → True
  - `test_host_feedback_or_care_rule_needs_writes` → True
  - `test_planned_irrigation_needs_writes`（带 `seconds` 的浇水任务）→ True
  - `test_device_owned_sheet_without_tasks_needs_no_writes` → False
  - `test_pump_off_end_action_alone_needs_no_writes`（只有 `end_actions=[pump 0]`）→ False

  `test_workflow_denial_reasons.py`（设 `control.controls = False`）：
  - `test_start_refused_when_controls_disabled`：`refused(world.svc.start_stage("stage-1", world.op), "controls_disabled").reason == "controls_disabled"`
  - `test_observe_only_sheet_starts_with_controls_disabled`：只观察的运行单进入 `running`
  - `test_resume_refused_when_controls_disabled`
  - `test_handback_refused_keeps_stage_manual`：被拒后 `world.state() == "manual"`
- [ ] **Step 2：** 运行，应全部失败。
- [ ] **Step 3：实现。**
  - `needs_device_writes` 在以下任一情况下返回 True：
    - `timed_actions`、`feedback_rules` 的 `action` 或 `release`、`care_rules`、`end_actions` 中有动作落在 `host_channels()` 的通道上（泵的 level 0 结束动作除外）；
    - `manual_tasks` 中有带 `seconds` 的任务。
  - 在 `_check_startable` 的开头，以及 `_check_returnable` 的批准检查之后，调用 `_check_controls(sheet)`。
- [ ] **Step 4：** 运行，应全部通过；全套测试也要通过（现有测试的 `settings` 是 `controls_enabled=True`，`FakeControl.controls` 默认为 True）。
- [ ] **Step 5：** 提交 `feat: a stage that needs device writes does not start, resume or hand back while controls are disabled`。

### Task 2: 执行器的持续拒绝变成一条告警

**Files:**
- Create：`src/growbridge/runtime_refusals.py`、`tests/test_runtime_refusals.py`
- Modify：`src/growbridge/executor/engine.py`、`src/growbridge/runtime.py`（`tick` 里的 executor 步骤）、`src/growbridge/codes.py`、`web/workbench/i18n/messages.en.js`、`messages.zh.js`、`tests/web/fixtures/known-codes.json`
- Test：`tests/executor/test_executor_schedule.py`、`tests/e2e/test_e2e_stage_alerts.py`

**Interfaces:**
- Produces：
  - `class WriteRefusal(Model)`：`stage_id: str | None`、`channel: Channel`、`code: str`、`cause: str`
  - `TickReport.refusals: tuple[WriteRefusal, ...] = ()`
  - `TickReport.written: tuple[tuple[str | None, Channel], ...] = ()`：这一拍写入成功的阶段和通道
  - `runtime_refusals.PERSISTENT_CODES = frozenset({"controls_disabled", "storage_guard", "readback_failing", "right_invalid", "scope", "host_unregistered"})`
  - `runtime_refusals.ALERT_KIND = "write_refused"`
  - `async def execute_step(runtime: Runtime) -> TickReport`
  - `def refusal_alerts(runtime: Runtime, report: TickReport) -> None`
  - 告警码 `write_refused`，参数 `("stage_id", "channel", "code", "cause")`

- [ ] **Step 1：写失败测试。**

  执行器：
  - `test_refused_write_is_reported_with_channel_and_code`：设备控制关闭的 rig，运行单 06:00 把灯开到 50；`rig.at("06:00")` 之后，`report.refusals` 含 `WriteRefusal(channel=Channel.LIGHT, code="controls_disabled", ...)`，且 `report.written == ()`。
  - `test_storage_guard_refusal_is_structured`：沿用现有 storage guard 测试的 rig，`code == "storage_guard"`。

  `test_runtime_refusals.py`（用假的 runtime，只需 `executor`、`alert`、`resolve_alert`、`book`、`workflow`）：
  - `test_repeated_refusals_open_one_alert`：同一拒绝连续 60 拍，只有一条 `write_refused` 告警，scope 为 `("stage", id)`，`count == 60`。
  - `test_a_write_on_the_channel_closes_the_alert`：之后某一拍 `written` 含该通道，告警关闭。
  - `test_alert_stays_open_while_nothing_is_attempted`：之后某一拍既无拒绝也无写入（断网），告警仍开着。
  - `test_alert_closes_when_the_stage_leaves_running`
  - `test_transient_codes_raise_no_alert`：`not_connected`、`interlock`、`stale` 不开告警。

  e2e：
  - `test_controls_disabled_light_on_raises_write_refused_once`：设备控制关闭启动运行时，测试直接把阶段置为 running；过了 06:00 再走 120 秒，`write_refused` 恰好一条，只通知一次。
- [ ] **Step 2：** 运行，应全部失败。
- [ ] **Step 3：实现。**
  - engine：在 `_write` 中，storage guard 和回读一直失败这两处、以及 `except Denied` 处，各追加一个 `WriteRefusal`，code 分别为 `"storage_guard"`、`"readback_failing"`、`error.code`。返回 record 时追加到 `written`。字符串形式的 `denied` 保持不变。
  - `refusal_alerts`：
    - 对 code 在 `PERSISTENT_CODES` 里、且有 `stage_id` 的拒绝，调用 `runtime.alert(ALERT_KIND, f"{stage_id}:{channel}:{code}", message, "critical", ("stage", stage_id), code="write_refused", params=...)`。如果这个 key 之前没开着，写一条 `log.warning`。
    - 已经开着的 `write_refused` 告警，在 `written` 含该阶段和通道、或该阶段不在 running 时关闭。
  - runtime.py：步骤改为 `("executor", lambda: execute_step(self))`，再加一行 import。
- [ ] **Step 4：** 运行，应全部通过；`tests/test_runtime_size.py` 和 node 测试也通过。
- [ ] **Step 5：** 提交 `feat: writes the executor keeps being refused raise one alert per stage, channel and reason`。

### Task 3: 启动时检查一次

**Files:**
- Modify：`src/growbridge/runtime_refusals.py`、`src/growbridge/runtime.py`（`start` 末尾加一行）
- Test：`tests/e2e/test_e2e_stage_alerts.py`

**Interfaces:**
- Consumes：任务 1 的 `needs_device_writes`，任务 2 的 `ALERT_KIND`。
- Produces：`def check_on_start(runtime: Runtime) -> None`。检查处于 `recovery_check`、`prior_state` 为 running、paused 或 manual、且运行单需要写设备的阶段：
  - 设备控制关闭时，开 `write_refused` 告警，key 为 `f"{stage_id}:startup:controls_disabled"`，channel 参数为 `"*"`；
  - 设备控制打开时，关闭这个 key。

- [ ] **Step 1：写失败测试。**
  - `test_restart_with_controls_disabled_alerts_before_any_action_is_due`：阶段在 running；以设备控制关闭重启；一拍之后，`runtime.book.open()` 里有一条 key 以 `:startup:controls_disabled` 结尾的告警。
  - `test_restart_with_controls_enabled_closes_the_startup_alert`
- [ ] **Step 2：** 运行，应失败。
- [ ] **Step 3：** 实现 `check_on_start`，在 `Runtime.start` 里 `await self.workflow.on_restart()` 之后调用。
- [ ] **Step 4：** 运行，应通过；`tests/test_runtime_size.py` 也通过。
- [ ] **Step 5：** 提交 `feat: a restart with controls disabled alerts at once for a stage that needs writes`。

---

## 第 2 阶段：断网与重启后自动恢复

### Task 4: 能自动恢复的暂停，手动和自动"恢复"都改回差异并记录

**Files:**
- Create：`src/growbridge/workflow/auto_resume.py`、`tests/workflow/test_workflow_auto_resume.py`
- Modify：`src/growbridge/workflow/service.py`（`resume_stage`、新方法 `auto_resume_stage`、让 `_intervention` 允许没有操作员）、`src/growbridge/workflow/denials.py`、`denial_codes.py`、i18n 的 `denials.*.js` 和 `codes.*.js`、`known-codes.json`
- Test：`tests/workflow/test_workflow_stage.py`（现有的 device_differs 测试要改用 `external_change` 暂停）

**Interfaces:**
- Produces：
  - `AUTO_EVENTS = frozenset({"disconnect_affects", "readings_stale"})`
  - `def auto_resume_reason(history: Sequence[Mapping[str, Any]]) -> str | None`：输入是 `store.history` 的行（键为 `at/from/to/event/detail`，按时间排序）。取最近一次进入 `paused` 的那一行：
    - 事件在 `AUTO_EVENTS` 里：返回该事件；
    - 事件是 `recovery_exit`：找它之前最近一条 `event == "restart"` 的行。`from == "running"` 时返回 `"restart"`；`from == "paused"` 时，对 restart 之前的历史递归判断；
    - 其他情况：返回 None。
  - `WorkflowService.auto_resume_stage(stage_id: str, window_seconds: float) -> StageRuntime`：
    - 不要求操作员身份；
    - 阶段必须是 `paused`，且 `auto_resume_reason` 不为 None，否则抛 `denials.not_auto_resumable(stage_id)`（code `"state"`、reason `not_auto_resumable`，需要新注册）；
    - 其他检查与 `resume_stage` 相同（`_check_returnable`，含设备控制检查）；
    - 事件为 `"auto_resume"`，detail 为 `{"by": "auto-resume", "reason", "window_seconds", "gap_seconds", "differences"}`。`gap_seconds` 取暂停那一行 detail 里的 seconds，没有就省略。
  - 干预记录：
    - 手动恢复有差异时，类型 `"realigned"`，`operator=actor.id`；
    - 自动恢复有差异时，类型 `"outage_realign"`，`operator=None`。
  - i18n：`history.event.auto_resume`、`history.kind.realigned`、`history.kind.outage_realign`、`history.field.window_seconds`、`history.field.gap_seconds`、`history.reason.restart`、`msg.denial.not_auto_resumable`（及 `.action`）。

- [ ] **Step 1：写失败测试**（`test_workflow_auto_resume.py`）。

  纯函数：
  - `test_reason_for_disconnect_pause`
  - `test_reason_for_readings_stale_pause`
  - `test_reason_none_for_operator_pause`
  - `test_reason_none_for_external_change`
  - `test_reason_restart_from_running`
  - `test_reason_restart_from_disconnect_pause`
  - `test_reason_none_for_restart_from_external_change_pause`
  - `test_reason_none_after_max_wait_expired`（最近一次进入 paused 的事件是 `max_wait_expired`）

  服务：
  - `test_resume_realigns_after_disconnect_pause`：`control.diffs` 非空时恢复到 running；历史 detail 有 differences；有一条 `realigned` 干预，记在操作员名下。
  - `test_resume_still_refuses_after_external_change`：拒绝，reason 为 `device_differs_from_run_sheet`。
  - `test_auto_resume_records_system_intervention`：干预类型 `outage_realign`，`operator is None`，事件为 `auto_resume`。
  - `test_auto_resume_refused_for_operator_pause`
  - `test_auto_resume_refused_when_taken_over`
  - `test_auto_resume_refused_when_controls_disabled`
- [ ] **Step 2：** 运行，应失败。
- [ ] **Step 3：** 实现。`resume_stage` 和 `auto_resume_stage` 共用一个私有的 `_resume(stage, by: Actor | None, event: str, extra_detail)`。只有当 `auto_resume_reason` 为 None 时，存在差异才拒绝。
- [ ] **Step 4：** 运行，应通过；全套测试和 node 测试也通过。
- [ ] **Step 5：** 提交 `feat: resume after an outage or restart puts DiAGRI channels back and records it; the workflow can resume such a stage itself`。

### Task 5: 重启后的恢复检查不再要求设备与运行单一致

**Files:**
- Modify：`src/growbridge/workflow/recovery.py`（`_may_exit`）
- Test：`tests/workflow/test_workflow_recovery.py`

**Interfaces:**
- Consumes：任务 4 的 `auto_resume_reason`。
- 规则：当 `prior_state` 为 RUNNING，或者为 PAUSED 且 `auto_resume_reason(restart 之前的历史)` 不为 None 时，只要以下都成立就可以退出，不再看差异的内容：
  - 传输已停；
  - 没有联锁；
  - `reconcile_unsettled()` 为空；
  - `control.differences(...)` 不抛异常（即状态可读）。

  其他 `prior_state` 仍按原规则。

- [ ] **Step 1：写失败测试。**
  - 把现有参数化测试 `test_stage_recovery_check_stays_while_a_condition_fails` 里 `"differences"` 那一项，移到新测试 `test_running_stage_leaves_recovery_check_despite_differences`：结果为 `paused`，事件 `recovery_exit`。
  - `test_unreadable_state_keeps_recovery_check`（设置 `control.differences_error`）：仍是 `recovery_check`。
  - `test_paused_by_external_change_still_needs_a_match`：有差异时仍是 `recovery_check`。
  - `test_paused_by_disconnect_leaves_despite_differences`：结果为 `paused`。
  - `test_restore_from_backup_still_goes_to_review`（恢复编号变了）：结果为 `pending_review`。
- [ ] **Step 2：** 运行，应失败。
- [ ] **Step 3：** 实现。
- [ ] **Step 4：** 运行，应通过。
- [ ] **Step 5：** 提交 `feat: a restart no longer holds a stage in the recovery check only because DiAGRI channels differ`。

### Task 6: 稳定窗口后自动恢复

**Files:**
- Create：`src/growbridge/executor/freshness.py`、`src/growbridge/runtime_auto.py`、`tests/test_runtime_auto_resume.py`、`tests/e2e/test_e2e_auto_resume.py`
- Modify：`src/growbridge/executor/engine.py`（`_readings_stale` 改用 `readings_fresh`）、`src/growbridge/runtime.py`（1 行 import，1 行步骤 `("auto", lambda: auto_step(self))`，放在 `("recovery", ...)` 之后）、`codes.py`、`messages.*.js`、`known-codes.json`

**Interfaces:**
- Consumes：任务 4 的 `auto_resume_reason`、`auto_resume_stage`。
- Produces：
  - `def readings_fresh(readings: Sequence[Reading], mono: float, limit: float) -> bool`
  - `AUTO_CHECK_SECONDS = 30.0`
  - `class AutoResume`：`__init__(self, workflow: WorkflowService, control: ControlPort, clock: Clock, alert: AlertHook, resolve: Callable[[str, str, Scope | None], bool])`；`async def step(self) -> None`
  - `async def auto_step(runtime: Runtime) -> None`。运行时持有一个 `AutoResume` 实例，挂在 `runtime_auto` 模块级缓存还是 runtime 属性上，由实现决定，但不得给 runtime.py 增加额外的行。
  - 告警码：
    - `auto_resume_pending`：info，参数 `stage_id, reason, window_seconds`
    - `auto_resumed`：info，参数 `stage_id, reason, gap_seconds, channels`
    - `auto_resume_expired`：critical，参数 `stage_id, condition`
- 规则：
  - 用单调时钟计时，最多每 `AUTO_CHECK_SECONDS` 检查一次。
  - 条件（全部满足才算通过）：
    - `control.connected()`
    - `readings_fresh(control.readings(), mono, sheet.sampling.max_gap_seconds)`
    - `await control.differences(sheet.expected_levels(now))` 不抛异常
    - `await control.reconcile_unsettled()` 为空
    - `not control.interlocked()`
    - `control.controls_enabled()`
    - `clock.synced`
    - `now - stage.paused_at < sheet.max_wait_seconds`
  - 第一次全部满足时记下单调时间；之后任一条不满足，就清空计时，并把这条记为"最近失败条件"。
  - 连续满足达到 `sheet.sampling.interval_seconds` 时，调用 `auto_resume_stage`。若它抛 `Denied`，视为不满足。
  - 告警：
    - 看到一个可自动恢复的暂停时，开 `auto_resume_pending`；
    - 恢复后关掉它，开 `auto_resumed`；
    - 最近一次进入 paused 的事件变成 `max_wait_expired` 时，开 `auto_resume_expired`，condition 填最近失败条件。

- [ ] **Step 1：写失败测试。**

  `test_runtime_auto_resume.py`（FakeControl + FakeClock）：
  - `test_resumes_after_one_stable_window`：窗口 300 秒；290 秒时仍是 paused，330 秒时变为 running。
  - `test_flapping_link_restarts_the_window`：重现 12-01 的序列（恢复 2 分钟、断 9 分钟、再恢复）。第一次恢复后不会 resume，最后一次恢复后满 300 秒才 resume。
  - `test_no_resume_while_state_unreadable`
  - `test_no_resume_with_unsettled_actions`
  - `test_no_resume_while_interlocked`
  - `test_no_resume_while_clock_untrusted`（Review Focus 2）
  - `test_no_resume_after_takeover`
  - `test_expiry_raises_auto_resume_expired_with_the_failing_condition`
  - `test_device_read_at_most_every_30_seconds`：120 秒内 `differences` 最多被调用 5 次。

  e2e：
  - `test_outage_then_flap_then_auto_resume`：重现 12-01。阶段 running；断链 205 分钟；恢复 2 分钟；再断 9 分钟；恢复，稳定 300 秒后回到 running。历史里是 `disconnect_affects`，之后是 `auto_resume`；有差异时有一条 `outage_realign` 干预。
  - `test_restart_then_auto_resume`：running 时重启，经过 `recovery_check`、`paused`（`recovery_exit`），稳定窗口后回到 running。
- [ ] **Step 2：** 运行，应失败。
- [ ] **Step 3：** 实现 `readings_fresh`（engine 改用它，行为不变）、`AutoResume`、`auto_step`；runtime.py 加两行。
- [ ] **Step 4：** 运行，应全部通过；`tests/test_runtime_size.py` 通过（不超过 800 行）。
- [ ] **Step 5：** 提交 `feat: a stage paused by an outage, stale readings or a restart resumes by itself after a stable window`。

### Task 7: 第 1、2 阶段的文档

**Files**（`docs/wiki/{en,zh-CN}/` 下）：
- `Workflow-and-State-Machines.md`：paused→running 的 `auto_resume`；`recovery_check` 的退出条件。
- `Troubleshooting-Runbook.md`：断网、重启、设备控制关闭三节。
- `Denial-Codes-and-Events.md`：`not_auto_resumable`、`write_refused`、三个 auto_resume 告警。
- `Design-Decisions.md`：在决定 11 的"后果"里补一句——改回由系统完成，状态读不到时仍然停下。
- `Configuration-Reference.md`：`controls_enabled` 那一行写明关闭时会发生的拒绝。

- [ ] **Step 1：** 按上面修改，中英文同步。
- [ ] **Step 2：** `.venv/bin/zensical build` 无警告（如果仓库有文档构建测试，也运行它）。
- [ ] **Step 3：** 提交 `docs: refusals while controls are disabled, and automatic resume after outages and restarts`。

---

## 第 3 阶段：自动浇水（在第 0 阶段合并、本分支 rebase 之后）

### Task 8: 两道开关

**Files:**
- Modify：
  - `src/growbridge/config.py`：`auto_irrigation: bool = False` 紧跟在 `controls_enabled` 后面；`initialize()` 的模板加 `auto_irrigation = false`
  - `src/growbridge/archive/models.py`：`ManualTask.automatic`
  - `src/growbridge/planning/manual_tasks.py`：`Occurrence.automatic`
  - `src/growbridge/planning/writes.py`
  - `src/growbridge/ports.py`、`control/service.py`、`sim/control.py`
  - `workflow/service.py`、`workflow/denials.py`
  - `planning/validate.py`：`_manual_hint` 增加 variant `"automatic_irrigation"`
  - i18n、`denial_codes.py`、`known-codes.json`
- Test：`tests/planning/test_planning_manual_tasks.py`、`tests/test_config.py`（或现有的配置测试文件）、`tests/workflow/test_workflow_denial_reasons.py`

**Interfaces:**
- Produces：
  - `ManualTask.automatic: bool = False`：只允许在 `kind == "irrigation"` 且 `seconds` 不为 None 的任务上设置；为 False 时序列化省略它，保证旧的运行单摘要不变（和 `seconds` 的做法相同）
  - `has_automatic_irrigation(sheet) -> bool`
  - `ControlPort.auto_irrigation_enabled() -> bool`（`FakeControl.auto_irrigation: bool = False`）
  - `denials.auto_irrigation_disabled() -> Denied`（code 和 reason 都是 `auto_irrigation_disabled`）。运行单有自动浇水而本机开关关闭时，在 `_check_startable` 和 `_check_returnable` 中抛出。

- [ ] **Step 1：写失败测试：**
  - `test_automatic_only_on_planned_irrigation`：在 measurement 任务上设 automatic，抛 ValidationError
  - `test_sheet_digest_unchanged_without_automatic`：同一运行单改动前后的摘要相同
  - `test_occurrence_carries_automatic`
  - `test_start_refused_when_auto_irrigation_disabled`
  - `test_start_allowed_with_both_switches`
  - `test_settings_default_auto_irrigation_false`
- [ ] **Step 2–4：** 先确认失败，再实现，再确认通过。
- [ ] **Step 5：** 提交 `feat: automatic irrigation needs both the local switch and the run sheet task`。

### Task 9: 边缘协议 2——预存关泵指令，会话结束时发出，下次连接时回报

**Files:**
- Modify：`src/growbridge/remote_ble.py`、`src/growbridge/ports.py`（`WriteTransport`）、`src/growbridge/transport.py`（本地传输的空实现）、`src/growbridge/sim/device.py`
- Test：`tests/transport/test_transport_ssh.py`

**Interfaces:**
- Produces：
  - `EDGE_PROTOCOL = 2`；`connect` 的回复增加 `"protocol": 2` 和 `"fired": [事件...]`
  - 新操作 `arm {command, request_id}`、`disarm`、`ack {count}`，只在 `protocol >= 2` 时发送
  - 事件存在 `data_dir / "edge-guard.jsonl"`，每行 `{"at": 墙钟秒, "request_id", "sent": bool, "error": str | null}`；`ack` 删除前 count 条
  - `edge_session` 的 `finally`：如果有预存指令，先 `transport.send(command)`，再写事件，最后 `close()`
  - `WriteTransport` 增加：
    - `guard_required: bool`：SSH 为 True，本地和模拟传输为 False
    - `async arm(command: str, request_id: str) -> bool`
    - `async disarm() -> bool`
    - `edge_events: tuple[dict, ...]`
    - `async ack_events() -> None`

    本地传输的 `arm` 和 `disarm` 直接返回 True。
  - `SSHTransport.protocol: int`：回复里没有该字段时为 1；`protocol < 2` 时 `arm` 返回 False，且不发送任何操作。

- [ ] **Step 1：写失败测试**（沿用该文件里的 `Radio`、`Pipe`、`Process` 假件）：
  - `test_armed_command_is_sent_when_the_session_ends`：arm 之后 EOF，`Radio` 最后收到的是预存指令；`edge-guard.jsonl` 有一行 `sent: true`
  - `test_disarmed_session_sends_nothing_on_end`
  - `test_idle_timeout_also_fires_the_armed_command`
  - `test_fired_events_are_reported_on_next_connect_and_cleared_by_ack`
  - `test_old_edge_without_protocol_is_never_sent_arm`：回复里没有 `protocol`，`arm()` 返回 False；假边缘没收到 `arm` 操作，会话仍然连着
  - `test_local_transports_need_no_guard`
- [ ] **Step 2–4：** 先确认失败，再实现，再确认通过。
- [ ] **Step 5：** 提交 `feat: the edge sends a pre-stored pump-off when it loses the server, and reports it on the next session`。

### Task 10: 控制服务开泵前预存、关泵后撤销、接收边缘事件

**Files:**
- Modify：
  - `src/growbridge/service.py`（Bridge）：
    - `async arm_pump_off(request_id: str) -> bool`：用和 `DeviceIO` 相同的参数，构造泵 0 的完整 `setConfigField` 指令，但不发送
    - `async disarm_pump_off() -> bool`
    - `edge_events()`
  - `src/growbridge/control/service.py`：`irrigate`、`_run_cycle`，以及在 `startup` 和重连时接收边缘事件
  - `control/refusals.py`、`denial_codes.py`、i18n、`known-codes.json`
- Test：`tests/control/test_control_edge_guard.py`（新）

**Interfaces:**
- Consumes：任务 9 中 `WriteTransport` 的新成员。
- Produces：
  - `refusals.edge_guard_unavailable() -> Denied`：code `"edge_guard"`，reason `edge_guard_unavailable`
  - 控制事件类型 `"edge_pump_off"`，detail 为 `{request_id, at, sent, error}`
  - `ControlService` 的新回调参数 `on_edge_pump_off: Callable[[dict], None] | None`。由运行时接到工作流：
    - 对仍在运行的阶段，`record_intervention(stage_id, "edge_pump_off", detail)`；
    - 按 request_id 追加一条更正后的 `partial` 任务记录（`ended_early_code="edge_pump_off"`，`done_at` 和 `ran_seconds` 按边缘的时间计算）。

    这段接线放在 `runtime_auto.py`，不改 runtime.py。
- 规则：
  - `irrigate` 中，在 `_check_cooldown` 之后、`rights.intent` 之前：如果 `transport.guard_required` 为真且 `arm_pump_off` 失败，就抛 `edge_guard_unavailable`；不写意图，不开泵。
  - `_run_cycle` 的 `finally` 中，关泵确认之后再撤销预存；关泵未确认时保持预存。

- [ ] **Step 1：写失败测试：**
  - `test_pump_refused_when_guard_cannot_be_armed`：没有写入，也没有意图记录
  - `test_guard_armed_before_on_and_disarmed_after_confirmed_off`：调用顺序为 arm → 泵 1 → 泵 0 → disarm
  - `test_unconfirmed_off_keeps_the_guard_armed`
  - `test_local_transport_runs_without_arming`
  - `test_edge_event_becomes_control_event_and_hook_call`
  - `test_edge_cut_off_mid_run_corrects_the_task_record`（Review Focus 3）：最新的任务记录是 partial，`ended_early_code == "edge_pump_off"`，联锁没有设置
- [ ] **Step 2–4：** 先确认失败，再实现，再确认通过。
- [ ] **Step 5：** 提交 `feat: every pump run is guarded by the edge; a run that cannot be guarded does not start`。

### Task 11: 任务记录的新结果 `not_run`

**Files:**
- Modify：
  - `src/growbridge/archive/models.py`：`TaskRecord.outcome` 增加 `"not_run"`；新字段 `not_run_reason: str | None = None`。校验：`not_run` 时 `done_at is None`、`ended_early is None`、`not_run_reason` 非空；其他结果时 `not_run_reason` 为 None。
  - `src/growbridge/planning/manual_tasks.py`：`Status` 增加 `"not_run"`；`status()` 返回它；`missed()` 把它计入。
  - `observer/stage_checks.py`、`agents/handlers_report.py`、`agents/handlers_researcher.py`、`archive/snapshot.py`
  - 数据导出中引用任务记录 outcome 的地方（`src/growbridge/dataset/` 下）
  - `web/workbench/pages/stage-tasks.js`、i18n
- Test：`tests/planning/test_planning_manual_tasks.py`，以及导出和快照的现有测试文件

**Interfaces:**
- Produces：`TaskRecord(outcome="not_run", not_run_reason=<条件名>, operator="system:auto-irrigation")`。之后人写的记录按"最后一条生效"的规则覆盖它。

- [ ] **Step 1：写失败测试：**
  - `test_not_run_needs_a_reason_and_no_done_at`
  - `test_not_run_counts_as_missed`
  - `test_a_later_human_record_overrides_not_run`
  - `test_not_run_appears_in_the_dataset_export`
  - 页面的 node 测试：`stage-tasks` 显示"未执行"及原因
- [ ] **Step 2–4：** 先确认失败，再实现，再确认通过。
- [ ] **Step 5：** 提交 `feat: a task record can say a system run did not happen, and why`。

### Task 12: 到点自动浇水

**Files:**
- Create：`src/growbridge/irrigation_run.py`、`src/growbridge/auto_irrigation.py`、`tests/test_auto_irrigation.py`、`tests/e2e/test_e2e_auto_irrigation.py`
- Modify：
  - `src/growbridge/workbench/manual_tasks.py`：路由改用 `irrigation_run`，行为不变
  - `src/growbridge/runtime_auto.py`：`auto_step` 也运行 `AutoIrrigation.step()`
  - `codes.py`、`messages.*.js`、`known-codes.json`

**Interfaces:**
- Consumes：任务 8 的开关，任务 10 的关泵保护，任务 11 的 `not_run`。
- Produces：
  - `irrigation_run.run_planned_irrigation(control: ControlPort, archive: Archive, stage: StageRuntime, item: Occurrence, operator: str, now: float, note: str = "") -> TaskRecord`：把路由里 `planned_request_id`、`_run_once`、`_ran`、`_record` 的组合移到这里，路由和自动执行共用
  - `class AutoIrrigation`：`__init__(self, workflow, control, archive, clock, alert, settings)`；`async def step(self) -> None`
  - 告警码 `auto_irrigation_missed`：critical，参数 `stage_id, task_id, due_at, condition`
- 规则：
  - 只在阶段为 running、`settings.auto_irrigation` 为真时运行。
  - 处理的发生项：标了 `automatic`，`due_at <= now <= due_at + ON_TIME_SECONDS`，且还没有带 `irrigation_request_id` 的记录。
  - 前提：`control.connected()`、读数新鲜、设备状态可读。满足时调用 `run_planned_irrigation(..., operator="system:auto-irrigation")`。
  - `Denied` 中的 `cooldown` 和 `irrigation_running` 视为暂时性的，下一次再试。
  - 超过 `due_at + ON_TIME_SECONDS` 仍未运行：写一条 `not_run` 记录（原因为最近失败条件），并开 `auto_irrigation_missed` 告警。
  - 设备状态最多每 `AUTO_CHECK_SECONDS` 读一次。

- [ ] **Step 1：写失败测试：**
  - `test_due_automatic_irrigation_runs_once`：泵写入为 [1, 0]，记录为 done，`operator == "system:auto-irrigation"`；下一次 step 不再开泵
  - `test_manual_irrigation_task_is_not_run_automatically`
  - `test_switch_off_never_runs`
  - `test_link_down_through_the_window_writes_not_run_and_alerts`
  - `test_second_due_irrigation_runs_after_cooldown`（Review Focus 4）
  - `test_restart_mid_run_does_not_water_twice`（Review Focus 5）
  - `test_watchdog_stays_quiet_during_an_automatic_run`
  - 路由的现有测试（`tests/workbench/test_workbench_manual_tasks.py`）不改，全部通过
  - e2e `test_automatic_irrigation_at_0800`：两道开关都打开，08:00 自动浇 30 秒，任务记录为 done
- [ ] **Step 2–4：** 先确认失败，再实现，再确认通过；`tests/test_runtime_size.py` 通过（runtime.py 没有改动）。
- [ ] **Step 5：** 提交 `feat: a planned irrigation marked automatic runs at its time when both switches are on`。

### Task 13: 第 3 阶段的文档

**Files：**
- `docs/wiki/{en,zh-CN}/Design-Decisions.md`：修订决定 12。标题和"决定"改写为：两道开关都打开时，系统可以在计划时间开泵；关泵由服务器计时加边缘断线关泵保障。"后果"写明：不覆盖 Pi 到 AC5 的蓝牙中断，也不覆盖 Pi 崩溃。
- `Control-and-Safety-Model.md`、`Manual-Takeover-and-Irrigation.md`、`Configuration-Reference.md`（`auto_irrigation`）、`Overview.md`、`FAQ.md`
- `Denial-Codes-and-Events.md`：`edge_guard_unavailable`、`auto_irrigation_disabled`、`auto_irrigation_missed`、`edge_pump_off`
- `deploy/SPLIT-DEPLOYMENT.zh-CN.md`：升级顺序是先 Pi 后服务器，以及如何确认边缘的回复含 `protocol: 2`
- `src/growbridge/archive/models.py` 中 `ManualTask` 的文档字符串，以及 `executor/watchdog.py` 开头的说明：改写其中"没有自动路径会开泵"的句子

- [ ] **Step 1：** 修改，中英文同步。
- [ ] **Step 2：** 文档构建无警告；`grep -rn "no automatic path starts the pump\|Nothing automatic starts the pump" docs src` 零命中。
- [ ] **Step 3：** 提交 `docs: automatic irrigation, the edge guard, and the revised design decision 12`。

---

## 部署（每一步都先问研究者）

1. **第 0 阶段合并后**：服务器的 overlay 和 main 对齐。更新 `DEPLOYED_FROM.txt`，不再记录 overlay。
2. **第 1、2 阶段合并后**：只更新服务器，Pi 不变。做法和 `~/diagri-code-backups/deploy-*.sh` 一样：核对清单、备份、切换、重启、检查 HTTP 和 BLE、失败就回滚。重启后确认：运行中的阶段依次经过 `recovery_check`、`paused`，稳定窗口过后自动回到 running。
3. **第 3 阶段合并后**：**先更新 Pi**（`~/diagri-edge`，确认 `connect` 的回复含 `protocol: 2`），**再更新服务器**。`auto_irrigation` 保持 false，直到研究者给水箱加了水并确认浇水时长。
