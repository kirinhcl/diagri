# 批准和启动要看轮次状态，已交付的轮次不留下运行中的阶段（设计）

**日期：** 2026-12-22 · **状态：** 团队设计（T-0138） · **分支：** `fix/round-state-gates`（从 `origin/main` e924be03 开）

## 为什么

批准和启动只看阶段，不看轮次；一轮能收的运行单也没有上限。所以只有一个阶段的轮次可以收两份运行单：第一个阶段结束后轮次进入数据核验，第二个阶段仍能启动，并一直运行到报告发布、轮次变成 `delivered`。这时 `store.active()` 不再返回它，执行器停止管理它，它却还持有阶段权和养护权，并让这台设备上的其他启动都得到 `device_busy`（设备级保护规则不受影响）。

读代码时还找到两条不经过上面这个过程的路径：

- **撤回草稿后做选择。** 阶段 A 在运行时停止或撤回草稿 B，轮次就等待选择。这时选 `verify`、`redo` 或 `next`，轮次会在 A 仍运行时离开 `stage_running`。
- **草稿离开恢复核对。** A、B 都经历过一次恢复编号变化，之后只有 A 重新批准并启动。下次重启后，B 因编号旧而退回待审，`to_review` 把轮次也改成 `stage_review`，而 A 之后还会继续运行；A 结束时也不会计入 `stages_done`。

## 改成什么样

下文的“活动阶段”指 `running`、`paused`、`manual`，以及 `prior_state` 不是 `pending_review` 的 `recovery_check`（`prior_state` 为空时算活动）。重启时待审草稿也进入 `recovery_check`，它没有写入权，不算。

### 1. 批准和启动

只有轮次是 `stage_review` 且 `awaiting_choice` 为空时才放行，两者用同一个检查 `_require_round_open`，按下面的顺序判断：

| 轮次 | 结果 |
| --- | --- |
| `delivered`、`aborted` | 拒绝 `round_already_ended`（已有） |
| 其他状态，等待选择 | 拒绝 `round_awaiting_choice` |
| `designing`、`stage_running`、`data_verification`、`analysis` | 拒绝 `round_not_in_review` |
| `stage_review`，没有等待选择 | 放行 |

检查紧跟在阶段状态检查之后，先于审批检查和任何交权；已在运行的阶段再次收到启动请求，照旧返回当前状态。

检查做两次，第二次与写入在同一个事务里：

- `approve`：事务里的第一步重新读轮次并检查。
- `start_stage`：交还旧写入权时会等待，轮次可能在此期间改变。`Plan` 新增可选的 `check` 钩子，`_commit` 在事务开头、任何写入之前运行它。它还再查一次这台设备上有没有另一个活动阶段（`device_busy`）：不同轮次的两份启动可以同时通过早期检查，先启动的那个随后暂停或进入恢复核对时不再持有阶段权，控制服务不会拦住第二个。被拒时，`_apply` 收回新发的权；请求在收回期间被取消，也要先全部收回，再让取消生效。

只有启动会让一个不活动的阶段变成活动的，所以只有它需要这个设备检查：

- 恢复、交回、接管、换运行单的起点本来就是活动阶段，活动阶段的数目不变；它们也不能因此被拒绝，否则阶段会变得不能管。
- 离开恢复核对：活动的阶段回到 `paused` 或 `manual`（或退回待审），草稿回到待审，都不增加活动阶段。

启动在交还旧养护权之后才被拒时，上一个阶段的行里会留下一个已失效的养护权编号，养护不会自己恢复。因此 `start_stage` 失败时，对编号已失效的持有者调用已有的 `drop_care`（与 `abort_round` 相同），下一次 `restore_care` 会重新发放。编号仍有效的不动。

各种情形：

- 停止后等待选择：先选择，再批准或启动。`redo` 和 `next` 之后轮次是 `stage_review`，放行。
- 恢复编号变化后退回待审的阶段：轮次随之回到 `stage_review`，可以重新批准和启动。
- 恢复、交回（包括同时续批）、换运行单、停止、接管、现场检查、恢复核对：**不加**轮次检查。已经启动的阶段必须始终能管、能停。
- 自动恢复：轮次未结束时不变。轮次已结束时系统不自动恢复，`auto_resume_reason_for` 返回空，拒绝用已有的 `not_auto_resumable`；阶段保持暂停和养护，由操作者恢复或停止。

### 2. 有活动阶段时，轮次不能走的步

| 轮次的变化 | 有活动阶段时 |
| --- | --- |
| 选择 `redo`、`next`、`verify` | 拒绝 `round_stage_live`；`awaiting_choice` 保留，那个阶段结束或停止后再选 |
| 快照冻结 → `analysis`，报告发布 → `delivered` | 不走。`require_round` 在生成快照或报告之前拒绝（`round_stage_live`）；`mark_round` 在事务里再查一次，事件记为 `dropped` |
| `to_review`（阶段离开恢复核对） | 轮次里还有另一个活动阶段时，轮次不动 |
| 阶段正常结束、停止、过期停止 | 照旧，不拒绝：停止和结束从不等待轮次 |
| 中止轮次（包括选择 `abort`） | 不拒绝：先交还所有写入权，再停止所有阶段。交权会等待，已在途中的启动或恢复可能在此期间保存新的权，所以每次交权之前重新读这一轮的阶段，直到没有未交还的权，然后不再等待，直接进入事务 |

不采用“先替操作者结束阶段再推进轮次”：由报告发布去停下一个正在运行的阶段，等于让模型角色间接控制设备。

`redo` 另加一条：`stages_done` 已经达到 `max(阶段总数, 1)` 时拒绝，用已有的 `no_next_stage`（它的文字正是“已经是最后一个阶段，请进入数据核验”）。否则轮次回到待审却不能再收运行单，只剩中止一条路。

### 3. 第二道屏障：`store.active()` 跟着阶段走

`active()` 改为：活动阶段不论轮次状态都返回，并排在前面；没有活动阶段时，规则与今天相同（未结束轮次里最近启动的阶段）。`started_at` 仍必须有值，同类里取最近启动的。退回待审的阶段和已结束的阶段不因此在已结束的轮次里重新出现，所以交付后养护停止的行为不变。

对服务器旧数据的影响：如果库里有一个活动阶段属于已结束的轮次，部署重启后它进入恢复核对，执行器重新看到它，条件满足后转为暂停并恢复养护（会按它的养护规则写设备），在收件箱里等人处理。它不会自动恢复运行。暂停时间超过运行单的最长等待时，按运行单的 `on_expiry` 处理，与平时相同。没有这种数据时行为不变；不迁移数据。部署前先只读查询一次是否有这样的阶段。

坏数据上的出路：停止、接管、交回都可用；未结束的轮次还可以中止。已交付的轮次照旧不能中止（`round_already_ended`），停止那个阶段即可。

### 4. 运行单上限

只在新建阶段时检查（`_add_stage`，与插入同一事务，在任何写入之前；排在实验编号和运行单版本的检查之后，那两种错误照旧先报）：

> 这一轮未结束的阶段数（不是 `ended`、`stopped`）≥ `max(阶段总数, 1) − stages_done` 时，拒绝 `round_stages_full`。

- 重做不多占名额：停止的阶段不计，`redo` 不增加 `stages_done`，所以正好空出一个。`next` 让 `stages_done` 加一，跳过的阶段用掉一个名额。
- 给已有的待审阶段提交新版本不受限制。
- 阶段列表为空的旧协议按一个阶段算，与阶段结束时的处理一致。
- 旧数据里多出的草稿保留，操作者可以停止它们。轮次离开 `stage_review` 后它们不能启动。

planner 看到的是工具错误，模型只读英文消息，所以消息里要写出下一步：

```text
denied (state): round R already has a run sheet for every stage it has left (N in the protocol); to change one, file a higher version for the same stage id: S1, S2
```

没有未结束的阶段时，去掉分号后的半句，改为说明各阶段都已完成。运行单不保存，轮次和阶段都不变。

### 5. 新的拒绝原因

粗码都是 `state`，都有操作建议：

| 原因 | 参数 | 中文文字和建议 |
| --- | --- | --- |
| `round_not_in_review` | `round_id`, `state` | 这一轮现在是“{state}”，不能批准或启动阶段。／ 等这一轮回到“阶段审阅中”再操作；不再需要的草稿可以停止。 |
| `round_awaiting_choice` | `round_id`, `stage_id` | 有一个阶段停止了，这一轮在等你选择下一步。／ 先在轮次页面选择重做、下一阶段、进入数据核验或中止。 |
| `round_stage_live` | `round_id`, `stage_id`, `state` | 这一轮还有一个阶段没有结束（{state}）。／ 先让那个阶段结束或停止，再继续。 |
| `round_stages_full` | `round_id`, `stage_total` | 这一轮剩下的每个阶段都已经有运行单。／ 要修改，请给原来的阶段提交更高版本的运行单。 |

`round_not_accepting_run_sheets` 不改。同一轮里另一个阶段在运行时，启动现在先得到 `round_not_in_review`；不同轮次之间仍是 `device_busy`。

## 预计修改的文件

代码：

- `src/growbridge/workflow/service.py`：启动的两次检查、失败后的养护处理、`_commit` 运行 `check`、已结束轮次不自动恢复。现有 764 行，上限 800。
- `src/growbridge/workflow/service_approval.py`：批准的检查。
- `src/growbridge/workflow/service_rounds.py`：`_require_round_open`、选择的限制。
- `src/growbridge/workflow/service_design.py`：运行单上限。
- `src/growbridge/workflow/store.py`：`live_in_round`、`active`、`round_effect` 的 `to_review`、`mark_round`。现有 746 行，上限 800。
- `src/growbridge/workflow/store_plans.py`：`Plan.check`。
- `src/growbridge/workflow/denials.py`、`src/growbridge/denial_codes.py`：四个原因。
- `src/growbridge/agents/handlers_common.py`：`require_round`。
- `src/growbridge/web/workbench/i18n/denials.en.js`、`denials.zh.js`。

文档（两种语言同一提交）：`docs/wiki/en/` 和 `docs/wiki/zh-CN/` 下的 `Workflow-and-State-Machines.md`、`Run-a-Research-Round.md`、`Denial-Codes-and-Events.md`、`API-Reference.md`；另加 `changelog.d/fix-round-state-gates.md`。

测试：新文件 `tests/workflow/test_workflow_round_gates.py`、`tests/workflow/test_workflow_active_stage.py`、`tests/executor/test_executor_closed_round.py`、`tests/dispatch/test_dispatch_round_stage_live.py`；用 `scripts/export_message_codes.py` 重新生成 `tests/web/fixtures/message-codes.json`。

用临时补丁把主要规则（批准和启动的早期检查、选择、上限、`to_review`、`mark_*`、`active()` 不看轮次）套在现有测试上试跑过一次：Python 3.14，7215 通过，18 失败。失败原因只有两种，都出在测试的准备步骤。需要调整的文件：

- 一个阶段的协议收了两份运行单，应改用两个阶段的协议：`tests/workflow/` 下的 `test_workflow_denial_reasons.py`、`test_workflow_experiment_owner.py`、`test_workflow_experiment_round.py`、`test_workflow_protocol_started.py`；`tests/export/` 下的 `test_export_readiness.py`、`test_export_bundle.py`；`tests/workbench/test_workbench_names.py`；`tests/dispatch/` 下的 `test_dispatch_task_binding.py`、`test_dispatch_report_round.py`。
- 阶段还在运行就手工改了轮次状态，应先结束阶段：`tests/dispatch/` 下的 `test_dispatch_snapshot_scope.py`、`test_dispatch_snapshot_hash_thread.py`、`test_dispatch_researcher.py`。
- `test_workflow_denial_reasons.py` 的 `device_busy` 用例改为两个轮次。
- `test_workflow_rounds.py` 的一个失败来自试验补丁本身（它抛错，正式实现是丢弃事件），预计不用改。

试跑没有覆盖事务里的第二次检查、养护处理、活动阶段优先的排序和已结束轮次不自动恢复。

## 测试计划

先写测试，用模拟时钟、模拟控制服务和模拟 AC5。

批准和启动：

1. 逐个轮次状态测批准和启动，核对原因和参数；被拒后阶段、审批和写入权都不变，也没有交权。
2. 停止后等待选择时，批准和启动另一份草稿都被拒；选 `redo`、`next` 后放行。
3. 恢复编号变化后，重新批准并启动仍可用。
4. 启动等待交权时撤回另一份草稿：启动被拒，新发的权收回，上一阶段的养护在 `restore_care` 后恢复。上一阶段的养护权仍有效时不清除。
5. 同一阶段的两个启动请求同时到达，仍都得到同一个运行中的阶段。

轮次的变化：

6. A 处于每一种活动状态时撤回 B：`redo`、`next`、`verify` 被拒，`awaiting_choice` 保留；`abort` 可用；A 停止后可以选择。
7. 上面“草稿离开恢复核对”的整个过程：轮次保持 `stage_running`，A 结束后正确计数。两个阶段都因编号变化退回待审时，不论先后，轮次最后是 `stage_review`。
8. 有活动阶段时，冻结和发布工具都被拒，且没有生成快照、报告；直接调用 `mark_*` 时事件记为 `dropped`，轮次不变。待审草稿的恢复核对不挡。
9. 阶段都已完成时 `redo` 得到 `no_next_stage`，`verify` 可用。

坏数据（直接改库造出 `delivered`、`data_verification` 加活动阶段）：

10. `active()` 对每种活动状态都返回该阶段；待审、草稿的恢复核对和已结束阶段在已结束轮次里不返回；活动阶段排在 `started_at` 更晚的已结束阶段之前；释放过温室的行为不变。
11. 停止、接管、交回、暂停、人工恢复、换运行单都可用；`data_verification` 的轮次可以中止。
12. 执行器用模拟 AC5：已交付轮次里的运行阶段继续按运行单写，到时执行结束动作；重启后停在暂停，有养护，不自动恢复。

运行单上限：

13. 一、二、三个阶段的协议：到上限拒绝，停止并 `redo` 后可再交一份，`next` 后名额正确，新版本不受限，空阶段列表按一个算。
14. planner 通过 `save_plan_draft` 超限时，收到的文字含原因和可修改的阶段编号，且没有保存任何东西。

其他：四个原因的登记、两种语言和夹具测试；`tests/docs/`；`service.py` 和 `store.py` 不超过 800 行。交错的顺序用替换模拟控制方法的办法固定（同 `test_workflow_late_handover.py`），不靠时间；收回写入权时的取消另有测试，在 3.11 上也运行。中止与启动、恢复交错，以及不同轮次的两份启动交错，各有测试，其中中止与启动的交错也用真实的控制服务和模拟 AC5 测。

## 不包括

- 不改阶段页面的按钮：不能批准时按钮仍在，点击后显示上面的说明。
- 不自动停止或删除旧数据里多余的草稿，不修正旧轮次的 `stages_done`。
- 不改交付后养护停止的规则，也不改控制服务的写入权规则。
- 不修正旧数据里同一台设备上已有的两个活动阶段：两个都可以停止，停掉一个即可。

## 决定

1. 批准和启动只在 `stage_review` 且没有等待选择时放行；检查与写入在同一个事务里。
2. 批准与启动用同一条件：前一阶段运行时不提前批准后一阶段，那时还没有前一阶段的结果。
3. 有活动阶段时，拒绝选择、冻结和发布；不替操作者停止阶段。停止、结束和中止不因此被拒。
4. 另一个活动阶段存在时，`to_review` 不移动轮次。
5. `active()` 先看阶段，再看轮次，作为第二道屏障；待审和已结束的阶段不因此回来。
6. 已结束轮次里的活动阶段可以人工恢复、接管、交回和停止，但系统不自动恢复。
7. 上限按未结束的阶段和 `stages_done` 计算；停止的不计，新版本不计；空阶段列表按一个算。
8. 阶段都已完成时不能选 `redo`。
9. 新增四个原因，其余复用 `round_already_ended`、`no_next_stage`、`not_auto_resumable`。
10. 不迁移旧数据；部署前只读查询一次。
11. 启动在写入的事务里再查一次设备上有没有另一个活动阶段；其他路径不加这个检查，因为它们不会增加活动阶段。
12. 中止轮次在每次交权之前重新读阶段，直到没有未交还的权；未保存的变更所发的权，请求被取消也要全部收回。
