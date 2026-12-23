# 操作员随时能关泵，未确认的关泵有人管（设计）

**日期：** 2026-12-22 · **状态：** 团队设计（T-0229、T-0230） · **分支：** `fix/operator-pump-off-always`（从 `origin/main` 18ba0a8f 开）

## 为什么

人的关泵已能通过联锁（见 `2026-12-22-pump-off-through-interlock-design.md`），但仍要先有写入权。阶段转入 `recovery_check` 时会收回接管的写入权；没有接管的阶段、没有手动会话的空闲温室本来就没有。这些时候操作员关不了泵。另外，没有联锁时，人的关泵若没有得到确认，不会置上联锁，也没有谁重发；没有活动阶段时，留下的未知结果连现场核对的入口都没有。

## 选哪条路

| | (a) 新增“只许关泵”的写入权 | (b) 控制服务的专用入口，不需要写入权 |
| --- | --- | --- |
| 授予与收回 | 每个状态、重启、交接、换恢复编号都要管，漏一处就又关不了泵 | 没有可丢失的东西 |
| 安全模型 | 与“同时只有一个普通控制者”并存，要加例外 | 与联锁、看门狗同类：只写水泵、只写关 |

选 (b)。但不直接用 `pump_off(trigger="operator")`：那条路确认后会解除联锁、结清未知动作、丢弃边缘端预存的关泵，还写 `pump_off` 事件，会打乱阶段自动恢复的证据。人的关泵继续**什么都不解除**。解除由执行 Agent 自己那次确认的关泵完成，通常只晚一个 tick。

## 控制服务的新入口

`ControlPort.operator_pump_off(request)`，请求只有 `request_id`、`operator`、`trigger`、可空的 `stage_id` 和 `experiment_id`。没有通道、数值和写入权编号，所以它写不了别的。`operator` 为空则拒绝。实现放在 `control/sending.py`，`control/service.py` 不增行。

1. 同一 `request_id`、同一操作员再来，返回原记录；换了操作员按编号重用拒绝。阶段和触发来源不参与比较，因为重试时它们可能已变。
2. 检查：控制已启用、本机是登记主机、服务已启动完成。写入权、联锁、旧传输、未知结果、读数是否过期都不查。
3. 作废或结束所有已接受的浇水（`_end_cycle(..., waiting=True)`，代码 `pump_off_command`）。
   通过第 2 步的每次按键都记一条控制事件 `pump_off_command`，带被它结束的浇水编号（可以为空），没有连接时也记。按下时已经到期、还没开泵的自动浇水，不论是否已被接受，都不再启动，记为 `not_run`，重启后也一样；人仍可补做。判断看事件时间是否在到期时刻到准点窗口结束之间，或某次尝试是否被关泵结束；读完设备后、紧接着启动之前再查一次；那时窗口已过就不再启动，窗口之后、启动之前的按键也记为 `pump_off_command`。到期之前的按键不影响它；联锁、看门狗、保护规则作废的仍会重试。不是操作员按下的关泵结束的，照样不再启动，但发 `auto_irrigation_missed`。
4. 没有连接：以 `no_live_link` 拒绝，不留动作记录。第 3 步已经做了，所以等待中的浇水不会再开泵。
5. 存记录：写入权 0、种类 `protection`（与 `pump_off()` 的记录同形），带操作员。`supersedes` 指向此刻正在运行的浇水；没有就指向最近一个未结清的水泵动作。这样联锁仍能追到原来那次浇水，不丢掉它自动恢复的证据。
6. 以紧急级进闸门，只等已在途中的那一次写入。在闸门内再查第 2 步和连接，不满足就作废记录并拒绝。然后经 `_send` 写一次并回读。

不进闸门的做法（联锁那条路）会与途中的开泵交错，操作员看到的“已确认”就不可靠，所以选紧急级。

## 未确认的关泵

`_send` 的 `finally` 里，凡是**人的关泵**没有得到确认（`failed`、`unknown` 或途中被取消），除了已有的 `last_pump_off_id()` 指向它，再调用 `_set_interlock(request_id)`。判断用记录：水泵、`level` 0、无插座号，且种类是 `manual`/`hand`，或写入权为 0 并带操作员。`/wb/manual/pump` 走的旧路因此也一样。这段没有 `await`，取消时也执行。

- 置联锁发生在这次关泵**结束时**。所以途中即使执行 Agent 的关泵得到确认并解除了联锁，也会重新置上。
- 下一个 tick 起，执行 Agent 按现有规则重发，直到自己的关泵得到确认；旧传输已停时，那次确认解除联锁并结清这个未知动作。没有活动阶段时同样如此。连接断开时发不出，连上后继续。
- 根本没有发出的关泵（被拒绝）不置联锁。连上后若读到泵开着，由看门狗关。

**对阶段的影响。** 按键失败本身不转移阶段状态：

| 之后 | 阶段 |
| --- | --- |
| 执行 Agent 下一次关泵得到确认 | 联锁解除，日程继续。今天则是未知结果使运行中的阶段暂停，要人恢复 |
| 执行 Agent 的关泵也未确认 | 报告 `PUMP_OFF_UNCONFIRMED`，活动阶段转入 `recovery_check`。这是对的：不知道水泵是否关着，就不该继续日程 |
| 结果恰好在同一个 tick 的联锁步骤之后到达 | 可能仍按未知结果暂停，与今天相同，由人恢复 |

离开 `recovery_check` 的规则不改：联锁解除且设备相符后转为暂停；只有追得到同一次浇水、边缘端也报告已关时才自动恢复；否则由人恢复，或做现场核对。没有浇水时的失败按键没有这种证据，等人处理。

## 谁可以用，走哪个路由

- 新路由 `POST /wb/pump/off`，请求体只有 `request_id`，作用于本机控制的温室。挂 `operator`，不挂 `fresh`，也不限现场入口：远程今天就能关泵，保持不变。
- 多用户时，温室的持有者和管理员可以用；其他操作员以 `not_lock_holder` 拒绝。管理员本来就能紧急暂停和停止别人的阶段，这里同理。单用户时，任何登录的操作员都可以。
- 模型身份在路由和服务两处被拒绝；不新增模型工具。
- 已有的 `POST /wb/greenhouses/{id}/devices/pump/off` 地址不变，改走同一服务，不再要求手动会话或接管，也对管理员开放。温室不由本机控制时照旧拒绝。
- `POST /wb/manual/pump` 不变，仍要接管的写入权。
- 路由都用 `asyncio.shield`，浏览器断开不会中断关泵。

工作流层新文件 `workflow/operator_pump_off.py` 负责身份检查和给记录加上下文：设备上有已开始且未结束的阶段，就记它的编号；按键人正开着手动会话时，触发来源为 `hand:<会话>` 并列入会话的写入；是接管人则为 `manual`；其余为 `operator`。查不到上下文时照样关泵，只是不带这些信息。

| 状态 | 现在 | 改后 |
| --- | --- | --- |
| 空闲、待审、已结束或停止 | 无手动会话就拒绝 | 发出 |
| 手动会话、已接管 | 发出 | 发出 |
| 运行、暂停、`recovery_check` | 拒绝 | 发出；不接管，不改阶段状态 |
| 设备测试进行中或未恢复 | 拒绝 | 发出；水泵测试的浇水提前结束。按键得到确认时测试照常收尾；没有得到确认时联锁置上，灯光或排风测试若在执行 Agent 自己的关泵得到确认之前写回原来的设置，会被拒绝（`restore_failed`），要由人重试 |
| 刚重启，启动未完成 | 拒绝 | 仍拒绝（`still_starting`）：此时正在判断旧传输是否已停 |
| 没有连接、控制未启用、不是登记主机 | 拒绝 | 仍拒绝；没有连接时先作废等待中的浇水 |

两个人同时按，各有一条记录，依次发出。反复按，每次都是新编号、新写入，都无害。

## 操作员看到什么

- **设备面板**：关泵按钮始终在，包括没有手动会话、被别的状态挡住、状态读不出时。
- **阶段页**：待审、运行、暂停、接管、`recovery_check` 都有关泵按钮；保留现有的确认框。单用户没有温室页，所以结束和停止的阶段页也显示。
- 阶段页的关泵每次用新的 `request_id`，不复用“没收到回答”的旧编号；否则再按一次只会取回旧记录，并没有再关。
- 收到回答之前，两处都写明正在发送关泵。没有回答的请求最多扣住下一次按键 3 秒：设备面板把这几秒里的按键合并成再发一次，阶段页的按钮到时恢复可用。较早请求的迟到回答不取代较新的结果。
- 设备面板的结果写在一行单独的状态文字里，刷新面板不清掉它；阶段页写在操作记录里：

| 结果 | 文字 |
| --- | --- |
| 已确认 | 回读显示水泵已关。 |
| 未确认 | 没有确认水泵已关，水泵可能还开着。连接正常时系统会自动重复关泵。请到现场查看水泵。 |
| 被拒绝 | 没有发出关泵，后接服务器给的原因。 |
| 没有回答 | 没有收到结果，不知道水泵是否已关。可以再按一次；请到现场查看水泵。 |

## 预计改动的文件（开发者的 claims）

- `src/growbridge/ports.py`、`src/growbridge/sim/control.py`
- `src/growbridge/control/sending.py`、`control/service_checks.py`、`control/rights.py`
- `src/growbridge/workflow/operator_pump_off.py`（新）、`workflow/hand_control.py`
- `src/growbridge/workbench/device_writes.py`（新）、`workbench/api.py`、`workbench/devices.py`、`workbench/greenhouses.py`
- `src/growbridge/web/workbench/stage-rules.js`、`pages/stage-actions.js`、`pages/greenhouse-devices.js`，`i18n/` 下的 `en.js`、`zh.js`、`devices.en.js`、`devices.zh.js`
- `tests/control/`：`test_control_operator_pump_off.py`（新）、`test_control_persons_pump_off.py`、`test_control_rights.py`、`test_fake_control_port.py`
- `tests/executor/test_executor_operator_pump_off.py`（新）
- `tests/workflow/`：`test_operator_pump_off.py`（新）、`test_hand_control_writes.py`、`test_hand_control_interlocks.py`
- `tests/workbench/`：`test_workbench_operator_pump_off.py`（新）、`test_workbench_devices.py`、`test_workbench_reauth_guard.py`
- `tests/web/`：`greenhouse-devices.test.mjs`、`stage-page.test.mjs`、`stage-rules.test.mjs`
- `docs/wiki/en/` 与 `docs/wiki/zh-CN/` 下的 `Control-and-Safety-Model.md`、`Manual-Takeover-and-Irrigation.md`、`Troubleshooting-Runbook.md`、`Denial-Codes-and-Events.md`、`API-Reference.md`、`Glossary.md`
- `changelog.d/fix-operator-pump-off-always.md`

`workbench/api.py` 已有 799 行：先把 `_write_routes`、`manual_stage`、`action_request` 原样移到 `device_writes.py`，新路由也放那里。`control/service.py`、`workflow/service.py` 和 `executor/` 不改；没有新的拒绝码。

`API-Reference.md` 和 `Denial-Codes-and-Events.md` 正由 PR #167 修改。`tests/docs/test_docs_routes.py` 要求新路由写进参考页，所以本 PR 在 #167 合并后再并入 `main`、改这两页。

安全模型页除上述行为外，再补 PR #165 合并后不完整的两处：阶段或空闲写入权读不出时，或某次报告、另一条规则失败时，保护规则也照样评估；阶段读不出时，未确认的关泵在之后的 tick 才报告。

## 测试计划（先写测试，用模拟 AC5）

控制服务：

1. 没有任何写入权时发出并确认；联锁中、旧传输未停、有未知动作、读数过期时也发出。
2. 确认后联锁、未知动作、边缘端预存的关泵都不变，没有 `pump_off` 事件，`pump_off_clearance` 不因此成立。
3. 启动中、控制未启用、不是登记主机、操作员为空：拒绝，不写设备，没有记录。没有连接：同上，并且等待中的浇水作废、从不开泵。
4. 排在普通写入之前，等途中的写入结束。排队时连接断开则作废。浇水途中按下，浇水提前结束。
5. 同一编号只写一次；两个编号写两次；别人重用编号被拒绝。
6. `fail_off`、`reject_keys`、`lose_replies` 和途中取消：联锁置上，`last_pump_off_id()` 指向它。新入口、`manual`、`hand` 各测。`stage`、`care`、`test` 的关泵行为不变。取消用事件同步，不用 sleep，CI 在 3.11 和 3.13 上都跑。
7. 途中执行 Agent 的关泵确认并解除联锁，随后人的关泵未知：联锁重新置上。
8. 浇水途中按下，两次关泵都失败：联锁经 `supersedes` 追到这次浇水，边缘端报告后证据成立。

执行 Agent：

9. 没有阶段：未确认后下一个 tick 重发；确认后联锁解除、动作结清；未确认则继续。旧传输未停时联锁保留。
10. 运行中的阶段：重发确认则不暂停、日程继续；重发也失败则转入 `recovery_check`，之后按现有规则离开。

工作流与路由：

11. 上面状态表的每一行；`recovery_check` 由真实的未确认关泵进入。阶段状态、写入权和手动会话都不变。
12. 持有者、管理员、其他操作员、模型令牌、未登录；单用户和多用户；现场和远程入口；登录超过重新验证时限仍可关泵（加入 `NEVER_WAITS` 表）。
13. 手动会话中的关泵仍列在会话写入里；上下文读取失败时照样关泵。

网页：每个状态都有按钮；四种结果的文字；刷新后文字仍在；没收到回答后再按，用的是新编号。

## 不包含

- 空闲温室的现场核对入口，以及没有阶段时联锁长期不解除的提醒。水泵一直无法确认时，执行 Agent 会一直重发。
- 阶段、养护、设备测试和保护规则自己的关泵未确认时是否置联锁。
- 没有持有温室的普通操作员关泵。
- 设备测试收尾时写回测试前的水泵设置；若因此开泵，由看门狗关。

## 决定

1. 人的关泵走控制服务的专用入口，不需要写入权，也不新增写入权；它只能关水泵。
2. 它确认了也不解除任何东西，不算自动恢复的证据。
3. 只有启动未完成、控制未启用、不是登记主机、没有连接会拒绝它；没有连接时也先作废已接受的浇水。
4. 它以紧急级进闸门，只等途中的那一次写入。
5. 人的关泵只要已发出而未确认，就在结束时置上联锁，由执行 Agent 重发到自己的关泵得到确认。
6. 按键失败本身不转移阶段状态；执行 Agent 的关泵也未确认时才转入 `recovery_check`，离开的规则不变。
7. 本机温室的持有者和管理员可以用（单用户时为任何操作员）；远程可用，从不要求重新验证，模型不可用。
8. 每次按键都是新的请求编号。
9. 两个任务合为一个 PR，未确认处理和新入口分开提交：入口放宽后更容易遇到未确认的关泵，两者应一起上线。
