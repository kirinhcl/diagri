# 水泵关闭未确认后的恢复核对自动结束（设计）

**日期：** 2026-12-15 · **状态：** 团队设计（T-0108），已按选项 (c) 修订：暂停后重新核对证据 ·
**分支：** `feat/pump-off-auto-clear`（从 `origin/main` 851569f 开）

## 为什么

浇水中途链路断了，服务器没能确认水泵已关，控制服务就设下互锁（`interlock`），执行器再报
`PUMP_OFF_UNCONFIRMED`，在线的阶段进入 `recovery_check`（事件 `pump_off_unconfirmed`）。今天
这样的阶段只有在设备与运行单完全一致时才自动离开核对，而且离开后停在 `paused`，暂停原因记为
`recovery_check`，不属于可自动恢复的暂停，于是一定要等人来恢复。链路断开时 SSH 边缘机（Pi）会
自己发出事先存好的关泵命令，重连后上报；重连后互锁路径也会再关一次泵并读回确认。两样证据都在时，
水泵已关是有凭据的。已定的方向是：这两样证据齐了，阶段就按已有的自动恢复规则回到运行；缺一样
就照旧等人。

**为什么要修订（选项 c）。** 运行时每个 tick 的顺序是：执行器、恢复核对、`auto_step`（先自动
恢复的观察者，再收下边缘机的报告，再自动浇水）。重连的那个 tick 里，互锁路径读回确认、互锁解除，
恢复核对随即判断，此时边缘机的报告还没被收下。所以通常的路径是：设备一致，阶段只凭读回离开核对
（`readback_only`）；报告在同一个 tick 稍后才进账本。原设计要求离开时两样证据都在，于是这条路径
永远等人。tick 顺序不改，改为：只凭读回离开核对进入的暂停，每次考虑自动恢复时都重新看一次证据。

## 用户和设备看到的变化

**证据（`ControlPort.pump_off_clearance(since)`，`since` = 阶段进入核对的时间）。** 只读，任何
异常或读不出都返回“无证据”。证据属于一轮互锁：

1. 互锁现在是关的。
2. “这一轮互锁”= `since` 之前（含）最近的一条控制事件 `interlock`。
3. 这条之后第一条能解除互锁的事件（任一触发的、`confirmed` 为真的 `pump_off`，或现场核对
   `onsite_check`）必须是互锁路径（触发 `interlock`）的确认关泵，且时间不早于 `since`。它就是
   读回证据（`pump_off_request_id`、`pump_off_at`）。若这一轮在阶段进入核对之前就已被解除
   （之后互锁又被设上却没有自己的事件，例如启动时），那是另一轮，返回无证据。找不到这一轮互锁
   也返回无证据。
4. 边缘机报告：
   - “这次运行”= 第 2 条那条 `interlock` 所指的 `request_id`；若它指向互锁路径自己的关泵记录
     （`pumpoff-…`），沿 `supersedes` 往回找，直到一条 `planned_level` 为 1 的水泵运行（最多
     50 步）。找不到、链里有读不出的记录：只有读回证据，没有边缘部分。
   - 报告是控制事件 `edge_pump_off`，`request_id` 等于这次运行，`sent` 恰为 `True`，
     `after_confirmed_off` 恰为 `False`，服务器收到时间 `received_at` 不早于第 2 条那条
     `interlock`、不晚于现在。边缘机自己的时钟（`at`）只记录，不参与判断。
   - 同一运行有多条报告时，以最后收到的一条为准。
   - `sent` 为 `False`（发了但失败）、`None`（日志行读不出）、字段缺失或类型不对、属于别的
     运行、早于这一轮互锁收到（过期）、根本没有报告（例如单机蓝牙传输没有边缘守护）：一律没有
     边缘部分。
   有边缘部分时证据记为 `edge_confirmed`，否则为 `readback_only`。

**离开核对。** 起因是 `pump_off_unconfirmed`（用 `recovery_entry_event` 沿连续的
`recovery_check` 进入行往回找到的第一行；中途重启串在后面也算）、没有记录现场核对的阶段，
在原有的出口条件下离开：旧写入通道确认已停、互锁已关、读回后没有未决动作、恢复编号没变；
原先是 `running` 或 `paused` 的，设备状态必须读得出。
- 证据为 `edge_confirmed`：与重启引起的核对同样对待设备差异。原先 `running` 即使设备与运行单
  不同也离开到 `paused`（差异交给恢复路径放回）；原先 `paused` 的看它之前那次暂停（停电、读数
  过期等引起的才允许带差异离开）。
- 证据为 `readback_only` 或没有证据：设备一致才离开到 `paused`，不一致就留在核对里。
- 原先 `manual`：照旧回到 `manual` 并发新的人工权限；恢复编号变了：照旧回 `pending_review`。

**离开之后（选项 c）。** `recovery_exit` 记为 `readback_only` 的暂停，每次考虑自动恢复时都
重新调用 `pump_off_clearance(since)`（`since` 仍是进入核对的时间）：
- 证据此时为 `edge_confirmed`（报告已收下、互锁仍关）：这次暂停算作 `pump_off_cleared`，走已有
  的自动恢复；原先 `paused` 的，回看之前那次暂停（与重启相同）。
- 否则：暂停照旧等人（原因 `recovery_check`）。证据先有后失（例如互锁又被设上）时，自动恢复的
  观察结束，证据恢复后重新开始，稳定窗口从头算。
- 自动恢复的观察者（`runtime_auto.py`）对一般不能自动恢复的暂停只问一次；对这种暂停例外：只要
  它还依赖证据（`WorkflowService.awaits_pump_off_evidence`），每 `AUTO_CHECK_SECONDS`（30 秒）
  再问一次，直到证据成立、暂停结束或到了最长等待（`max_wait_expired` 之后不再自动恢复）。
- 判定为 `pump_off_cleared` 的暂停，人工恢复时也同样把差异放回（`pause_cause_for` 同样重新看
  证据），与停电引起的暂停一致。

之后完全走已有的自动恢复：链路、读数新鲜、互锁、设备控制开关、时钟可信、无未决动作、最长等待，
稳定窗口等于运行单的 `sampling.interval_seconds`，任何条件失败窗口重来；`auto_resume_stage`
再跑一遍所有恢复检查，放回 DiAGRI 自己的通道，记一条 `outage_realign` 干预，历史事件
`auto_resume`，`reason` = `pump_off_cleared`。

**被丢弃的“结果未知”信号。** 执行器在报出 `pump_off_unconfirmed` 的同一个 tick 里，还会用它
那一刻手里的阶段快照（仍是 `running`）为这次浇水报出 `result_unknown`；阶段此时已在核对里，
这条信号被丢弃。原有规则是：阶段离开 `running` 之后被丢弃的暂停类信号一律阻止自动恢复。对
`pump_off_cleared` 的暂停，只有最近一次 `recovery_exit` 之前被丢弃的 `result_unknown` 不算：
那次出口已经核实没有未决动作。出口之后被丢弃的 `result_unknown`，以及任何时候被丢弃的其他暂停类
信号（外部改动、告警暂停等），照旧阻止。自动恢复在恢复前还会再读一次设备、确认没有未决动作。

**记录。**
- 离开核对的历史行事件仍是 `recovery_exit`，起因是 `pump_off_unconfirmed` 且有读回证据时，
  `detail` 加 `clearance`（`edge_confirmed` / `readback_only`）和证据 `pump_off_request_id`、
  `pump_off_at`、`run_request_id`、`edge_received_at`、`edge_off_at`（后两项只在
  `edge_confirmed` 时有）。现场核对的出口不加这些字段。
- 靠重新核对恢复的暂停，`auto_resume` 历史行的 `detail` 加上恢复时看到的同一组证据字段
  （`clearance` 为 `edge_confirmed`）。
- 告警：核对期间的 `stage_waiting`（critical）在离开核对时照旧关闭；离开到只凭读回的暂停那个
  tick，暂停在那一刻需要人，`stage_waiting`（warning）照旧打开，下一个 tick 证据成立时关闭；
  自动恢复的暂停照旧报 `auto_resume_pending`，恢复后 `auto_resumed`，超时
  `auto_resume_expired`。没有新告警种类。
- 动作记录：不新增。重连后的互锁关泵本来就记在账本里（系统权限 0，`supersedes` 指向原运行），
  解除互锁时原来的未决水泵动作照旧被结清；控制事件 `pump_off` 的 detail 多了 `request_id`
  （只增字段）。`edge_pump_off` 干预和任务记录改为 `partial` 的更正照旧由 `EdgePumpOffs` 写。
- 工作台历史页：`history.event.recovery_exit` 改为中性的“阶段离开恢复核对”，`clearance` 与
  证据字段有各自的文案，加 `history.reason.pump_off_cleared` 文案；这些代码列进
  `tests/web/fixtures/known-codes.json`。

**绝不改变的：** 互锁本身（何时设、写入一律拒绝、启动和恢复被拒）、边缘机的关泵守护与上报、
关泵写入与重试、读回规则、所有拒绝（`interlock`、`edge_guard` 等）、现场核对路径、冷却时间与
水泵时长上限、自动浇水的条件、运行时 tick 的顺序。没有任何模型角色参与判断或触发，整个判断只在
运行时的恢复核对和自动恢复里，由控制服务账本中的事实决定。

## 改动的文件

- `src/growbridge/control/ledger.py`：按种类读出带时间和种类的控制事件；`pump_off_clearance`
  （上面的证据规则，含“这一轮互锁”的绑定）。
- `src/growbridge/control/service.py`：`pump_off` 控制事件 detail 加 `request_id`；只读方法
  `pump_off_clearance(since)` 包住账本函数，任何异常返回 `None`（只加了几行，规则在 ledger.py）。
- `src/growbridge/ports.py`：`ControlPort.pump_off_clearance` 和证据类型 `PumpOffClearance`。
- `src/growbridge/sim/control.py`：模拟器实现该方法，可注入证据和读不出。
- `src/growbridge/workflow/auto_resume.py`：`auto_resume_reason` / `pause_cause` 接受一个
  “证据此时是否成立”的回调，只在只凭读回离开的 `pump_off_unconfirmed` 核对上调用；
  `evidence_entry` 说出暂停是否依赖证据。
- `src/growbridge/workflow/recovery.py`：出口写 `clearance` 与证据；`pump_off_cleared`、
  `awaits_pump_off_evidence`、`pump_off_evidence`。
- `src/growbridge/workflow/service.py`：判断自动恢复原因时传入证据回调；被丢弃的
  `result_unknown` 的例外；`auto_resume` 行记证据。
- `src/growbridge/runtime_auto.py`：依赖证据的暂停每 `AUTO_CHECK_SECONDS` 再问一次；模块说明。
- 文案：`codes.en.js`、`codes.zh.js`；`tests/web/fixtures/known-codes.json`。
- `src/growbridge/edge_pump_off.py`、`src/growbridge/irrigation_run.py`：不改。
- 测试：`tests/control/test_control_pump_off_clearance.py`、
  `tests/workflow/test_workflow_recovery.py`、`tests/workflow/test_workflow_auto_resume.py`、
  `tests/test_runtime_auto_resume.py`、`tests/e2e/test_e2e_auto_resume.py`。
- Wiki（en 与 zh-CN 同一提交）：`Workflow-and-State-Machines.md`、`Control-and-Safety-Model.md`、
  `Troubleshooting-Runbook.md`、`Status-and-Known-Limitations.md`、`Denial-Codes-and-Events.md`。

## 测试计划（先写测试，跑在模拟器上）

控制层（真实 `ControlService` + 边缘守护测试里的假 SSH 会话）：
1. 断链 → 互锁 → 重连后读回确认 + 边缘报告 `sent=True`：返回 `edge_confirmed`，各字段正确；
   经 `pumpoff-…` 的 `supersedes` 链也能找到原运行。
2. 只有读回：`readback_only`。没有边缘部分的情形各一条：`sent=False`、`sent=None`、
   `after_confirmed_off` 为真或缺失、别的运行、`received_at` 非数字或布尔、早于这一轮互锁收到、
   晚于现在、同一运行最后一条是失败、互锁指向不到运行。
3. 返回 `None`：互锁仍设着；读回早于 `since`；账本读不出；这一轮互锁在进入核对前已被确认关泵
   或现场核对解除（之后互锁无事件地又被设上）。
4. 之后又有一轮互锁被设上并解除：读回证据仍是解除本轮的那一条。

工作流层（`SimControl`）：
5. 原有出口的各情形（`edge_confirmed` 带差异离开、只凭读回、无读回、原先 `paused` /
   `manual`、串联重启、设备读不出、现场核对）。
6. 只凭读回离开后，报告到达：`auto_resume_reason_for` / `pause_cause_for` 为
   `pump_off_cleared`，按进入核对的时间询问，`auto_resume_stage` 记下证据并放回差异；人工恢复也
   放回差异。只有读回、无证据、读不出、互锁又设上：仍等人，自动恢复被拒。原先是操作员暂停的、
   阶段已不在暂停中的：不等证据。
7. 核对期间被丢弃的本次浇水 `result_unknown` 不阻止；出口之后被丢弃的 `result_unknown`、核对
   期间被丢弃的外部改动：仍阻止。
8. 纯历史函数：回调只在只凭读回离开的 `pump_off_unconfirmed` 核对上被问，问的是进入行；
   `evidence_entry` 只对这种暂停返回进入行。

运行时 / 端到端（模拟器，假时钟）：
9. `tests/test_runtime_auto_resume.py`：只凭读回的暂停，报告在同一 tick 稍后到达，30 秒内
   重新询问、开始窗口、按 `pump_off_cleared` 恢复；没有报告时 600 秒仍暂停、不开
   `auto_resume_pending`，且约每 30 秒才问一次；窗口内互锁又设上时窗口重来。
10. `tests/e2e/test_e2e_auto_resume.py`：真实运行时，08:00 自动浇水、关泵失败（`fail_off`）、
    互锁、`recovery_check`、五分钟后重连、读回、边缘报告、只凭读回离开、30 秒后开始窗口、
    `auto_resume`（`pump_off_cleared`，证据记在历史里）；告警顺序 `stage_waiting`（critical）、
    `stage_waiting`（warning，离开核对的那个 tick）、`auto_resume_pending`、`auto_resumed`。同一
    链条没有报告、报告 `sent=False`、报告属于别的运行：停在等人。

新增逻辑是同步读账本，不引入新的 asyncio 等待或取消；端到端测试只用假时钟推进 tick，在 3.11
与 3.13 上行为相同。

## 不在本设计内

- 单机蓝牙（无边缘守护）的部署：永远没有边缘报告，仍需人；是否另给它一条自动路径，另议。
- 起因是 `transport_unconfirmed`、未确认的结束动作、恢复编号变化的核对：规则不变。
- 执行器在同一 tick 用旧快照报出的 `result_unknown`：本设计只在判断时把它排除，执行器不改。
- 恢复后自动浇水何时再浇：仍由自动浇水自己的条件（冷却、互锁、守护）决定。
- 真实 AC5 + Pi 上的验证：需要现场，交给部署。

## 本设计做的决定

1. 自动恢复要求两样证据同时成立：重连后互锁路径的读回确认，和边缘机对“这次运行”的
   `sent=True` 报告；缺一样、读不出一样都算未确认。
2. 报告是否属于本轮，靠运行 `request_id` 匹配和服务器收到时间判断，不信边缘机时钟。
3. 证据绑定到一轮互锁：进入核对前最近的 `interlock` 事件之后第一条解除事件必须是互锁路径在
   进入核对之后的确认关泵；不在历史行里另存运行编号。
4. 边缘证据不要求在离开核对那一刻就有；只凭读回离开的暂停在每次考虑自动恢复时重新核对，
   观察者每 30 秒问一次，tick 顺序不改。
5. 可自动恢复后，设备差异的处理与重启引起的核对相同，原先 `paused` 的回看之前那次暂停；判定
   成立的暂停，人工恢复也放回差异。
6. 新的自动恢复原因名 `pump_off_cleared`；出口历史事件仍叫 `recovery_exit`，用 detail 的
   `clearance` 区分。
7. 对 `pump_off_cleared` 的暂停，最近一次出口之前被丢弃的 `result_unknown` 不阻止自动恢复。
8. 不新增告警种类、不新增动作记录，证据写在阶段历史里。
9. 判断放在控制服务（只读方法）+ 工作流 + 自动恢复的观察者，不经过任何模型角色。
