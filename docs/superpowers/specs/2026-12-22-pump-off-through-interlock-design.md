# 关泵联锁期间放行人的关泵（设计）

**日期：** 2026-12-22 · **状态：** 团队设计（T-0226） · **分支：** `fix/pump-off-through-interlock`（从 `origin/main` e924be03 开）

## 为什么

关泵没有得到确认时，控制服务置上关泵联锁。这时 `RequestChecks._check_gate_state` 拒绝保护以外的几乎所有写入，操作员的关泵也在内：水泵状态最不清楚的时候，人反而关不了泵。旧传输未确认停止、有结果未知的动作、读数过期时也一样。还有一种情况：操作员在浇水途中按关泵，这次浇水自己的关泵失败并置上联锁，操作员那条排在后面的关泵就在第二次检查时被作废。停水不应该等这些条件。

## 哪些写入算“人的关泵”

同时满足四条：写入权是 `manual` 或 `hand`；通道是 `pump`；`level` 为 0；`outlet` 为空。判断放在 `rights.py` 的一个纯函数里（`persons_pump_off(kind, request)`），各道检查都用它。

- `stage`、`care`、`test` 不算，照旧被挡。前两种由执行 Agent 使用，它在联锁期间已有专用的 `pump_off()`；`test` 是设备测试的自动步骤。
- 按插座号写水泵插座照旧拒绝（`outlet_not_switchable`）。关泵只有 `pump` 通道这一条路，它写的就是水泵插座。
- 写入权的种类、范围和授予条件都不变。模型角色没有写入权，也没有新的入口。

## 每道检查怎么处理

| 检查 | 人的关泵 | 原因 |
| --- | --- | --- |
| 控制未启用、不是登记主机、写入权无效或超出范围 | 照旧拒绝 | 这些决定谁可以写，与水泵状态无关 |
| 服务还在启动（`still_starting`） | 照旧拒绝 | 启动先撤销全部写入权，再停旧传输；此时写入会干扰“旧传输是否已停”的判断 |
| 联锁（`pump_unconfirmed`） | **放行** | 联锁防的是开泵和带着未知状态继续运行，关泵与它同向 |
| 旧传输未确认停止（`old_path_running`） | **放行** | 可能还有旧的开泵命令在排队，所以这次关泵不能解除联锁，但能先停水 |
| 有结果未知的动作（`unknown_result`） | **放行** | “不重发”防的是过时的命令；关泵重复执行无害 |
| 没有连接（`no_live_link`） | 照旧拒绝 | 发不出去，不能让人以为已经发出 |
| 读数过期（`stale`） | **放行** | 关泵不依据读数，写入后自己回读 |

`_recheck` 在闸门内用同一个判断。等待期间联锁被置上、旧传输变成未确认、出现未知动作或读数过期，关泵都照发。等待期间写入权被撤销、连接断开，则照旧作废并拒绝。闸门优先级不变（普通级）。

## 记录的含义

- 仍是一条普通动作记录，带操作员、写入权和触发来源。`confirmed` 只表示回读那一刻水泵插座是关的。
- **它从不解除联锁，确认了也不解除。** 它不清联锁标志，不结清别的未知动作，不写 `pump_off` 控制事件，也不让边缘端丢掉预存的关泵。解除仍只有两条路：`pump_off()` 得到确认且旧传输已确认停止，或现场核对。
- 因此它也不是阶段自动恢复的证据，`pump_off_clearance` 不改。若它结果未知，又恰好排在下一次联锁关泵之前，`supersedes` 链会停在它这里，追不到原来的浇水。结果是证据不全，阶段等人处理，方向安全，不为此改链。
- 结果未知时它自己也成为未结清的水泵动作，由之后解除联锁的那次 `pump_off()` 一并结清。

## 与执行 Agent 的重发

人的关泵从不算作执行 Agent 自己的关泵，但它的回读是一次新的状态，执行 Agent 照常据此判断：

- 得到确认时，不更新 `last_pump_off_id()`。`InterlockPumpOff` 只凭自己发出并确认的关泵计时，30 秒既不重新开始，也不延长。但回读用的是 `getDevSta`，会更新最近的状态。原本只因为最近的状态显示泵开着、或已超过 5 秒而要在下一个 tick 发的那次，此时状态是新的、显示为关，就不再发，等 30 秒到时再发。省去重发的每个条件仍然都成立，所以保留这个行为。执行 Agent 还没有自己确认过的关泵时，下一个 tick 照发。
- 没有得到确认时（`failed`、`unknown`，或发送途中调用方被取消），把 `last_pump_off_id()` 指向它。`_stands()` 随即不成立，下一个 tick 就重发。用 `try/finally` 实现，取消也覆盖到；`finally` 里没有 `await`，不依赖 3.11 与 3.14 的取消差异。
- 这条规则对所有经 `submit` 发出的关泵一致，保护规则的关泵也在内（执行 Agent 对它已有 `forget()`，结果相同）。`executor/interlock.py` 不改。
- 因为没有联锁时也这样指向，水泵看门狗在自己的 `pump_off()` 前后读到的编号可能是别人的。它写进 `unexpected_watering` 干预之前，先核对这个编号的动作记录是不是自己的（系统写入权 0，触发方 `watchdog`）；不是或读不出来就留空，不写错的编号。

`service.py` 现有 799 行，上限 800。把 `_send`、`_write`、`_settle` 原样移到新文件 `control/sending.py` 的混入类，再在 `_send` 里加上面的规则。

## 操作员看到什么

- 设备面板和阶段接管页的关泵按钮不变。联锁期间按下，看到的是这次关泵的结果（已确认或未确认），不再是拒绝。
- 联锁仍在，其他写入、开泵、阶段启动和恢复照旧拒绝，并提示到现场检查水泵。界面文字和路由不改。
- 没有连接时仍显示没有连接的拒绝。

## 预计改动的文件（开发者的 claims）

- `src/growbridge/control/rights.py`、`src/growbridge/control/service_checks.py`、`src/growbridge/control/service.py`
- `src/growbridge/control/sending.py`（新）
- `src/growbridge/ports.py`（只改 `last_pump_off_id` 的说明）
- `src/growbridge/executor/watchdog.py`（只记自己的关泵编号）
- `tests/control/test_control_persons_pump_off.py`（新）、`tests/control/test_control_rights.py`
- `tests/executor/test_executor_interlock_resend.py`、`tests/executor/test_executor_watchdog.py`、`tests/executor/test_watchdog.py`
- `docs/wiki/en/` 与 `docs/wiki/zh-CN/` 下的 `Control-and-Safety-Model.md`、`Denial-Codes-and-Events.md`、`Troubleshooting-Runbook.md`、`Manual-Takeover-and-Irrigation.md`、`Glossary.md`
- `changelog.d/fix-pump-off-through-interlock.md`

安全模型页要改的地方：第 6、7 项检查；“不重发”一节；联锁列表（操作员的关泵放行但不解除联锁）；“旧写入停止确认”一节里“除保护外都拒绝”的说法。联锁列表现在说服务器发给水泵的命令只有执行 Agent 和保护规则的关泵，要补上两种：人的关泵，以及 `Bridge.recover()` 在连接建立后为旧接口未完成的水泵操作发出的关泵。

## 测试计划（先写测试，用模拟 AC5）

`tests/control/test_control_persons_pump_off.py`：

1. 联锁中，`manual` 和 `hand` 的关泵都发出并确认，联锁仍在。旧传输已停和未停各测一次。（联锁；解除条件）
2. 确认后，原来的未知动作仍未结清，没有新的 `pump_off` 事件，边缘端预存的关泵仍在，`pump_off_clearance` 仍为空。（证据）
3. 没有联锁时，旧传输未停、有未知动作、读数过期，关泵各自放行；同样条件下调光仍被拒绝，拒绝码不变。（第 6、7 项检查）
4. 仍然拒绝且不写设备：启动中、没有连接、写入权已撤销、控制未启用。（谁可以写）
5. 联锁中仍然拒绝：`stage`、`care`、`test` 的关泵，`manual` 的开泵和 `irrigate`，按插座号写水泵插座。（写入权不变宽）
6. 浇水途中按关泵，浇水自己的关泵失败并置上联锁：排队中的人的关泵仍然发出。（第二次检查）
7. 排队期间写入权被交回：关泵作废，不写设备。（交接）
8. 关泵未确认（`fail_off`、`reject_keys`、`lose_replies`）或发送途中被取消：联锁仍在，`last_pump_off_id()` 指向它。确认时不指向它。取消用事件同步，不用 sleep，CI 在 3.11 和 3.13 上都跑。

`tests/executor/test_executor_interlock_resend.py`：

9. 人的关泵确认后，执行 Agent 仍按自己的 30 秒重发；执行 Agent 还没有确认过时，下一个 tick 照发。状态显示泵开着或已超过 5 秒之后，人的关泵得到确认：下一个 tick 不发，30 秒到时发。（重发）
10. 人的关泵未确认后，下一个 tick 就重发。旧传输确认停止后，仍要执行 Agent 真正再发一次并确认，联锁才解除。（重发；解除条件）

`tests/executor/test_executor_watchdog.py` 与 `test_watchdog.py`：

11. 没有联锁，操作员的关泵还在途中，看门狗开始自己的关泵；操作员的回复丢失，看门狗的得到确认：干预里不出现操作员那次的编号。动作记录读不出来时，干预照记，编号留空。（记录）

`tests/control/test_control_rights.py`：`persons_pump_off` 对全部写入权种类、通道、`level` 0 和 1、有无插座号的真值表。

现有的联锁、优先级、作废等待浇水和 `test_control_service_size` 测试不改，必须照旧通过。

## 不包含

- **阶段已进入 `recovery_check`。** 执行 Agent 报告关泵未确认后，接管中的阶段也会转入这个状态并失去人工写入权，此后操作员的关泵因为没有写入权而被拒绝。本改动对接管只覆盖转入之前；对空闲温室，手动会话开着时一直有效。要覆盖 `recovery_check`，得新增一种授权，需另行设计。
- 没有连接时被拒绝的关泵是否也作废等待中的浇水：本设计不需要回答，行为不变。
- 没有联锁时，人的关泵未确认是否应当置上联锁：行为不变。
- 人的关泵在闸门里是否改为紧急级：行为不变。

## 决定

1. 只有 `manual` 和 `hand` 写入权下、`pump` 通道、`level` 0、无插座号的写入算人的关泵。
2. 它通过联锁、旧传输未停、未知结果和读数过期四道检查；启动中、没有连接和所有权限检查照旧拒绝。
3. 排队时和闸门内用同一个判断。
4. 它从不解除联锁、不结清其他动作、不丢弃边缘端的关泵，也不算自动恢复的证据，确认了也一样。
5. 确认的关泵不算执行 Agent 自己的，不改变它的 30 秒计时；它的回读是新的状态，只因状态显示泵开着或过旧而要发的那次因此不再发。经 `submit` 的关泵只要未确认，就让下一个 tick 重发。
6. 界面、路由和拒绝码不变。
