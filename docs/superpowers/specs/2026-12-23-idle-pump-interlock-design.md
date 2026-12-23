# 空闲温室的关泵联锁：现场核对与提醒（设计）

**日期：** 2026-12-23 · **状态：** 团队设计（T-0242） · **分支：** `feat/idle-pump-interlock`（从 `origin/main` 26d1a0f4 开）

## 为什么

关泵没有得到确认时会置上关泵联锁。有阶段时，阶段转入 `recovery_check`，有紧急提醒，也能记录现场核对。温室空闲时两样都没有：执行 Agent 一直重发关泵，没有人知道，也没有入口能解除。另外，阶段、养护、设备测试和保护规则的关泵没有得到确认时不置联锁，没有谁负责重发，空闲时留下的未知结果也没有人能结清。

## 前提：PR #170 先合并

本设计建立在 `fix/operator-pump-off-always`（PR #170）上：`operator_pump_off`、`/wb/pump/off`、`control/sending.py` 里“人的关泵未确认就置联锁”、`workbench/device_writes.py`、每个状态都有的关泵按钮。**#170 合并后，本分支先并入 `main` 再开发。** 其他打开的 PR 不是前提，但 #172 也改 `runtime.py`，#174 也改 `known-codes.json`，后合并的一方处理冲突。

## 现在能做什么

在 #170 的代码上读代码并用模拟 AC5 跑过。联锁置上后：

| 状态 | 人能做的 | 联锁怎样解除 |
| --- | --- | --- |
| 阶段 `running` | 关泵、暂停、停止、接管；现场核对被拒绝（`onsite_check_not_open`） | 下一个 tick 执行 Agent 的关泵得到确认就解除；没有确认则转入 `recovery_check` |
| `recovery_check`（`paused`、`manual` 也接受核对） | 关泵、现场核对 | 核对**立即**解除，**不看回读**。模拟中水泵读作“开”时核对仍被接受；下一个 tick 看门狗关泵，未确认则重新置联锁 |
| 空闲，手动会话中 | 关泵、交还、再次接手；调光、排风、风扇、开泵和设备测试都以 `interlock` 拒绝 | 只能等执行 Agent |
| 空闲，没有会话；阶段已结束或停止 | 关泵；现场核对被拒绝 | 只能等执行 Agent |
| 只有待审阶段 | 关泵；启动以 `pump_unconfirmed` 拒绝，现场核对被拒绝 | 只能等。服务重启会使它转入 `recovery_check`，这才有核对入口 |

空闲时有两种情况等不到解除：

- **旧传输没有确认停止。** 关泵次次得到确认，联锁仍在。只有启动和恢复编号改变时才重新询问旧传输，所以要重启，而且那次要问到“已停”。
- **设备不回答或拒绝写入。** 回读一直显示水泵关着、手动模式，但关泵写入没有回答，结果次次未知；重启也没用。

模拟中空闲联锁持续 100 次 tick，没有任何关于水泵的提醒。

## 一、空闲温室的现场核对

沿用已有的 `ControlPort.onsite_check`，不另设解除联锁的办法。新文件 `workflow/idle_onsite_check.py` 只负责“谁、何时、看到了什么”，全部通过后才调用它。

**谁、从哪里。** 与阶段的现场核对相同：只限操作员；多用户时必须是温室的持有者（管理员不持有也不行，没人持有时先锁定），单用户时为任何登录的操作员。现场和远程入口都可以，不要求重新验证，因为已有的入口就是这样，核对的人可能在帐篷旁用手机。模型在路由和服务两处被拒绝，不新增模型工具。

**按顺序检查，任何一条不满足就拒绝，什么都不改：**

1. 身份和持有者；温室由本机控制。
2. 设备上没有已开始且未结束的阶段。有的话拒绝（`onsite_check_use_stage`，带阶段编号），去阶段页核对。只有待审、已结束或已停止的阶段时算空闲；手动会话中也可以。
3. 没有正在进行的设备测试，也没有正在进行的浇水。未恢复的测试不挡：它的重试正需要先解除联锁。
4. 有东西可核对：联锁置上，或有结果未知的动作，或旧传输没有确认停止。都没有则拒绝（`onsite_check_nothing_open`）。后两项一并开放，因为这次核对本来就结清它们，空闲通道被未知结果挡住时今天同样没有入口。
5. **此刻向设备重新读一次**（`read_state`，不用缓存的状态），必须同时读到水泵插座是关的、模式是手动：

| 读到 | 结果 |
| --- | --- |
| 关，手动模式 | 接受 |
| 开 | 拒绝 `onsite_pump_on`：先关泵；拔掉水泵电源不会让插座读作关 |
| 状态里没有水泵插座或模式 | 拒绝 `onsite_pump_unread` |
| 不是手动模式 | 拒绝 `onsite_pump_not_manual`：控制器的定时可能再开泵 |
| 没有连接或读取失败 | 拒绝 `state_unreadable`（已有）：连上后执行 Agent 会先自己关泵 |

6. 读完后，第 1 到 4 条再查一次，然后调用 `onsite_check`。从再查到清标志之间没有 `await`，中间插不进别的写入。

阶段的核对不要求第 5 条，所以空闲时只会更难解除，不会更容易。阶段的核对这次不改。

**记录什么。** 仍是控制事件 `onsite_check`，带操作员、说明（必填，1 到 500 字，去掉首尾空白）和时间；`onsite_check` 加一个可空参数 `seen`，空闲核对用它把读到的水泵开关、模式和读取时间一起写入事件。阶段的核对不传，事件与今天相同。多用户时温室记录另加一条 `onsite_check`。没有阶段，所以没有阶段历史和干预记录。

**生效后。** 与阶段的核对完全一样：联锁解除、未知动作结清、旧传输记为已停止、边缘端丢掉预存的关泵。它不给任何写入权，不开始也不恢复任何阶段；空闲养护在下一个 tick 照原有条件恢复。它不是 `pump_off_clearance` 的证据。只有待审阶段正在 `recovery_check` 时，该阶段照原有条件回到 `pending_review`，仍要人启动。

**之后水泵又读作开。** 联锁解除后看门狗恢复工作：下一次状态显示泵开着，就用 `pump_off` 关泵并发紧急提醒 `pump_unexpected`；没有确认则重新置联锁，执行 Agent 继续重发，超过时限再发下面的提醒，要重新核对。核对时若有一次关泵正在途中，它之后以未确认结束，也会重新置上联锁。

**路由。** 新文件 `workbench/onsite_check.py`，作用于本机控制的温室，单用户和多用户同一地址：

- `GET /wb/onsite-check`：`open`、`interlocked`、`unsettled`（个数）、`transport_stopped`、`stage_id`（该去哪个阶段页，可空）。权限与核对相同，不读设备。
- `POST /wb/onsite-check`，请求体只有 `note`。挂 `operator`，不挂 `fresh` 和 `on_site`；用 `asyncio.shield`。

**页面。** 一个共用组件 `pages/idle-onsite-check.js`：`open` 为真时显示原因、说明输入框和“记录现场核对”按钮，写明“请先到现场看过水泵”；否则什么都不显示。放在两处：设备面板（多用户），以及待审、已结束、已停止的阶段页（单用户没有温室页）。查询因不是持有者被拒绝时不显示，其他错误照常显示。

## 二、联锁长时间不解除的提醒

新文件 `runtime_interlock.py`，在每个 tick 的阶段提醒之后运行，执行 Agent 那一步或阶段提醒失败也照样运行。它只读联锁标志和提醒簿，不写设备，不经闸门。

- **何时：** 联锁连续置上满 60 秒（单调时钟）。执行 Agent 正常一两个 tick 就能解除；60 秒够一次短暂重连，又不会让可能开着的水泵长时间没人知道。重启后重新计时，已打开的提醒保持打开。
- **级别：** `critical`。种类和代码为 `pump_interlock_held`，没有参数，属于设备，温室持有者和管理员看得到。没有人持有时只有管理员看得到。
- **不重复：** 已有打开的紧急 `stage_waiting`（阶段在 `recovery_check`）时不发；已发出的也关闭，因为阶段那条已经说明要核对。那条关闭而联锁仍在时，只要已满 60 秒就立即发出。已结束阶段的养护期没有 `stage_waiting`，所以照发。
- **每次只发一条：** 打开后不再每个 tick 写入，也不重复通知。
- **何时关闭：** 读到联锁已解除，不论是关泵得到确认还是现场核对。联锁标志读不出来时，不发也不关，计时保留。
- `pump_unexpected` 可以同时打开：它说发生过什么，这条说现在还没有解除。

文字：“关泵联锁已持续一分钟以上，不能确认水泵已关。”处理：“请到现场看水泵。水泵还开着就切断它的电源。连接正常时系统会继续关泵；确认水泵已关而联锁仍在时，记录现场核对。”

## 三、其他没有得到确认的关泵

模拟中，阶段、养护和设备测试写入权下的关泵在没有回答或发送时断线后，结果未知，联锁不置，设备恢复正常后也没有谁重发或结清；空闲时只有重启才会补上联锁。保护规则也一样，触发条件持续时每 30 秒留下一条未知动作，条件消失后就不再发。

| 关泵 | 置联锁 | 原因 |
| --- | --- | --- |
| 浇水结束时、`pump_off()`、人的关泵 | 已经置 | 不改 |
| 阶段（日程、反馈、对齐） | 是 | 今天只使阶段暂停，水泵的未知动作永远不能靠回读结清。置上后由执行 Agent 重发，确认就结清；确认不了则转入 `recovery_check` |
| 养护 | 是 | 今天该通道一直被挡，只有提醒，没有人重发。空闲养护不能写水泵，所以只涉及阶段的养护 |
| 设备测试：写回水泵原来的设置 | 是，不论写回的是什么 | 写到水泵、结果不明，就不知道水泵是否关着。测试本身仍是 `restore_failed`，由人重试或确认 |
| 保护规则 | 是 | 规则的条件一消失就不再重发，水泵可能仍开着。保护写入本身不受联锁影响 |

规则只有一条：**写到水泵通道的动作可能已经离开本机，而结果没有得到确认，就在它结束时置联锁**，包括设备拒绝、回读不符、结果未知和途中取消。两个例外：

- **自动写入 `not_sent` 时不置。** 它没有离开本机。阶段、养护和保护会自己再试，设备测试由人重试，水泵若读作开由看门狗关。若置联锁，断线瞬间的一次重试就会使阶段转入 `recovery_check`，不能再按断线自动恢复。人的关泵没有谁替他重试，所以仍按 #170 置上。
- **联锁已经置上时，自动写入不再记一条 `interlock` 事件。** 否则保护规则的关泵会顶替原来那次浇水，丢掉它自动恢复的证据。途中联锁被解除的，结束时照样重新置上。

被拒绝或作废的写入没有发出，不置。实现在 `control/sending.py`：`_send` 的 `finally` 改用这条规则，设备测试的 `restore` 也经过同一段收尾。`finally` 里没有 `await`，所以 3.11 和 3.14 的取消差异不影响它。

**看得见的变化：** 阶段的关泵结果未知时，仍在同一个 tick 暂停（`result_unknown`）；之后执行 Agent 的关泵确认就结清，人可以直接恢复，不必先核对。设备拒绝或回读不符时，执行 Agent 在下一个 tick 重发，确认则阶段继续。养护写水泵不再产生 `write_refused`（原因 `unsettled`），改由联锁和它的提醒负责；其他通道的这条提醒不变。

在临时副本里只放宽 `_send`（不含第二个例外和 `restore`），`tests/control`、`executor`、`workflow`、`workbench`、`e2e` 和 `tests/` 根目录共 3782 项通过，只有 #170 里写明“其他写入权不置联锁”的那个测试（9 组参数）失败，它要改成新规则。

## 对照安全模型

涉及 `Control-and-Safety-Model.md` 的这些节，两种语言一起改：

| 节 | 改什么 | 规则为什么仍成立 |
| --- | --- | --- |
| What is checked, twice | 不改检查，只核对文字 | 不新增写入，也不新增写入权 |
| Read-back and result unknown | 水泵的未知动作会置联锁，由确认的关泵结清；空闲时也能现场核对；养护提醒不再涉及水泵 | 仍不凭猜测结清；新增的重发只有关泵 |
| A state that cannot be read is not a match | 加一条：空闲核对读不到水泵就拒绝 | 读不出来从不算安全 |
| The pump（The pump-off interlock） | 哪些关泵置联锁、两个例外、空闲核对的条件、60 秒提醒 | 联锁只会更常置上；多出的解除条件比阶段的更严；没有新的开泵路径 |
| The pump（How the stage leaves that recovery） | 自动写入不顶替原来的联锁事件 | 自动恢复仍要同一次浇水的两份证据；没有浇水的联锁没有证据，等人 |
| Old-write-stop confirmation | 空闲时现场核对也是出路之一 | 与阶段相同，由人担保；另要求此刻读到关；之后有看门狗 |
| Protection rules outlive the stage right | 保护规则的关泵未确认时也置联锁 | 保护不受联锁影响，提醒和核对都不在它前面 |
| Entries | 列明空闲核对两种入口都可用 | 与阶段的核对相同；开泵仍只限现场入口 |
| What this model does not cover | 核对后水泵又读作开时，看门狗怎样处理 | 看门狗不改 |

模型角色没有任何新的入口，不能核对，也不能影响联锁。

## 预计改动的文件（开发者的 claims）

- 控制：`src/growbridge/control/sending.py`、`control/rights.py`、`control/refusals.py`、`control/service.py`（`onsite_check` 的 `seen`；`restore` 收尾移到 `sending.py`，总行数不超过 800）、`src/growbridge/ports.py`、`src/growbridge/sim/control.py`
- 工作流：`src/growbridge/workflow/idle_onsite_check.py`（新）
- 运行时：`src/growbridge/runtime_interlock.py`（新）、`runtime.py`（一个字段和一次调用，总行数不超过 800）、`observer/alerts.py`（`DEVICE_KINDS`）、`codes.py`、`denial_codes.py`
- 工作台：`src/growbridge/workbench/onsite_check.py`（新）、`workbench/api.py`
- 网页（`src/growbridge/web/workbench/`）：`pages/idle-onsite-check.js`（新）、`pages/greenhouse-devices.js`、`pages/stage.js`，`i18n/` 下的 `devices`、`codes`、`messages`、`denials` 各 `.en.js` 与 `.zh.js`。`en.js` 和 `zh.js` 不改。`denials` 里 `pump_unconfirmed`、`unknown_result` 的处理文字补上“没有阶段时在哪里核对”
- `tests/control/`：`test_control_unconfirmed_pump_off.py`（新）、`test_control_persons_pump_off.py`、`test_control_interlock.py`、`test_control_pump_off_clearance.py`、`test_control_snapshot.py`、`test_control_test_right.py`、`test_fake_control_port.py`
- `tests/executor/test_executor_unconfirmed_pump_off.py`（新）
- `tests/workflow/test_idle_onsite_check.py`（新）、`tests/workflow/test_device_test_unsettled.py`
- `tests/test_runtime_interlock.py`（新）、`tests/observer/test_alert_scope.py`、`tests/e2e/test_e2e_idle_interlock.py`（新）
- `tests/workbench/`：`test_workbench_idle_onsite_check.py`（新）、`test_workbench_reauth_guard.py`
- `tests/web/`：`idle-onsite-check.test.mjs`（新）、`greenhouse-devices.test.mjs`、`stage-page.test.mjs`、`fixtures/known-codes.json`、`fixtures/message-codes.json`（由脚本导出）
- `docs/wiki/en/` 与 `docs/wiki/zh-CN/` 下的 `Control-and-Safety-Model.md`、`Manual-Takeover-and-Irrigation.md`、`Troubleshooting-Runbook.md`、`Denial-Codes-and-Events.md`、`API-Reference.md`、`Glossary.md`、`Status-and-Known-Limitations.md`、`Code-Structure-and-Extension-Points.md`
- `changelog.d/feat-idle-pump-interlock.md`

`executor/`、`workflow/recovery.py`、`workflow/service.py` 和 `runtime_refusals.py` 不改。

## 测试计划（先写测试，用模拟 AC5）

**未确认的关泵（`tests/control`、`tests/executor`，最先写）**

1. `stage`、`care`、`test`、保护四种写入，各在 `lose_replies`、`reject_keys`、`fail_off` 下：联锁置上，`last_pump_off_id()` 指向它。写到其他通道的不置。
2. `not_sent`：自动写入不置，人的关泵仍置。被拒绝、作废的不置。
3. 途中取消时置上，用事件同步，不用 sleep；CI 在 3.11 和 3.13 上都跑。
4. 设备测试写回水泵设置未确认时置上；下一次确认的关泵解除并结清，测试仍待人处理。
5. 联锁已由一次浇水置上，保护规则的关泵又未确认：不多记事件，边缘端报告后证据仍成立。途中联锁被解除的则重新置上。
6. 阶段：结果未知时暂停，执行 Agent 确认后结清、可恢复；也失败则转入 `recovery_check`。设备拒绝一次后恢复正常：不暂停。发送前断线：仍按断线自动恢复。

**空闲核对（`tests/workflow`、`tests/workbench`）**

7. 旧传输未停、关泵次次确认：核对后解除。没有回答但读作关：核对后解除。两者在真实控制服务上跑。
8. 回读的每一种拒绝；拒绝后联锁、未知动作、旧传输标志、边缘端预存的关泵和事件都不变。缓存的状态显示关、重新读到开时拒绝。
9. 每种阶段状态、手动会话、进行中与未恢复的测试、正在浇水、没有东西可核对；读取期间阶段启动或温室被释放，再查时拒绝。
10. 核对后水泵读作开：看门狗关泵并提醒；未确认则联锁重新置上。核对时途中的关泵未确认，联锁重新置上。
11. 持有者、不持有的管理员、其他操作员、模型令牌、未登录；单用户和多用户；两种入口；登录超过重新验证时限（加入 `NEVER_WAITS` 表）。
12. 事件带操作员、说明和读到的水泵状态；阶段核对的事件不变；空白说明被拒绝。

**提醒（`tests/test_runtime_interlock.py`、`tests/e2e`）**

13. 59 秒不发，60 秒发一条；之后不增加计数，也不重复通知；中途解除则重新计时。
14. 有紧急 `stage_waiting` 时不发、已发的关闭；它关闭而联锁仍在时发出；已结束阶段的养护期照发。
15. 联锁解除后关闭；标志读不出来时不发也不关；执行 Agent 的 tick 失败时仍运行；重启后不多出一条。
16. 端到端：空闲时按关泵未确认，满 60 秒提醒，读作关后核对，联锁解除，提醒关闭，可以启动阶段。

**网页：** `open` 为假时不显示；提交、每种拒绝的文字、核对后刷新；中英文目录都有新代码。

## 不包含

- 给阶段的现场核对加上回读条件。今天水泵读作开时它也会解除联锁，随后由看门狗补救；是否收紧另行决定。
- 空闲时自动重新询问旧传输是否已停。
- 没有连接时在网页上解除联锁。
- 旧的直接接口（`Bridge`）自己的联锁。
- 真实 AC5 上的验证。

## 决定

1. 空闲温室的现场核对复用 `onsite_check`，不新增第二种解除联锁的办法。
2. 身份、入口和重新验证与阶段的现场核对相同；多用户时只限持有者，模型不可用。
3. 空闲核对必须在此刻重新读到水泵插座关、手动模式；读不到、开着、不是手动、没有连接都拒绝。
4. 有未知动作或旧传输未确认停止时，空闲核对也开放，即使没有联锁。
5. 有已开始且未结束的阶段时，只能在阶段页核对。
6. 核对后水泵再读作开，由看门狗和联锁按现有规则处理，不另加保护。
7. 联锁连续 60 秒发紧急提醒 `pump_interlock_held`；阶段已有紧急提醒时不发；只有读到联锁解除，或阶段的提醒接手时才关闭。
8. 写到水泵的动作可能已发出而未确认，一律置联锁；自动写入的 `not_sent` 除外。
9. 联锁已置上时，自动写入不再记新的联锁事件，保住原来那次浇水的证据。
10. PR #170 先合并；“未确认的关泵”“空闲核对”“提醒”分三次提交，放在同一个 PR 里，因为第一项会让空闲温室更常遇到联锁。
