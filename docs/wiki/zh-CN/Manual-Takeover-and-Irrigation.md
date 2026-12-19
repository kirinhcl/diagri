# 人工接管、灌溉与交还

[English](../en/Manual-Takeover-and-Irrigation.md)

这一页写给需要接管一个进行中的阶段、手动写设备、灌溉，再把控制权交还的操作员。每一步都给出请求、返回内容，以及请求被拒绝时怎么办。

> 只在模拟的 AC5 上测试过。这里的内容没有在真实水泵或真实设备上跑过。见[状态与已知限制](Status-and-Known-Limitations.md)。

## 开始之前

- 已经登录工作台，并且知道怎么给它发请求：见[运行一轮研究](Run-a-Research-Round.md)里的“工作台是什么”。`/workbench` 的控制台用按钮完成同样的步骤。
- 阶段处于 `running` 或 `paused`。用 `GET /wb/stages/STAGE_ID` 确认。
- 要灌溉的话，人在现场，并且是从局域网入口（`http://YOUR_LAN_HOST:LAN_PORT`）登录的。覆盖网络入口的会话不能灌溉。
- 人工写入只能动运行单里标为主机控制的通道。要灌溉，`pump` 必须是其中之一。

这些规则背后的理由见[控制与安全模型](Control-and-Safety-Model.md)。

## 1. 重新认证

接管要求最近 8 小时内重新认证过（[`workflow/permissions.py`](../../../src/growbridge/workflow/permissions.py) 的 `REAUTH_SECONDS`）。登录本身算一次，而一次登录也正好有效 8 小时，所以登录期间不会再要你输入密码；会话结束后重新登录即可。模型角色无论发来什么都不能接管（`model_role`），关泵和不续批的交还也从不等重新认证。只有请求被以 `reauth_required` 拒绝时，控制台才会要你输入密码，然后发出：

```http
POST /wb/reauth

{"secret": "YOUR_OPERATOR_SECRET"}
```

应该得到 `{"reauth_seconds": 28800}`。

## 2. 接管

```http
POST /wb/stages/STAGE_ID/takeover
```

应该得到 `"state": "manual"` 和一个 `manual_right` 编号，`right_number` 和 `care_right` 都是 `null`。

到这时系统已经做了这些事（[`workflow/service.py`](../../../src/growbridge/workflow/service.py) 的 `takeover`）：

- 回读设备，把之前结果未知的写入尽量核对清楚。
- 撤销阶段写入权和养护写入权。定时动作、反馈规则和养护规则停止，这两个写入权下排队的写入作废。
- 授予一个绑定到你这个操作员名字的人工写入权。别的操作员发的人工写入会被拒绝，拒绝码 `scope`。
- 为这个实验记录一条 `takeover` 人工干预。

接管期间保护规则照常执行，采样也继续。

## 3. 手动写入

```http
POST /wb/manual/light

{"stage_id": "STAGE_ID", "request_id": "manual-0001", "level": 40, "note": "dim the lamp"}
```

| 字段 | 规则 |
| --- | --- |
| 通道（写在路径里） | `light`、`exhaust`、`fan` 或 `pump` |
| `level` | `light` 和 `exhaust` 为 0 到 100，`fan` 为 0 到 10，`pump` 只能是 0。设置了 `exhaust_min_level` 时，排风只能是 0（关）或不低于这个下限；从 1 到它以下会被拒绝（`level_below_minimum`），什么也不会发出。 |
| `request_id` | 8 到 100 个字符，只能用字母、数字、`_` 和 `-`。每次写入用一个新的。 |
| `note` | 可选，最多 200 个字符。它会作为这次动作的触发依据保存下来。 |

返回的是动作记录，看其中的 `state`：

| `state` | 含义 |
| --- | --- |
| `confirmed` | 已回读设备，档位和写入的一致。 |
| `failed` | 写入没有发出、被设备拒绝，或者回读到的是别的档位。没有遗留问题，可以换一个 `request_id` 再写。 |
| `unknown` | 写入可能生效了，也可能没有。之后的人工写入会被拒绝，拒绝码 `unsettled`。见[故障处理手册](Troubleshooting-Runbook.md)里的“写入结果未知”。 |

用同一个 `request_id` 和同样的请求体再发一次，返回的是第一次的记录，不会再写设备。`GET /wb/receipts/REQUEST_ID` 随时可以取回这条记录。人工写入在两个入口都能用。

## 4. 灌溉

灌溉只有操作员能做，而且只在局域网入口提供。它是唯一能开泵的途径：执行 Agent 从不开泵，`POST /wb/manual/pump` 也只接受 0。标为 `automatic` 的计划内灌溉，系统也走这条路径（见下）。

> **运行单计划好的浇水不需要接管。** 运行单里有带 `seconds` 的浇水任务时，在阶段页的**人工任务**里启动（`POST /wb/stages/STAGE_ID/manual-tasks/irrigate`，同样只在局域网入口），阶段继续运行。接管会被记为干预，在报告里算作方案偏离；计划内浇水则记为该任务已完成（被截断或没有得到确认时记为部分完成）。见[运行一轮研究](Run-a-Research-Round.md)。

> **自动灌溉。** 标为 `automatic` 的计划内灌溉，两道开关都打开时由系统在到点时启动，操作员为 `system:auto-irrigation`：配置文件里 `auto_irrigation = true`，加上任务自己的标记。窗口是到点起两小时。检查和你自己启动时一样：阶段 `running`、时长上限、冷却时间、联锁。`auto_irrigation` 关闭时，含自动任务的运行单在启动、恢复和交还时被拒绝（`auto_irrigation_disabled`）。窗口结束仍没有运行，该任务会有一条写明原因的 `not_run` 记录；除非操作员当时暂停或接管了阶段，或开关是关的，否则还会发出严重告警 `auto_irrigation_missed`。系统造成的暂停（断网、读数过期、面板改动、重启后的恢复待核对）会发出告警。任务允许时（`make_up_allowed`），你仍可在阶段页补做，你的记录会取代 `not_run` 记录。自动运行在等待期间被接管，属于刻意的状态：只写记录。通过 SSH 边缘设备时，每一次水泵运行（无论你启动的还是系统启动的）都会在开泵之前把关泵指令存到边缘设备；边缘设备存不下，请求以 `edge_guard` 被拒绝。之后边缘设备若与服务器断开，会自己关泵，这次运行记为部分完成，原因 `edge_pump_off`。Pi 到 AC5 的蓝牙中断或 Pi 崩溃它覆盖不了：运行期间连接丢失的话，请去现场看水泵。

```http
POST /wb/irrigation

{"stage_id": "STAGE_ID", "request_id": "water-0001", "seconds": 2, "note": "tray 3"}
```

限制来自 [`workbench/api.py`](../../../src/growbridge/workbench/api.py) 和 [`control/service.py`](../../../src/growbridge/control/service.py)：

| 限制 | 取值 | 超出时 |
| --- | --- | --- |
| 请求里的 `seconds` | 大于 0，不超过 60 | `422` |
| `seconds` 对照配置 | 不超过 `max_pump_seconds`（默认 5） | `scope` |
| 距离上一次灌溉开始的时间 | 不少于 `pump_cooldown_seconds`（默认 60） | `cooldown` |
| 同时进行的灌溉 | 一次 | `cooldown` |

控制服务开泵，等待 `seconds` 秒，关泵，再回读关闭状态，最多尝试两次。这些都做完请求才返回，所以请求耗时大致等于 `seconds`。等待期间如果发生交还、停止或保护规则写入，等待会提前结束，水泵随即关闭。这次泵运行在控制服务自己的任务里进行，所以请求被取消（浏览器关掉、服务器正在停止）时，浇水以 `request_cancelled` 提前结束，但关泵不会被打断。服务器停止时（SIGTERM、SIGINT，包括强制退出的第二个信号），控制服务立即以 `serve_stopping` 结束这次浇水，关泵在桥接关闭之前得到确认；之后到服务器重新启动之前，不再开始新的浇水（拒绝 `unsettled`，原因 `serve_stopping`）。开泵指令写出之前就被结束的浇水记为 `void`（回执码 `void_cycle_ended`），水泵没有开过。

| 返回的 `state` | 含义 |
| --- | --- |
| `confirmed` | 水泵运行过，并且关泵已确认。 |
| `failed` | 开泵失败：指令没有发出、被拒绝，或者回读没有显示水泵已开。关泵指令仍然发出并得到确认。 |
| `unknown` | 要么开泵无法确认，要么关泵无法确认；后一种情况下 `error` 是 `pump off unconfirmed; interlock set`。到设备跟前去，并查看[故障处理手册](Troubleshooting-Runbook.md)里的“关泵未确认”。 |

## 5. 交还

```http
POST /wb/stages/STAGE_ID/handback

{"accept_as_intervention": false}
```

请求体可以不带，默认是 `false`。交还不需要重新认证，续批时除外（第 1 步）。

应该得到 `{"stage": {...}, "differences": [...]}`，阶段处于 `running`。每条差异包含 `channel`、`field`（`level` 或 `mode`）、`expected` 和 `actual`：比较的是设备此刻的状态和运行单在当前时点的目标。

系统做的事（[`workflow/service.py`](../../../src/growbridge/workflow/service.py) 的 `handback`）：

1. 先做恢复时的检查：审批有效，运行单要写设备时设备控制已开，水泵联锁未生效，没有结果未知的动作。被拒绝时阶段仍是 `manual`，你仍然可以停止它。如果审批只因设备能力变了而失效（拒绝码 `approval_invalid`，原因 `capabilities_changed`，`renewable` 为真），交还时带上 `"renew_approval": true`，这需要第 1 步的重新认证（登录期间都算，不会要密码）。在控制台里，交还的确认框会写明这次续批，请你确认；确认后就带着续批交还。这样同一份运行单会记一条新批准，设备变化记为干预 `approval_renewed`，两者都随交还一起保存。
2. 读设备。读不到时请求被拒绝，拒绝码 `not_connected`，阶段保留人工写入权。
3. 撤销人工写入权，授予新的阶段写入权和养护写入权。
4. `accept_as_intervention` 为 `true` 并且至少有一条差异时，把这些差异记成一条 `accepted` 人工干预。为 `false` 时不再多记什么。
5. 阶段进入 `running`。接管之前是 `paused` 的阶段也一样。

两种情况下，执行 Agent 都会在下一次评估时把每个主机控制的通道调回运行单规定的档位。`accept_as_intervention` 决定的是记录什么，不是设备接下来怎么动。

任何操作员都可以交还，不限于发起接管的那一位。

## 接管期间守护进程重启了

阶段进入 `recovery_check`，人工写入权作废。各项核对通过后，阶段回到 `manual`，并给原来那位操作员发一个新的人工写入权。如果这期间设备能力变了，交还时确认续批（第 1 步）。见[故障处理手册](Troubleshooting-Runbook.md)里的“进程重启”。

## 拒绝码与处理办法

被拒绝时响应体是 `{"detail": {"code": "...", "message": "..."}}`。

| 拒绝码 | 原因 | 怎么办 |
| --- | --- | --- |
| `entry` | 灌溉请求是从覆盖网络入口发的，会话属于另一个入口，或者缺少 `Origin` 或 `x-growbridge-ui` 请求头。 | 到现场，从局域网地址登录。 |
| `reauth_required` | 接管前 8 小时内没有重新认证过。 | 做第 1 步（或重新登录），再重发。 |
| `state` | 阶段不是 `running` 或 `paused`（接管时），或者不是 `manual`（写入、灌溉、交还时），或者请求处理期间阶段变了。 | 读一下阶段，再重发，或者先接管。 |
| `approval_invalid` | 交还时：阶段没有对得上的审批。原因是 `capabilities_changed` 且 `renewable` 为真时，只是设备能力变了。 | 带上 `"renew_approval": true` 交还（第 1 步）。没有 `renewable` 时，运行单有阻断性问题，或者和它的审批对不上了：停止阶段，再选择轮次怎么继续。 |
| `pump_on_forbidden` | `POST /wb/manual/pump` 的档位不是 0。 | 改用 `POST /wb/irrigation`。 |
| `cooldown` | 上一次灌溉开始还不到 `pump_cooldown_seconds` 秒，或者有一次灌溉正在进行。 | 等一等，换一个 `request_id` 再发。 |
| `scope` | `seconds` 超过了 `max_pump_seconds`，通道在运行单里不是主机控制的，或者人工写入权在另一位操作员手里。 | 缩短时长，或者让发起接管的操作员来发请求。 |
| `interlock` | 关泵未确认，普通写入被阻止。 | 到现场检查水泵。见手册。 |
| `unsettled` | 之前有一次写入结果未知，旧的写入通路还没确认停止，或者控制服务还没启动完。 | 见手册里的“写入结果未知”。 |
| `stale` | `stale_seconds`（默认 20）秒内没有新的设备遥测。 | 等遥测恢复。一直不恢复就按 BLE 中断处理。 |
| `not_connected` | BLE 没连上，或者读不到设备状态。 | 等重连，然后重发。 |
| `right_invalid` | 人工写入权已被撤销：阶段已经离开 `manual`，或者守护进程重启过。 | 读一下阶段。不是 `manual` 就重新接管。 |
| `right_held` | 设备上还有一个有效的阶段写入权。接管会先撤销本阶段自己的阶段写入权，所以经工作台操作时不应该遇到。 | 读一下阶段，重发一次。还是这样就上报。 |
| `request_id_reused` | 这个 `request_id` 以前用过，参数不一样。 | 换一个 `request_id`。 |
| `controls_disabled` | `controls_enabled` 是 `false`。 | 改成 `true`，重启 `serve`。 |
| `host_unregistered` | 这台机器不是登记的写入主机。 | 见[启用 DiAGRI](Enable-DiAGRI.md)第 3 步。 |
| `session` | 会话过期，或者恢复编号变了。 | 重新登录。 |

`422` 表示请求体不合格：通道不存在、档位超出范围、`seconds` 不在 0 到 60 之间，或者 `request_id` 格式不对。全部拒绝码见[拒绝码与事件类型](Denial-Codes-and-Events.md)。

## 实验前测试设备

多用户模式（打开 `multi_user`）下，锁定温室的人可以在实验开始前到现场检查设备：灯光、排风、风扇和水泵。在控制台打开「温室」页，列表下方的「设备测试」里，每个你锁定、并由本安装驱动的温室各有一块。

- 每个按钮让一个设备短暂运行，然后把设置原样恢复，包括控制器自己运行的定时或程序。灯光和排风开到 100，风扇开到 10 档，持续 10 秒。水泵运行 3 秒（`max_pump_seconds` 更小时按它），点之前会先确认。
- 水泵测试即使在空舱里也会出水，请准备接水。
- 由服务器计时。关掉网页或断网，设备照样会被恢复。
- 只能在这个温室的实验开始前测试。实验进行中请用上面的接管。
- 设备在手动控制中（见下一节）时，要交还设备后才能测试。
- 安全规则正在控制的设备不能测试。测试中途安全规则接管了，就交给安全规则。
- 页面列出最近 20 次测试：谁测的、结果如何。

如果某次测试没能恢复设置，那一块会提示，这个温室随之被挡住：不能再测试、不能启动阶段，也不能释放。请到现场检查设备，然后点“重试还原”，或写下你做了什么再点“我已在现场处理”。管理员强制释放也会解除。测试中途守护进程重启了，设备连上后它会自己把设置恢复。

接口列在[接口参考](API-Reference.md)的「多用户路由」里。

## 手动控制设备

多用户模式（打开 `multi_user`）下，锁定温室的人在这个温室没有实验运行时，也可以亲自设定设备：布置舱室、比测试更长时间地检查某个设备，或手动浇水。「温室」页上「设备测试」的上方是「手动控制设备」，每个你锁定、并由本安装驱动的温室各有一块。

1. 点「开始手动控制」。登录本身就算这一步要的重新认证（见[第 1 步](#1-重新认证)），登录期间不会再要密码。只有空闲的温室可以：上次释放后没有启动过阶段，也没有正在运行或等待处理的设备测试。有阶段在运行时，这一块改为链接到阶段页面；在那里点「人工接管」（见[接管](#2-接管)），这一块随后就在该接管下写入。
2. 手动控制期间，空闲设定不会改动这些设备，这个温室也不会启动阶段或设备测试。
3. 拖动灯光（0 到 100）、排风（0 到 100）和风扇（0 到 10）的滑块。松开滑块发送一次写入；一次写入还在路上时，只有最新的值排在它后面。每个滑块旁边是控制器的回读值。设置了 `exhaust_min_level` 时，从 1 到低于它的排风档位不会发出：面板会说明控制器只从这个档位起运行排风，请选 0（关）或不低于它的档位。
4. 排风和风扇各有自己的电源插座：O2 和 O3。这两个可以关闭和打开，关闭前会先确认，并提醒你插座关着时安全规则也无法启动这个设备。插座关着时，不论设定值多少，这一块都会在对应设备下写「电源插座已关闭」；交还设备后这一块收起，仍会继续提示。灯光的插座（O1）随灯光开关，O4 给水泵供电，O5 未使用：它们在这里没有开关。
5. 「运行水泵」让水泵运行几秒，最多 `max_pump_seconds`，点之前会先确认，之后水泵休息 `pump_cooldown_seconds`。运行水泵需要现场地址。「关闭水泵」在任何地址都可以用，设备读不到时也可以。它也会结束正在进行的运行，那次运行的记录会写明水泵实际运行了多久。
6. 安全规则正在控制的通道不能设定。每次写入都和其他写入一样，按批准的安全配置检查。
7. 每次改动都记录为一个动作，附上控制器的回读值；开关插座会记下插座编号。这一块列出你最近的写入和每次的结果。
8. 用完后点「交还设备」。系统不会写回任何东西：设备保持你设定的状态，直到空闲设定再次调整它们。释放温室也会交还设备，守护进程重启也会。

模型永远拿不到这个控制：只有登录控制台的操作员可以使用。接口列在[接口参考](API-Reference.md)的「多用户路由」里。

## 另见

- [运行一轮研究](Run-a-Research-Round.md)
- [故障处理手册](Troubleshooting-Runbook.md)
- [控制与安全模型](Control-and-Safety-Model.md)
- [拒绝码与事件类型](Denial-Codes-and-Events.md)
- [HTTP、工作台与 MCP 接口](API-Reference.md)
