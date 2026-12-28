# 工作流与状态机

[English](../en/Workflow-and-State-Machines.md)

这一页写给想弄清「轮次、阶段或研究任务为什么处在现在这个状态，又有什么能推动它」的人。它给出三个状态机，说明每个转换由谁触发，并解释重复事件和迟到事件为什么不会造成破坏。

> **现状。** 下面的转换都来自代码和测试，只在模拟的 AC5 上运行过。其中一些在运行中的守护进程里还没有入口，文中会注明。见[状态与已知限制](Status-and-Known-Limitations.md)。

## 三个状态机，一个所有者

**轮次**是从目标到报告的一次完整推进。**阶段**是轮次里的一个执行区段，由一份运行单管着。**研究任务**是交给某个模型角色的一项工作。三者分开建模，因为推动它们的原因各不相同：掉线可以让阶段暂停，而这时某个任务可能还在分析上周的数据。

能改它们的只有工作流服务：轮次和阶段归 [`workflow/service.py`](../../../src/growbridge/workflow/service.py) 的 `WorkflowService`，任务归 [`workflow/tasks.py`](../../../src/growbridge/workflow/tasks.py) 的 `TaskBoard`。状态名定义在 [`workflow/states.py`](../../../src/growbridge/workflow/states.py)。

## 轮次

```mermaid
stateDiagram-v2
    state "designing 设计中" as designing
    state "stage_review 阶段待审" as stage_review
    state "stage_running 阶段进行中" as stage_running
    state "data_verification 数据核验" as data_verification
    state "analysis 研究分析" as analysis
    state "delivered 已交付归档" as delivered
    state "aborted 已中止归档" as aborted
    [*] --> designing: 创建轮次
    designing --> stage_review: 提交第一份运行单
    stage_review --> stage_running: 阶段启动
    stage_running --> stage_review: 阶段结束，还有后续阶段
    stage_running --> data_verification: 最后一个阶段结束
    stage_running --> stage_review: 阶段被停止，操作员选择重做或下一阶段
    stage_running --> data_verification: 阶段被停止，操作员选择进入核验
    stage_review --> data_verification: 阶段未运行就被停止，操作员选择进入核验
    stage_running --> stage_review: 恢复编号变化后阶段退回待审
    data_verification --> analysis: 快照已冻结
    analysis --> delivered: 报告已发布
    delivered --> [*]
    aborted --> [*]
    note right of aborted : 任何非终态都可以经 abort_round 到达
```

| 转换 | 触发 | 谁 |
| --- | --- | --- |
| 新建 → `designing` | `create_round` | 操作员或工作流身份 |
| `designing` → `stage_review` | 第一次 `submit_run_sheet`，且没有阻断性问题 | 操作员、工作流身份或模型角色 |
| `stage_review` → `stage_running` | `start_stage` 成功 | 操作员或工作流身份 |
| `stage_running` → `stage_review` 或 `data_verification` | 某个阶段进入 `ended`，去向由协议的阶段清单决定 | 执行 Agent 的事件 |
| 阶段被 `stopped` 之后 | `choose_after_stop`，可选 `redo`、`next`、`verify`、`abort` | 操作员 |
| `stage_running` → `stage_review` | 恢复编号变化后，阶段退出 `recovery_check` | 运行时 |
| `data_verification` → `analysis` | `mark_snapshot_frozen`；快照完整且校验通过时由 `freeze_dataset` 调用 | 研究 Agent |
| `analysis` → `delivered` | `mark_report_published`；报告为终稿时由 `publish_research_report` 调用 | 研究 Agent |
| 任一非终态 → `aborted` | `abort_round` | 操作员 |

阶段被停止，并不会直接推动轮次。它只是把轮次标记为「等待操作员选择」，在选择做出之前不能再提交运行单（[`workflow/store.py`](../../../src/growbridge/workflow/store.py) 的 `round_effect`）。原因是：停下来之后，已有的数据还值不值得分析，只有人能判断。

**轮次和没有结束的阶段。** 阶段处于 `running`、`paused`、`manual` 或 `recovery_check` 时，算作进行中；因重启而进入 `recovery_check` 的草稿不算。

- `approve` 和 `start_stage` 只在轮次是 `stage_review` 且没有等待选择时放行。两者都在保存变更的事务里再看一次轮次，因为启动在这之前要等待设备。启动这时还会再查一次，这台设备上没有任何轮次的其他阶段在进行。对启动来说，这台设备上另一个阶段的草稿如果因重启而处于 `recovery_check`，虽然不算进行中，也算占用设备：草稿核对完之前，启动被拒绝。在这个事务里被拒绝的启动会交还新发的权，上一个阶段的养护在下一次 tick 重新发放。
- 有阶段在进行时，轮次不越过它：`redo`、`next`、`verify` 被拒绝；针对这一轮的 `freeze_dataset` 和 `publish_research_report` 在创建任何东西之前就被拒绝（仍然到达的标记记为 `dropped`）；另一个阶段退回待审时，轮次停在原处。系统不会替操作员停止阶段。停止阶段和中止轮次不因此被拒绝。中止会先交还这一轮的所有写入权，包括已在途中的启动或续跑在此期间保存的权。
- 一轮剩下几个阶段，就收几份运行单：未结束的阶段数达到协议的阶段数减去 `stages_done` 时，新阶段被拒绝。已停止的阶段不计，给待审阶段提交新版本不受限制。各阶段都已完成时，`redo` 被拒绝。
- 每个阶段都存下它的运行单代表协议的第几个阶段（`protocol_stage`，从 1 起）。这个序号由工作流在提交运行单时写一次：取未结束、正常结束和被跳过的阶段都没有占用的最小序号，所以重做的阶段得到同一个序号。`next` 只跳过 `awaiting_choice` 所指的阶段；其他停止的阶段让出序号，等于重做。`stages_done` 只管数量，两者互不推算：记录对不上时序号留空，运行单照常提交。在存这个序号之前就有的阶段，只在运行单的先后顺序能证明时才有序号。写设备的程序都不读它，模型也不能设定它。
- 执行器管理进行中的阶段，不论它的轮次是什么状态（`WorkflowStore.active`）。旧版本留下的数据里，这样的阶段可能属于已结束的轮次：人可以续跑、接管、交还、换运行单或停止它，但系统不会自己恢复它。已结束的阶段和待审的阶段不会因此回来，所以轮次交付后养护照旧停止。

## 阶段

```mermaid
stateDiagram-v2
    state "pending_review 待审" as pending_review
    state "running 执行中" as running
    state "paused 已暂停" as paused
    state "manual 人工接管" as manual
    state "recovery_check 恢复待核对" as recovery_check
    state "ended 已结束" as ended
    state "stopped 已停止" as stopped
    [*] --> pending_review: 提交运行单
    pending_review --> running: 审批有效，启动
    running --> paused: 操作员暂停，或收到暂停类事件
    paused --> running: 操作员续跑，设备与运行单一致
    paused --> running: auto_resume，因断网、读数过期、重启或已确认的关泵而暂停
    running --> manual: 操作员接管
    paused --> manual: 操作员接管
    manual --> running: 操作员交还
    running --> recovery_check: 旧传输、关泵或结束动作无法确认
    paused --> recovery_check: 旧传输或关泵无法确认
    manual --> recovery_check: 旧传输或关泵无法确认
    pending_review --> recovery_check: 进程重启或恢复编号变化
    recovery_check --> paused: 核对完成，原为执行中或已暂停
    recovery_check --> manual: 核对完成，原为人工接管
    recovery_check --> pending_review: 核对完成，原为待审或恢复编号已变化
    running --> ended: 结束条件满足，结束动作已确认
    paused --> stopped: 超过最长等待时间，运行单要求停止
    ended --> [*]
    stopped --> [*]
    note right of stopped : 任何非终态也可以经 stop_stage 或 abort_round 到达
```

进程重启或恢复编号变化，同样会把 `running`、`paused` 和 `manual` 的阶段送进 `recovery_check`，图里只画了一次。

| 转换 | 触发 | 谁 |
| --- | --- | --- |
| 新建 → `pending_review` | `submit_run_sheet` 创建阶段 | 操作员、工作流身份或模型角色 |
| 保持 `pending_review` | `approve` 记下一条审批；提交更高版本的运行单会让旧审批作废 | `approve`：重新认证过的操作员（登录后 8 小时内都算） |
| `pending_review` → `running` | `start_stage`：轮次是 `stage_review` 且没有等待选择，审批有效，没有安全配置冲突，关泵联锁未生效，这台设备上没有其他进行中的阶段 | 操作员或工作流身份 |
| `running` → `paused` | `pause_stage` | 操作员或观察身份 |
| 仍是 `paused` | 暂停可能自己结束时的 `pause_stage`：从此只有人能恢复这个阶段（见“自动恢复”） | 操作员或观察身份 |
| `running` → `paused` | `DISCONNECT_AFFECTS`、`READINGS_STALE`、`EXTERNAL_CHANGE`、`CLOCK_ANOMALY`、`RESULT_UNKNOWN`、`RULE_PAUSE`、`ALERT_PAUSE` | 执行 Agent 的事件；`ALERT_PAUSE` 来自观察与通知 Agent |
| `paused` → `running` | `resume_stage`：审批有效，运行单要写设备时设备控制已开，联锁未生效，没有结果未知的动作；设备与运行单一致，或者这次暂停属于会自动结束的一类，差异被改回并记录（见“自动恢复”）。如果审批只因设备能力变了而失效，操作员确认按同一份运行单续批（`renew_approval`，需要重新认证，登录期间都算）；续批随状态转换一起保存，并记为干预 `approval_renewed`。自动恢复从不续批 | 操作员 |
| `paused` → `running` | `auto_resume`：暂停由断网、读数过期、重启引起，或来自一次读回和边缘设备都确认已关泵的 `pump_off_unconfirmed` 恢复，条件连续满足一个稳定窗口 | 运行时（`runtime_auto.py`），无操作员 |
| `running`、`paused` → `manual` | `takeover` | 操作员 |
| `manual` → `running` | `handback`：先做 `resume_stage` 的检查（审批有效，或像恢复一样确认了续批；运行单要写设备时设备控制已开；联锁未生效；没有结果未知的动作）；被拒绝时（例如 `controls_disabled`）阶段仍是 `manual`；列出与运行单的差异，可以记为人工干预 | 操作员 |
| `running`、`paused`、`manual` → `recovery_check` | `TRANSPORT_UNCONFIRMED`、`PUMP_OFF_UNCONFIRMED`；从 `running` 出发还包括结束动作未确认的 `END_ACTIONS` | 执行 Agent 的事件 |
| 任一非终态 → `recovery_check` | 进程启动、恢复编号变化 | 运行时 |
| `recovery_check` → `paused`、`manual` 或 `pending_review` | 解除条件成立 | 运行时，每次 tick 对每个处于 `recovery_check` 的阶段尝试；操作员用 `record_onsite_check` |
| `running` → `paused`；`manual` → `recovery_check` | `right_lost`：一次操作停在中间，阶段的写入权已被收回（见下文） | 运行时，每次 tick（步骤 `rights`） |
| `running` → `ended` | 先 `END_CONDITION_MET`，再收到已确认的 `END_ACTIONS` | 执行 Agent 的事件 |
| `paused` → `stopped`，或保持 `paused` | `MAX_WAIT_EXPIRED`，去向由运行单的 `on_expiry` 决定 | 执行 Agent 的事件 |
| 任一非终态 → `stopped` | `stop_stage`、`abort_round`；处于 `pending_review` 时还可以用 `revoke_approval` | 操作员 |
| `running`、`paused` 状态不变 | `switch_run_sheet`：换成新版本运行单，写入权全部换新 | 重新认证过的操作员（登录后 8 小时内都算） |

写入权跟着状态走。进入 `running` 时授予新的阶段写入权。进入 `paused` 时撤销它，养护写入权保留。进入 `manual` 时两者都撤销，另授人工写入权。进入 `recovery_check` 时三者全部撤销。进入 `ended` 时撤销阶段写入权，养护写入权保留到下一个阶段启动。每一次变化都是一个 `Plan`：先交接旧写入权，再授予新的，最后把状态和历史记录放在一个事务里保存（`_apply`、`_commit`）。写入权本身的说明见[控制与安全模型](Control-and-Safety-Model.md)。

交接和保存是分开的写入，所以一次被拒绝或被取消的操作，可能留下一个还记着失效写入权的阶段：看上去是 `running`，其实什么都写不了。tick 的步骤 `rights`（[`workflow/settle_rights.py`](../../../src/growbridge/workflow/settle_rights.py)）专门找这种情况。同一阶段没有变化、连续两个 tick 都记着失效的写入权时：`running` 的阶段暂停；`manual` 的阶段进入 `recovery_check`，再由此让同一个操作员拿到新的人工写入权。两者都记下事件 `right_lost`；阶段从不自己从这种暂停恢复运行；运行单的最长等待时间照样有效（`on_expiry = "stop"` 时到期就停止阶段）。多等一个 tick，是让执行 Agent 先重报它自己的事件。失效的养护写入权只是清掉，由 `restore_care` 重新授予，`running` 和 `paused` 的阶段也一样。

别的程序已经占着工作流库的锁时，不会走到这一步：每个操作在交回写入权的前一刻都先看锁，锁着就拒绝，什么也不改。只有交接途中才来的锁会造成这种情况。这时阶段在放锁之前什么都不写，因为 `right_lost` 同样要等放锁才能存入。

阶段结束特意分成两个事件。`END_CONDITION_MET` 只把阶段标成 `end_pending`；这时阶段写入权还在，执行 Agent 用它执行运行单里的结束动作。只有 `confirmed` 为真的 `END_ACTIONS` 才真正结束阶段。结束动作得不到确认，说明设备状态不明，阶段转入 `recovery_check`。

## 研究任务

```mermaid
stateDiagram-v2
    state "in_progress 进行中" as in_progress
    state "remote_queued 远程排队" as remote_queued
    state "computing 计算中" as computing
    state "fetching 产物回收" as fetching
    state "reconcile 待对账" as reconcile
    state "needs_attention 待处理" as needs_attention
    state "needs_review 待复核" as needs_review
    state "done 完成" as done
    state "ended 已结束" as ended
    [*] --> in_progress: 创建任务
    in_progress --> remote_queued: 提交远程作业
    remote_queued --> computing: 作业开始运行
    computing --> fetching: 作业完成
    fetching --> in_progress: 产物取回
    remote_queued --> reconcile: 提交结果不确定
    computing --> reconcile: 回执不确定
    reconcile --> in_progress: 核对后重新提交
    reconcile --> ended: 放弃，需写明原因
    in_progress --> needs_review: 确认性报告还有未解问题
    needs_review --> done: 已复核
    in_progress --> done: 运行完成
    in_progress --> needs_attention: 模型失败，预算或期限到达上限
    needs_attention --> in_progress: 扩大范围后继续
    needs_attention --> ended: 结束，需写明原因
    done --> [*]
    ended --> [*]
    note right of needs_attention : remote_queued、computing、fetching、reconcile 和 needs_review 也可以到达
```

这张图就是 `workflow/tasks.py` 里的 `_ALLOWED` 表。表外的转换一律是 `Denied("state")`；从 `reconcile` 或 `needs_attention` 结束任务时必须给出原因。

目前只有一部分转换有代码去触发：

- `in_progress` → `done`、`needs_review` 或 `needs_attention`：模型的一次运行结束时，由派发器推动（[`agents/dispatch.py`](../../../src/growbridge/agents/dispatch.py)）。
- `in_progress`、`remote_queued`、`computing`、`fetching` → `needs_attention`：`TaskBoard.expire`，每个期限只触发一次，由 tick 调用。
- `needs_attention` → `ended`：操作员写明理由，通过 `POST /wb/tasks/{task_id}/end`（[`workbench/model_tasks.py`](../../../src/growbridge/workbench/model_tasks.py)，`TaskBoard.end`）。
- 重试：操作员通过 `POST /wb/tasks/{task_id}/retry`（`TaskBoard.retry`）。它不用任务板的 `needs_attention` → `in_progress`：调度器每个触发只运行一次，任务又留着原来的触发，移回去的任务永远不会再运行。重试会结束原任务（理由是 `retried as NEW_TASK_ID`），并在同一个事务里新建一个问题相同的任务，触发是 `FIRST_TRIGGER:retry:OLD_TASK_ID`，还没有任何一次运行认领过。只有 `needs_attention` 的任务能这样结束或重试。
- 远程作业的那一圈，以及离开 `reconcile` 和 `needs_review` 的出路，任务板都允许，但 `src/` 里没有任何代码调用。计算服务只维护自己的作业阶段（卡住的作业由操作员用 `POST /wb/compute/attempts/{attempt_id}/settle` 了结）；`needs_review` 的任务等的是对报告中确证性结论的复核，这一步还没有路由。

## 谁可以触发转换

触发来源有三类，得到的信任程度各不相同。

- **操作员指令。** 调用方的 `Actor` 来自工作台会话。[`workflow/permissions.py`](../../../src/growbridge/workflow/permissions.py) 的 `require_operator` 拒绝其他一切身份，模型角色得到的拒绝码是 `model_role`。`approve` 和 `switch_run_sheet` 还要求 `REAUTH_SECONDS`（8 小时）内重新认证过；工作台的续跑和接管路由也有同样的要求。原因是：正是这些决定，把设备交给了一份方案。登录本身就算这次重新认证，会话也正好有效 8 小时，所以已登录的操作员不会被再要密码；会话结束后重新登录即可。关泵和不续批的交还从不等重新认证。
- **事件。** 执行 Agent 和观察与通知 Agent 通过 `StagePort.report` 上报 `StageEvent`。事件不带身份，它只陈述一个事实（例如「回读不一致」），对当前状态意味着什么，由工作流服务判断。事件可以让阶段暂停、结束、停止或转入待核对，但绝不能让阶段启动或续跑。
- **模型角色。** 它可以提交运行单草稿，由此产生一个 `pending_review` 的阶段。研究 Agent 的工具在核对轮次确实属于任务所在的项目之后，可以把轮次从 `data_verification` 推到 `analysis`，再从 `analysis` 推到 `delivered`。对已经启动的阶段，模型角色什么都做不了。

另外还有两种给服务用的身份。`workflow` 身份可以创建项目和轮次，也可以启动审批有效的阶段。`observer` 身份可以调用 `pause_stage`。`src/` 里目前没有代码使用这两种身份：观察与通知 Agent 是靠 `ALERT_PAUSE` 事件来暂停阶段的。

守护进程里的入口：`/wb` 提供了对应 `create_project`、`save_protocol`、`create_round` 的路由，提供了审批、启动、暂停、续跑、停止、接管、交还、现场核对和提交草稿的路由，也提供了对应 `choose_after_stop` 和 `abort_round` 的路由。`revoke_approval` 和 `switch_run_sheet` 是有测试的服务方法，但没有对应的路由或命令。见 [HTTP、工作台与 MCP 接口](API-Reference.md)。

## 同一个事件只推进一次

事件的投递是「至少一次」。执行 Agent 可能在下一次 tick 再报同一个事实，工具调用可能重试，中间进程还可能重启。所以每个事件都有 `event_id`，并且这个编号和它引起的状态变化写在同一个事务里。

- **阶段事件。** `report` 遇到见过的编号直接忽略。否则，编号和新状态一起写入 `wf_events`。两次上报撞在一起时，后一次的插入会失败，它的整个事务随之回滚。对当前状态不适用的事件，记为 `dropped`。
- **轮次事件。** `mark_round` 只在轮次处于预期状态、且没有进行中的阶段时推进，每个编号只推进一次。编号的形式是 `snapshot_frozen:<轮次>:<快照>` 和 `report_published:<轮次>:<产物>`。
- **任务事件。** 编号已经用过时，`TaskBoard.transition` 原样返回任务。每个 `trigger_event_id` 只创建一个任务。

[`tests/workflow/test_workflow_events.py`](../../../tests/workflow/test_workflow_events.py) 里有个例子：一个 `RULE_PAUSE` 事件让阶段暂停，操作员续跑，同一个事件又来了一次。阶段保持 `running`，历史里只有一条 `rule_pause` 记录。

操作员指令可以放心重复，靠的是更简单的办法：启动一个已经 `running` 的阶段、暂停一个已经 `paused` 的阶段、接管一个已经 `manual` 的阶段，都只是返回当前状态（暂停可能自己结束的阶段，第一次按暂停会记下来，见“自动恢复”）。两者背后还有阶段记录上的修订号：根据旧修订算出来的变更会被 `Denied("state")` 拒绝，慢一步的调用方因此覆盖不了更新的状态。

## 过期事件按写入权编号丢弃，不按时间

过期事件是指：观察到的那一刻它是真的，但现在已经不相关了。执行 Agent 发现「灯和预期不符」，上报 `EXTERNAL_CHANGE`。这条上报还没处理，操作员已经暂停、把灯改好、又续跑了。这时再应用这个事件，就会把一个刚刚核对过的阶段再暂停一次。

规则是：执行 Agent 上报 `running` 阶段的事件时，把观察当时的阶段写入权编号放进 `detail.right_number`。这个编号和阶段当前的编号不一致，工作流服务就丢弃这个事件（`_plan_event`）。

为什么用写入权编号，而不用时间戳：

- **它划的界线正好是需要的那一条。** 每次启动、续跑、交还和切换运行单版本，都会授予新的阶段写入权。过了这些时刻，更早的观察就不再算数。
- **墙上时钟会跳。** 执行 Agent 自己在时间发生跳变时，就把墙上时钟视为不可信（[`executor/outage.py`](../../../src/growbridge/executor/outage.py) 的 `ClockTrust`）。校时之前打上时间戳的事件，可能看起来比之后的续跑还新。
- **它是精确的。** 暂停和续跑可能落在同一秒内。两个整数要么相等，要么不相等。

不带编号的事件，例如观察与通知 Agent 的 `ALERT_PAUSE`，只按状态判断：暂停类事件只对 `running` 的阶段生效。

**别的程序占用工作流库期间，** 事件存不进去，`report` 也不等锁。多数上报方会再次看到原因，再报一次。有两种事件只说一次：告警规则的暂停，以及某个通道连续三次写不进时的 `EXTERNAL_CHANGE`（[`workflow/late_interventions.py`](../../../src/growbridge/workflow/late_interventions.py) 的 `said_once`）。它们连同当时的阶段写入权编号留在内存里（阶段没有写入权时记 0），放锁后第一个 tick 的恢复步骤再处理。所以，只有期间没有启动、续跑、交还或切换运行单版本，迟到的事件才会让阶段暂停；否则记为 `dropped`。放锁后停止服务时也会存入；崩溃则会丢失。

## 自动恢复

只有一部分暂停不需要操作员就能结束。`WorkflowService.auto_resume_reason_for` 是回答这个问题的唯一入口，它根据阶段历史判断：最近一次暂停来自 `disconnect_affects`（断网）、`readings_stale`，或来自重启（重启引起的恢复待核对之后的 `recovery_exit`，连续多次重启也算，且阶段原来是 `running` 或 `paused`）时，才算数。操作员的暂停，以及 `external_change`、`clock_anomaly`、`result_unknown`、`rule_pause`、`alert_pause`、`max_wait_expired` 引起的暂停都不算；由 `transport_unconfirmed`、未确认的 `end_actions` 或恢复编号变化引起的恢复待核对也不算。阶段不在 `running` 时到达、因此被丢弃的暂停类事件（按到达时间 `wf_event_arrivals.recorded_at` 计），同样会阻止自动恢复。因数据库被锁、还留在内存里的这类事件也一样。`auto_resume_stage` 读完设备之后、保存之前，会再判断一次。轮次是 `delivered` 或 `aborted` 时，任何暂停都不会自己结束。

**没有做完的命令也会阻止它。** 暂停、停止、接管和中止在存下之前要等设备，所以先记进表 `so_orders`（[`workflow/stage_orders.py`](../../../src/growbridge/workflow/stage_orders.py)）。进程如果在等待中被杀掉，阶段离开恢复待核对后是 `paused`，并一直停在那里：`recovery_exit` 那一行和告警 `stage_waiting` 用 `unfinished_order` 写明是哪个命令。系统不替人补做，由人再下一次命令，或恢复阶段；阶段进入 `running` 时，这些记录一并清除。被拒绝的命令会删掉自己的记录。命令还在等待时，自动恢复同样被拒绝，之后可以再试。记不下（库被锁、磁盘满）时，命令照常进行，只写日志。人的恢复从不看这些记录。

**人按过暂停，就不再自己恢复。** 阶段已暂停、而这次暂停可能自己结束时（`may_end_by_itself`，还在等边缘设备关泵报告的也算），人再按暂停，`pause_stage` 会存一行历史：`paused` → `paused`，事件 `pause`，带操作员和原因。它成了最近一次暂停，所以只有人能恢复这个阶段，重启后也一样。这一行必须存下：数据库被锁时答 503，绝不答“已暂停”。按历史原来就要等人的暂停（人的、告警的、已到最长等待的）不加行，再按一次也不加行。最长等待仍从最初的暂停算起。人恢复时，断网造成的差异照样改回；以后新的断网暂停仍可自己结束。重启之前，这样的阶段不产生 `stage_waiting`，与人在运行中按下的暂停一样。例外是另有原因让它不能自己结束的暂停（被丢弃的暂停信号、还留在内存里的信号、没有做完的命令、已结束的轮次）：这一行照样存下，但告警保持打开，或随之打开。

**命令被暂停抢先时。** 命令要等设备，系统可能在这段时间里先存下对运行中阶段的暂停。这时命令会对已暂停的阶段再下一次（[`workflow/auto_resume.py`](../../../src/growbridge/workflow/auto_resume.py) 的 `given_again_after`）：人的暂停总是如此，停止和接管只在那次暂停可能自己结束时才如此。停止或接管被另一个人的暂停抢先时，以 `stage_changed_concurrently` 拒绝；任何命令被其他变化抢先时也一样。

由 `pump_off_unconfirmed` 引起的恢复，只有两样证据都成立时才算，原因记为 `pump_off_cleared`（`ControlPort.pump_off_clearance`，从控制账本读出）：阶段进入恢复之后，联锁路径读回水泵已关，且联锁现在未生效；边缘设备报告它发出了设下这次联锁的那次浇水的关泵命令（`sent` 恰为真、不是 `after_confirmed_off`、服务器收到的时间在这次联锁之后；从不使用边缘设备自己的时钟）。这次联锁是阶段进入恢复之前最近设下的那一次，而且在那之前不能已被解除：它之后第一条能解除联锁的事件必须就是那次读回。`recovery_exit` 记录证据：`clearance`（`edge_confirmed` 或 `readback_only`）以及 `pump_off_request_id`、`pump_off_at`、`run_request_id`、`edge_received_at`、`edge_off_at`。运行时在恢复核对之后才收下边缘设备的报告，所以链路恢复的那个 tick 里，设备一致的阶段通常只凭读回离开（`readback_only`）。这样的暂停每次考虑自动恢复时都重新看一次证据：运行时每 30 秒问一次，直到边缘设备的报告算数（此时算作 `pump_off_cleared`，`auto_resume` 这一行记下恢复时依据的证据）、暂停结束或到了最长等待。报告缺失、读不出、没发出或属于别的浇水，暂停就留给人处理；没有边缘设备关泵守护的部署也是如此。对这样的暂停，在最近一次 `recovery_exit` 之前被丢弃的 `result_unknown` 不阻止自动恢复：执行器报出关泵未确认的同一个 tick，还会按阶段当时的样子报出这次浇水结果未知，而那次退出已经确认没有结果未知的动作。其他被丢弃的暂停信号照旧阻止。

对这样的暂停，运行时（[`runtime_auto.py`](../../../src/growbridge/runtime_auto.py) 的 `auto_step`，每次 tick 在恢复核对之后运行）监视下面这些条件：连接有效、读数新鲜、设备状态读得到、没有结果未知的动作、没有联锁、运行单要写设备时设备控制已开、时钟可信，并且暂停还没超过 `max_wait_seconds`。它们必须不间断地满足一个稳定窗口，长度是运行单的 `sampling.interval_seconds`；任何一条不满足，窗口就重新开始。便宜的条件每次 tick 都看，读设备最多每 30 秒一次（`AUTO_CHECK_SECONDS`）。窗口满了之后，`auto_resume_stage` 把续跑的各项检查再做一遍，把与运行单不一致的通道改回去，记录一条没有操作员的 `outage_realign` 干预，并让阶段回到 `running`，历史事件为 `auto_resume`。这一步被拒绝，就算一次条件失败。告警有 `auto_resume_pending`、`auto_resumed` 和 `auto_resume_expired`，见[拒绝码与事件类型](Denial-Codes-and-Events.md#拒绝与自动恢复产生的告警)。

操作员手动续跑这样的暂停，行为相同（只凭读回离开的暂停，在边缘设备的报告算数之后才算）：差异被改回，并以操作员的名字记为干预 `realigned`。暂停到了 `max_wait_expired` 之后也是这样：到期结束的是自动恢复，不改变暂停的起因是断网（`WorkflowService.pause_cause_for` 跳过到期那一行；重启后的恢复待核对同样这样读取起因，有差异也照样退出）。其他任何暂停遇到差异仍然拒绝续跑。要让阶段不自己恢复，就按暂停：阶段页的**保持暂停**。

## 恢复待核对：阻止什么，允许什么

`recovery_check` 的意思是：设备状态，或者某次写入的结果，现在不清楚。阶段会记住自己原来的状态（`prior_state`），并失去阶段写入权、人工写入权和养护写入权。

| 被阻止 | 仍然允许 |
| --- | --- |
| 定时动作、反馈规则和结束动作 | 保护规则，只要连接有效 |
| 人工写入和灌溉 | 关泵联锁路径 |
| 暂停、续跑、接管、交还、切换运行单版本 | 养护规则，前提是旧传输已确认停止、联锁已解除（原状态是 `manual` 时除外） |
| 在同一台设备上启动另一个阶段 | 采样、告警和日报 |
| | `stop_stage`、`abort_round`、`record_onsite_check` |

满足下面任意一条，阶段就可以退出（`_may_exit`）：

- 旧传输已确认停止，联锁未生效，回读之后没有结果未知的动作；原状态是 `running` 或 `paused` 时，还要求设备状态读得到，并且设备与运行单一致，或者这次恢复是由重启引起的，或由 `pump_off_unconfirmed` 引起且读回与边缘设备报告都已在手（`edge_confirmed`；连续多次重启也算；原状态是 `paused` 时，那次暂停还必须属于会自动结束的一类）。其他由 `pump_off_unconfirmed` 引起的恢复，以及由 `transport_unconfirmed`、未确认的 `end_actions` 或恢复编号变化引起的恢复，沿用较严的规则：设备必须一致；
- 操作员登记了现场核对。

运行时每次 tick 都会对每个处于 `recovery_check` 的阶段做这个尝试（[`runtime.py`](../../../src/growbridge/runtime.py) 的 `_follow_up`）。进程重启时还在待审的阶段也在其中，尽管它从未启动过、不算当前阶段。

退出后去哪里，取决于原来的状态：`running` 或 `paused` 变成 `paused`；`manual` 保持 `manual`，并拿到新的人工写入权；`pending_review` 仍是 `pending_review`。阶段不会直接回到 `running`：重启之后，或读回和边缘设备都确认已关泵的 `pump_off_unconfirmed` 恢复之后，它可以自己恢复（见“自动恢复”），其他情况下续跑必须由人确认。从备份恢复仍然是回到 `pending_review`。如果这期间恢复编号变过，要先重新批准安全配置，然后阶段回到 `pending_review` 重新审批。这次退回同时清除 `end_pending`：下一次启动是新的一次运行，有新的开始时间和完整的时长。退出到 `paused` 或 `manual` 的阶段保留 `end_pending`，重新运行后执行完结束动作。

## 代码与附录 B 的差异

[架构设计文档](../../diagri-agent-architecture.zh-CN.md)附录 B 的状态转换表是设计稿。代码在这几点上不同：

- 轮次在阶段启动时进入 `stage_running`，而不是在运行单获批时。审批和启动是两次调用。
- 阶段结束分成两个事件；结束动作未确认时进入 `recovery_check`。
- `switch_run_sheet` 对 `paused` 的阶段也可用。审阅期间「旧版本继续运行」这个选项并不存在。
- `revoke_approval` 只适用于 `pending_review` 的阶段。已经启动的阶段要用 `stop_stage` 停止。
- 退出 `recovery_check` 还要求关泵联锁已经解除。
- 超过最长等待时间会改变状态。如果它让阶段停止，暂停时的 `stage_waiting` 告警会被解除，因为阶段已经不在暂停状态。如果阶段继续暂停，针对到期这一条记录产生 `stage_waiting`；本来可以自己结束的暂停，还会有 `auto_resume_expired` 点名最后失败的条件。
- 研究任务里，远程作业的那一圈和用户的处置都是允许的转换，但没有调用方。

## 另见

- [架构总览](Architecture.md)
- [控制与安全模型](Control-and-Safety-Model.md)
- [Agent 一览](The-Five-Agents.md)
- [运行一轮研究](Run-a-Research-Round.md)
- [故障处理手册](Troubleshooting-Runbook.md)
- [拒绝码与事件类型](Denial-Codes-and-Events.md)
- 测试：[`tests/workflow/`](../../../tests/workflow/)、[`tests/tasks/`](../../../tests/tasks/)
