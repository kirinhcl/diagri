# 记住人从手动路由发出的关泵（设计）

**日期：** 2026-12-28 · **状态：** 团队设计（T-0272） · **分支：** `fix/manual-pump-off-remembered`（从 `origin/main` 2231cba6 开）

相关：[操作员随时可以关泵](2026-12-22-operator-pump-off-always-design.md)、[关泵联锁期间放行人的关泵](2026-12-22-pump-off-through-interlock-design.md)。

## 为什么

人按下关泵时，已经到点、还没开泵的自动浇水不得再启动。现在有两种情况做不到。第一，`POST /wb/manual/pump`（档位 0）经 `submit()` 发出，不留下“有人按过”的事件。第二，按键只按墙上时钟辨认，时钟往回校时会漏掉。在 2231cba6 上用模拟 AC5 重现（`[0, 1, 0]` 表示关泵之后水泵又开了一次）：

| 情形 | 水泵写入 | 任务记录 |
| --- | --- | --- |
| 接管，到点，用关泵按钮关泵，两小时内交还（对照） | `[0]` | `not_run`，`pump_off_command` |
| 同上，改用手动路由那种写入（接管的写入权，`submit()`） | `[0, 1, 0]` | `done` |
| 到点后读设备时，时钟往回校过到期时刻，有人关泵 | `[0, 1, 0]` | `done` |
| 读设备时窗口结束，有人关泵，时钟再校回窗口内 | `[0, 1, 0]` | `done` |
| 接管中到点，两个 tick 之间时钟往回校，关泵，再交还 | `[0, 1, 0]` | `done` |

网页没有用手动路由关泵，只有直接调用接口的人会遇到第一种。

## 改动之后

- 人从 DiAGRI 的任何一条路由关泵，效果都一样：已经到点、还没开泵的自动浇水不再启动，马上记一条 `not_run`（`pump_off_command`），不告警。允许补做时人仍可补做。之后才到点的照常进行。
- 系统看到浇水到点之后，时钟怎么校都不会让它漏掉按键（剩下的窄缺口见第二节）。
- `POST /wb/manual/pump` 档位 0 不再要求先接管，也不再因为写入权被收回而拒绝。
- 告警 `auto_irrigation_missed` 不再说“两小时内”。

关泵本身不多等、不多查任何东西。模型仍然不能调用这些路由，也没有新的写入权。

## 一、手动路由走唯一的关泵入口

`device_writes.py` 的 `manual`：通道是 `pump` 且档位为 0 时，改为 `written(pump_off.press(body.request_id, actor, body.note), "pump-off")`，放在 `manual_stage()` 之前。这样它得到按钮已有的全部行为：不要写入权、紧急级、没有连接时也作废已接受的浇水并留下事件、请求断开后仍做完。

- 请求体的格式不变，`stage_id` 仍必填，但不再用来检查。记录里的阶段由服务器填，和按钮一样。
- 谁可以按，与 `/wb/pump/off` 相同：多用户时是本机温室的持有者和管理员，单用户时是已登录的操作员。
- 档位不是 0 时照旧以 `pump_on_forbidden` 拒绝。其他通道一字不改。
- `press()` 加可选参数 `note`，接在触发来源后面（`manual: 备注`），否则人写的备注会丢。`_unlink` 比较触发来源时要认带备注的写法，与 `hand_control._own` 一致。
- 返回的仍是 `ActionRecord`，但 `right_number` 是 0，`right_kind` 是 `protection`。

**`submit()` 也要记。** 今后若有别的代码在 `manual` 或 `hand` 写入权下关泵，不应再漏。`submit()` 结束浇水的那个分支里，若 `rights.persons_pump_off(right.kind, request)` 成立，先取 `accepted = list(self._runs)`，`_end_cycle` 之后调用已有的 `_note_press`。操作员取 `request.operator or right.operator`。阶段、养护、测试写入权和保护规则的关泵不记，它们不是人按的。

## 二、不看时钟辨认按键

控制服务在内存里数按键：`_note_press` 一开始就加一，早于写事件，所以账本写不进时也算数。`ControlPort` 加 `pump_off_press_count() -> int`。它只增不减，从进程启动算起，不读账本。

`AutoIrrigation` 第一次看到某次浇水到点时，在 `_Open` 里记下这次浇水和当时的次数。之后次数变大，就是到点之后有人按过。

- `_pressed(key)`：这次浇水在 `_open` 里，且次数已变大。
- “因关泵而停”的判断改为：`stopped_by_pump_off(...)` 成立，**或者** `_pressed(key)` 且 `earlier_run(...)` 为空。已经浇过的仍按浇过记录。`step()` 和 `_water()` 用同一个判断。`_water()` 从这个判断到控制服务接受之间仍不得有 `await`。
- `step()` 在按时钟到点的浇水之外，再加上 `_open` 里已被按键停下、但时钟校回后显得“还没到点”的。它们当场写 `not_run`，不等时钟再走到。这样重启也不会丢。
- `_water()` 里“窗口已过，再按时间查一次按键”的分支删去：下一步会凭次数发现。
- 是否告警：`_pressed(key)` 成立就算人的决定，不告警；否则照旧用 `_deliberate`。

按时间的检查保留。它管两件事：到点之后、第一次看到之前的按键，以及重启之前的按键。

**为什么不用“最后一次按键事件的编号”。** 控制账本被锁或磁盘满时，事件先进备用账本或内存，放锁后才有正式编号，中间没有可比的编号。内存里的次数没有这个问题，写事件失败时也不漏。比较只在同一进程内进行，不需要存盘。

**还剩的缺口（接受）：**

1. 按键和往回校时都发生在到点之后、`step()` 第一次看到它之前。通常不到 1 秒；另一次自动浇水正在进行时，要等它结束。
2. 时钟校回后按键，`not_run` 还没写进存档进程就退出。通常不到 1 秒；存档被锁时直到放锁。

两种都要校时和按键几乎同时发生。

## 三、人能关掉水泵的每一条路

| 途径 | 到点的浇水是否不再启动 |
| --- | --- |
| 阶段页按钮，`POST /wb/pump/off` | 是 |
| 设备面板按钮，`POST /wb/greenhouses/{id}/devices/pump/off` | 是，同一个入口 |
| `POST /wb/manual/pump`，档位 0 | 现在否，本设计改为是 |
| 手动控制的档位路由 | 不适用：只收灯、排风、风扇 |
| 按编号关水泵插座 | 不适用：拒绝（`outlet_not_switchable`） |
| 暂停、接管、停止阶段 | 不算关泵。期间不浇；在窗口内恢复或交还后会浇，这是原有的规则 |
| 设备测试、人启动的浇水自己结束或请求中断 | 不算关泵，那是那次运行的结尾 |
| 停止服务 | 不算关泵。还没开泵的浇水，重启并恢复后在窗口内仍会启动 |
| 本机配置关闭 `auto_irrigation` | 是，不启动，记 `auto_irrigation_disabled` |
| 仅桥接模式的 `/outlet`、`/pump` 和 MCP 写入工具 | 不适用：该模式没有自动浇水；研究模式下这些写入路由答 403，MCP 只有读取工具 |
| 命令行 | 没有关泵命令 |
| 在 AC5 面板或厂家应用上关 | **否**，系统不把它当作按键。手册写明：要停掉到点的浇水，用 DiAGRI 的按钮，或暂停阶段 |
| 切断水泵电源 | 系统不知道，仍可能发出开泵命令，但没有电就没有水 |

## 四、文字

`msg.alert.auto_irrigation_missed`（`.action` 不改）：

- 中文：`{due_at} 到期的一次自动浇水没有执行，系统也不会再启动它。{not_run_reason}`
- 英文：`An automatic irrigation due at {due_at} did not run, and the system will not start it any more. {not_run_reason}`

窗口结束和日程自己的关泵两种情况下都对。

安全模型页的自动灌溉一条，两种语言都补上：

- 英文：`No automatic run is accepted once the on-time window has passed, also when it passes while the device is being read. A run accepted inside the window may still switch the pump on shortly after its end.`
- 中文：`准点窗口一过，就不再接受自动运行，窗口在读取设备期间结束时也一样。窗口内已被接受的运行，可能在窗口刚结束后才开泵。`

## 预计改动的文件（开发者的 claims）

- `src/growbridge/control/pump_off.py`、`src/growbridge/control/service.py`（现有 764 行，上限 800）
- `src/growbridge/ports.py`、`src/growbridge/sim/control.py`（假控制服务也要数按键；它已有同类的列表 `pump_off_presses`）
- `src/growbridge/auto_irrigation.py`（与 T-0254 重叠）
- `src/growbridge/workbench/device_writes.py`、`src/growbridge/workflow/operator_pump_off.py`
- `src/growbridge/web/workbench/i18n/messages.en.js`、`messages.zh.js`（与 T-0343、T-0254 重叠，各改一条）
- `tests/test_auto_irrigation_pump_off.py`、`tests/control/test_control_persons_pump_off.py`、`tests/control/test_control_operator_pump_off.py`、`tests/control/test_fake_control_port.py`
- `tests/workbench/test_workbench_operator_pump_off.py`、`tests/workbench/test_workbench_actions.py`、`tests/workflow/test_operator_pump_off.py`、`tests/web/messages.test.mjs`
- `docs/wiki/en/` 与 `docs/wiki/zh-CN/` 下的 `Control-and-Safety-Model.md`（与 T-0349 重叠）、`Manual-Takeover-and-Irrigation.md`（与 T-0349 重叠）、`API-Reference.md`（与 T-0343、T-0254 重叠）、`Denial-Codes-and-Events.md`
- `changelog.d/fix-manual-pump-off-remembered.md`

`tests/test_auto_irrigation.py` 和 `irrigation_run.py` 不用改，避开了那里的重叠。

一个 PR 放得下：产品代码几十行，三部分改的是同一条规则。等重叠的任务合并后，从最新的 `main` 开始做。合并前要做安全审查。

## 测试计划（先写测试，用模拟 AC5）

`tests/test_auto_irrigation_pump_off.py`：

1. 接管、到点、在接管的写入权下经 `submit()` 关泵、窗口内交还：写入只有 `[0]`，一条 `not_run`，没有告警。在交还之前重启一次，仍然不再开泵。
2. 上表三种时钟情形（`FakeClock.jump`）：没有开泵，一条 `not_run`，没有告警。第三种在时钟再走到到期时刻之前就已有记录，之后重启仍不浇。
3. 时钟往回校但没有人按键：时钟再走到时照常浇一次。
4. 到点之前按的键、之后才到点的浇水：照常浇（现有测试不改）。
5. 按键时写事件失败，时钟也往回校：同一进程内仍不启动。
6. 阶段写入权的关泵不算按键，仍告警（现有测试不改）。

`tests/control/`：

7. `submit()` 在 `manual` 和 `hand` 下关泵，留下一条事件，次数加一；`stage`、`care`、`test` 和保护规则的不留、不加。同一请求编号重发不再加。
8. 没有连接时按 `operator_pump_off` 也加一；被 `controls_disabled` 等拒绝的不加。假控制服务与真的一致。

`tests/workbench/` 与 `tests/workflow/`：

9. 手动路由关泵：没有接管、`recovery_check`、已接管时都发出，走 `operator_pump_off`，`submitted` 为空；备注在触发来源里；档位 1 仍拒绝；模型、陌生人、别的操作员仍拒绝；请求断开后仍做完。`test_the_manual_route_still_needs_the_takeover` 和 `test_manual_route_cannot_switch_the_pump_on` 随之改写，“其他通道仍要接管”保留断言。
10. `test_operator_pump_off.py` 的状态表加一行：阶段运行中轮次被中止。

`tests/web/messages.test.mjs`：

11. `link_down` 和 `pump_off_command` 两种原因，两种语言都能读通，不再出现“两小时”或“two-hour”。

不新增依赖取消或 asyncio 时序的代码；次数在事件循环上同步增加。测试用事件同步，不用 sleep，CI 在 3.11 和 3.13 上都跑。

设计时在临时副本里试过第二节和 `submit()` 那部分：上面五种情形都只剩 `[0]` 和一条 `not_run`，现有的自动浇水、`tests/control` 和 `tests/executor` 测试不改也全部通过（本机 3.14）。手动路由和文字没有试。

## 不包含

- 从 AC5 面板或厂家应用关泵的识别。
- 暂停、接管之后在窗口内恢复会浇水这条规则。
- 第二节的两个剩余缺口。

## 决定

1. 手动路由的档位 0 走操作员关泵的唯一入口，不再要求接管。这取代前一份设计里“`POST /wb/manual/pump` 不变，仍要接管的写入权”。
2. `submit()` 在 `manual` 或 `hand` 写入权下的关泵也留下 `pump_off_command` 事件；其他写入权的不留。
3. 到点之后的按键用控制服务内存里的次数辨认，不用时钟，也不用事件编号；按时间的检查保留给第一次看到之前和重启之前的按键。
4. 已看到到点、又被按键停下的浇水当场记 `not_run`，即使时钟此刻显示还没到点。
5. 告警文字不再写时限；窗口结束后不再接受自动运行，写进安全模型页。
6. 在设备面板或厂家应用上关泵不算按键，只在手册里说明。
