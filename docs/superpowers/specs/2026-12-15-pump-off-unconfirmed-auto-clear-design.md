# 水泵关闭未确认后的恢复核对自动结束（设计）

**日期：** 2026-12-15 · **状态：** 团队设计（T-0108） · **分支：** `feat/pump-off-auto-clear`（从 `origin/main` 851569f 开）

## 为什么

浇水中途链路断了，服务器没能确认水泵已关，控制服务就设下互锁（`interlock`），执行器再报
`PUMP_OFF_UNCONFIRMED`，在线的阶段进入 `recovery_check`（事件 `pump_off_unconfirmed`）。今天
这样的阶段只有在设备与运行单完全一致时才自动离开核对，而且离开后停在 `paused`，暂停原因记为
`recovery_check`，不属于可自动恢复的暂停，于是一定要等人来恢复。链路断开时 SSH 边缘机（Pi）会
自己发出事先存好的关泵命令，重连后上报；重连后互锁路径也会再关一次泵并读回确认。两样证据都在时，
水泵已关是有凭据的。已定的方向是：这两样证据齐了，阶段就自己走出核对、按已有的自动恢复规则回到
运行；缺一样就照旧等人。

## 用户和设备看到的变化

**自动结束的条件。** 一个 `recovery_check` 阶段，只有在下面全部成立时才按本设计自动结束；
任何一条不成立或读不出来，都按“未确认”处理，阶段照旧等待（失败即关闭）：

1. 这次核对的起因是 `pump_off_unconfirmed`：用 `recovery_entry_event` 沿着连续的
   `recovery_check` 进入行往回找到的第一行事件是它（中途重启串在后面也算）。记该行时间为 `T_entry`。
2. 没有记录现场核对（`onsite_checked` 为假；有现场核对的走原来的路径）。
3. 互锁现在已解除，且解除凭的是重连后的读回：控制事件里有一条 `pump_off`，`confirmed` 为真、
   触发为 `interlock`，时间不早于 `T_entry`。
4. 边缘机报告了这次运行的关泵：
   - “这次运行”= 设下本轮互锁的那条控制事件 `interlock`（`T_entry` 之前最近的一条）所指的
     `request_id`；若它指向的是一条互锁关泵记录（`pumpoff-…`），沿 `supersedes` 往回找，直到
     一条 `planned_level` 为 1 的水泵运行（最多 50 步）。找不到、链里有读不出的记录，都算无证据。
   - 报告是控制事件 `edge_pump_off`，`request_id` 等于这次运行，`sent` 恰为 `True`，
     `after_confirmed_off` 不为真，服务器收到时间 `received_at` 不早于那条 `interlock` 事件、
     不晚于现在。边缘机自己的时钟（`at`）只记录，不参与判断。
   - 同一运行有多条报告时，以最后收到的一条为准。
   - `sent` 为 `False`（边缘机发了但失败）、`None`（日志行读不出）、字段缺失或类型不对、
     报告属于别的运行或更早的运行（过期）、根本没有报告（例如单机蓝牙传输没有边缘守护）：
     一律不算确认，阶段继续等待。
5. 原有的出口条件仍全部要成立：旧写入通道确认已停、互锁已关、读回后没有未决动作、
   恢复编号没变；原先是 `running` 或 `paused` 的，设备状态必须读得出（读不出 = 继续等）。

**接下来怎样。** 条件成立时，与重启引起的核对同样对待设备差异：
- 原先 `running`：离开核对到 `paused`，即使设备与运行单不同（差异交给恢复路径放回）。
  这次暂停的自动恢复原因记为新原因 `pump_off_cleared`。
- 原先 `paused`：离开到 `paused`，是否自动恢复看它之前那次暂停（与重启相同的“回看”规则）：
  停电、读数过期等引起的照旧自动恢复；操作员自己的暂停、外部改动等不自动恢复，且设备有差异时
  不离开核对（与今天一致）。
- 原先 `manual`：照旧回到 `manual` 并发新的人工权限，不自动交还。
- 恢复编号变了：照旧回 `pending_review`，审批作废，本设计不管。

之后完全走已有的自动恢复（`runtime_auto.py`）：链路、读数新鲜、互锁、设备控制开关、
时钟可信、无未决动作、最长等待，稳定窗口等于运行单的 `sampling.interval_seconds`，任何条件
失败窗口重来；`auto_resume_stage` 再跑一遍所有恢复检查，放回 DiAGRI 自己的通道，记一条
`outage_realign` 干预，历史事件 `auto_resume`，`reason` = `pump_off_cleared`。

**只有读回、没有边缘报告的情形不变：** 设备一致时照旧离开到 `paused` 并等人恢复（原因
`recovery_check`），不一致时留在核对里等现场核对。

**记录。**
- 离开核对的历史行事件仍是 `recovery_exit`，`detail` 新增：
  `clearance`：`edge_confirmed`（本设计的自动结束）或 `readback_only`（起因是
  `pump_off_unconfirmed`、互锁靠读回解除但没有合格的边缘报告）；以及证据
  `pump_off_request_id`、`pump_off_at`、`run_request_id`、`edge_received_at`、`edge_off_at`
  （后两项只在 `edge_confirmed` 时有）。现场核对的出口不加这些字段。
- 告警：核对期间的 `stage_waiting`（critical）在离开核对时照旧关闭；自动恢复的暂停照旧报
  `auto_resume_pending`，恢复后 `auto_resumed`，超时 `auto_resume_expired`。没有新告警种类。
- 动作记录：不新增。重连后的互锁关泵本来就记在账本里（系统权限 0，`supersedes` 指向原运行），
  解除互锁时原来的未决水泵动作照旧被结清。`edge_pump_off` 干预和任务记录改为 `partial` 的更正
  照旧由 `EdgePumpOffs` 写（记录如实写出水实际流了多久）。
- 工作台历史页把 `recovery_exit` 的文案从“现场核对已完成”改为按 `clearance` 区分：
  现场核对 / 水泵已确认关闭（读回 + 边缘机报告），自动离开 / 仅读回，自动离开；并加
  `history.reason.pump_off_cleared` 文案。

**绝不改变的：** 互锁本身（何时设、写入一律拒绝、启动和恢复被拒）、边缘机的关泵守护与上报、
关泵写入与重试、读回规则、所有拒绝（`interlock`、`edge_guard` 等）、现场核对路径、
冷却时间与水泵时长上限、自动浇水的条件。没有任何模型角色参与判断或触发，整个判断只在运行时
每个 tick 的恢复核对里，由控制服务账本中的事实决定。

## 预计改动的文件（开发者认领）

- `src/growbridge/control/ledger.py`：按种类读出带时间的控制事件（现在 `events` 只给 detail）。
- `src/growbridge/control/service.py`：`pump_off` 的 `pump_off` 控制事件 detail 加
  `request_id`（只增字段）；新只读方法 `pump_off_clearance(since: float)`，按上面的条件 3、4
  返回证据（冻结 dataclass）或 `None`；任何异常或读不出都返回 `None`。
- `src/growbridge/ports.py`：`ControlPort` 加该方法和证据类型。
- `src/growbridge/sim/control.py`：模拟器实现该方法，并能注入边缘报告和互锁事件供测试用。
- `src/growbridge/workflow/recovery.py`：`_may_exit` / `_auto_resumable` 认可 `edge_confirmed`
  的核对；`_exit_plan` 把 `clearance` 与证据写进 `recovery_exit` 的 detail。
- `src/growbridge/workflow/auto_resume.py`：`_pause_origin` 对起因为 `pump_off_unconfirmed`、
  出口 `clearance` 为 `edge_confirmed` 的核对，原先 `running` 返回 `pump_off_cleared`，
  原先 `paused` 回看之前的暂停；`pump_off_cleared` 计为可自动恢复的原因。
- `src/growbridge/edge_pump_off.py`、`src/growbridge/irrigation_run.py`：预计不改；若开发者发现
  需要（例如共用“报告属于哪次运行”的判断），只可抽出共用函数，不改它们的行为。
- `src/growbridge/runtime_auto.py`：只改模块说明（原因多了一种）。
- 文案：`src/growbridge/web/workbench/i18n/codes.en.js`、`codes.zh.js`（`history.event.recovery_exit`
  按 `clearance` 分开、`history.reason.pump_off_cleared`、新 detail 字段名）；若历史页渲染逻辑
  需要按 `clearance` 选文案，再认领对应的 `src/growbridge/web/workbench/` 文件。
- 测试：`tests/workflow/test_workflow_recovery.py`、`tests/workflow/test_workflow_auto_resume.py`、
  `tests/control/test_control_edge_guard.py`（或新文件 `tests/control/test_control_pump_off_clearance.py`）、
  `tests/test_runtime_auto_resume.py`、`tests/e2e/test_e2e_auto_resume.py`。
- Wiki（en 与 zh-CN 同一提交）：`Workflow-and-State-Machines.md`（自动恢复原因一节、出口条件一节、
  状态图与转移表）、`Control-and-Safety-Model.md`（互锁一节：阶段如何离开核对）、
  `Troubleshooting-Runbook.md`（水泵关闭未确认一节、`recovery_exit` 说明）、
  `Status-and-Known-Limitations.md`（恢复一行和测试链接）、`Denial-Codes-and-Events.md`
  （`auto_resume_pending` / `auto_resumed` 的原因若有列举则补上）。

## 测试计划（先写测试，跑在模拟器上）

控制层（真实 `ControlService` + 测试里已有的假 SSH 传输/假 bridge）：
1. 运行中断链 → 互锁 → 重连后读回确认 + 边缘报告 `sent=True`：`pump_off_clearance` 返回证据，
   各字段正确；经 `pumpoff-…` 的 `supersedes` 链也能找到原运行。
2. 返回 `None` 的情形，各一条：无报告；`sent=False`；`sent=None`；`after_confirmed_off`；
   报告属于另一次运行；报告属于更早一轮互锁（`received_at` 早于本轮 `interlock` 事件）；
   `received_at` 晚于现在；互锁仍设着；`pump_off` 确认早于 `since`；`supersedes` 链断。

工作流层（`SimControl`）：
3. 原先 `running`、起因 `pump_off_unconfirmed`、有证据、设备有差异：离开到 `paused`，
   `recovery_exit` detail 为 `edge_confirmed` 并带证据，`auto_resume_reason_for` = `pump_off_cleared`。
4. 同上但无证据（逐一覆盖缺报告、`sent` 非真）：设备有差异时留在 `recovery_check`；
   设备一致时离开到 `paused`，`clearance` = `readback_only`，`auto_resume_reason_for` 为 `None`。
5. 原先 `paused`：之前是 `disconnect_affects` → 自动恢复原因回看到它；之前是操作员暂停 →
   不自动恢复，有差异时不离开。
6. 原先 `manual`：回到 `manual`，不自动恢复。
7. 起因 `pump_off_unconfirmed` 后又重启（串联进入行）：仍按本设计判断；起因是 `restart` 或
   `transport_unconfirmed` 的核对行为不变（回归）。
8. 设备读不出：留在核对。

运行时 / 端到端（模拟器，假时钟）：
9. `tests/e2e/test_e2e_auto_resume.py`：完整链条 运行→断链→互锁→`recovery_check`→重连→边缘报告
   →离开→稳定窗口后 `auto_resume`，告警顺序 `stage_waiting` 关闭、`auto_resume_pending`、
   `auto_resumed`；同一链条没有边缘报告时停在等人。注意边缘报告在 `auto_step` 收下，恢复核对在
   它之前跑，所以离开发生在下一个 tick，测试按 tick 推进而不是按实时等待。
10. `tests/test_runtime_auto_resume.py`：`pump_off_cleared` 的暂停在窗口内互锁再次被设时窗口重来。

新增逻辑是同步读账本，不引入新的 asyncio 等待或取消；端到端测试只用假时钟推进 tick，在 3.11
与 3.13 上行为相同。

## 不在本设计内

- 单机蓝牙（无边缘守护）的部署：永远没有边缘报告，仍需现场核对；是否另给它一条自动路径，另议。
- 起因是 `transport_unconfirmed`、未确认的结束动作、恢复编号变化的核对：规则不变。
- 恢复后自动浇水何时再浇：仍由自动浇水自己的条件（冷却、互锁、守护）决定，本设计不加限制。
- 真实 AC5 + Pi 上的验证：需要现场，交给部署。

## 本设计做的决定

1. 自动结束要求两样证据同时成立：重连后互锁路径的读回确认，和边缘机对“这次运行”的
   `sent=True` 报告；缺一样、读不出一样都算未确认。
2. 报告是否属于本轮，靠运行 `request_id` 匹配和服务器收到时间判断，不信边缘机时钟。
3. 可自动恢复后，设备差异的处理与重启引起的核对相同（允许离开，由恢复路径放回），原先
   `paused` 的回看之前那次暂停。
4. 新的自动恢复原因名 `pump_off_cleared`；出口历史事件仍叫 `recovery_exit`，用 detail 的
   `clearance` 区分，避免改动依赖该事件名的代码与数据。
5. 只有读回、没有边缘报告时保持今天的行为，不变严也不变松。
6. 不新增告警种类、不新增动作记录，证据写在阶段历史里。
7. 判断放在控制服务（只读方法）+ 工作流恢复核对，不经过任何模型角色。
