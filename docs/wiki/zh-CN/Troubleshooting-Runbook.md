# 故障处理手册

[English](../en/Troubleshooting-Runbook.md)

这一页写给遇到“阶段不再按运行单执行”的操作员。每一节讲一种故障：你会看到什么，系统已经自己做了什么，你需要做什么。

> 只在模拟的 AC5 上测试过。涉及真实设备、树莓派或主机时钟的步骤都没有验证。见[状态与已知限制](Status-and-Known-Limitations.md)。

## 先看哪里

| 看什么 | 用什么看 |
| --- | --- |
| 阶段：`state`、`prior_state`、`paused_at` 和三个写入权 | `GET /wb/stages/STAGE_ID` |
| 未解决的告警，其中包括阶段为什么在等待（`stage_waiting`） | `GET /wb/alerts` |
| 某一次写入 | `GET /wb/receipts/REQUEST_ID` |
| 设备 | `.venv/bin/growbridge status` |
| CSC 上的计算作业：余额、预算、进行中和卡住的尝试 | `GET /wb/compute` |
| 守护进程日志 | `serve` 所在的终端或服务日志 |

怎么给工作台发请求，见[运行一轮研究](Run-a-Research-Round.md)。

**暂停的原因写在告警里。** 阶段被系统暂停或被系统送进恢复待核对时，会产生告警 `stage_waiting`，并通过已配置的渠道发出。会自己结束的暂停（断网、读数过期、重启，或读回和边缘设备都确认已关泵）改为产生 `auto_resume_pending`，到了最长等待时间才产生 `stage_waiting`。告警消息写明阶段、状态、事件以及事件携带的内容，例如：

```text
Stage STAGE_ID is paused after external_change: {"differences": [{"actual": 5, "channel": "light", "expected": 60, "field": "level"}]}
```

`recovery_check` 的告警级别是 `critical`，`paused` 是 `warning`。阶段离开这个状态时告警自动解除。操作员自己要求的暂停不产生告警；操作员用**保持暂停**留住的暂停也不产生，直到重启；按下之前就在等人的阶段，告警保留（[`runtime.py`](../../../src/growbridge/runtime.py) 的 `_stage_alerts`）。

工作台仍然既不返回阶段历史，也不返回事件。这两样都在数据目录的 `workflow.sqlite3` 里：`wf_history` 记录每一次状态变化和对应的事件名，事件携带的内容记在 `detail` 列；`wf_events` 记录每一个事件 ID（表结构见 [`workflow/store.py`](../../../src/growbridge/workflow/store.py)）。只读查询可以看到一个阶段的历史。这是产品之外的变通办法，未验证：

```sh
sqlite3 -readonly /absolute/path/to/data_dir/workflow.sqlite3 \
  "SELECT datetime(at,'unixepoch'), from_state, to_state, event, detail FROM wf_history
   WHERE stage_id='STAGE_ID' ORDER BY id DESC LIMIT 5;"
```

事件名就是 [`ports.py`](../../../src/growbridge/ports.py) 里 `StageEventKind` 的取值。处理逻辑在 [`executor/engine.py`](../../../src/growbridge/executor/engine.py) 和 [`workflow/service.py`](../../../src/growbridge/workflow/service.py) 里；这样设计的理由见[控制与安全模型](Control-and-Safety-Model.md)和[工作流与状态机](Workflow-and-State-Machines.md)。

## 所有暂停的共同点

系统把一个 `running` 的阶段暂停时，会撤销阶段写入权，并作废它名下排队的写入。阶段保留养护写入权，所以养护规则继续执行，保护规则也继续执行。因断网、读数过期或重启而暂停的阶段，在设备连续可达一个稳定窗口之后会自己恢复（见“阶段执行中 BLE 断连”）；其他暂停都等操作员。

要继续，发 `POST /wb/stages/STAGE_ID/resume`。它需要重新认证，登录后整整 8 小时内都算；过了就重新登录。下列情况下续跑会被拒绝：

| 拒绝码与提示 | 怎么办 |
| --- | --- |
| `state`，`actions with unknown results must be settled first` | 见“写入结果未知”。 |
| `controls_disabled` | 设备控制已关闭，而运行单要写设备。见“设备控制关闭”。 |
| `state`，`device differs from the run sheet: ...` | 只出现在不是断网、读数过期或重启引起的暂停上（例如 `external_change`、操作员暂停）；断网、读数过期或重启之后，续跑会把通道改回去，并记录干预 `realigned`，暂停到了 `max_wait_expired` 之后也一样。先接管再交还：`POST .../takeover`，然后 `POST .../handback`。响应会列出差异，之后执行 Agent 把各通道调回运行单的设定。见[人工接管、灌溉与交还](Manual-Takeover-and-Irrigation.md)。 |
| `interlock` | 见“关泵未确认”。 |
| `approval_invalid` | 审批已经对不上了。如果只是设备能力变了（`capabilities_changed`，`renewable` 为真），恢复或交还这个阶段，在确认框里确认续批即可：同一份运行单会记一条新批准（需要重新认证，登录期间都算），设备变化记为干预 `approval_renewed`。续批按设备和安全配置现在的样子检查运行单；阶段开始后才被取代或撤回的证据卡不挡续批，因为过了审阅，这类发现只作提示。其他原因（运行单、目标、recovery 编号变了）时，已开始的阶段不能重新审批，切换运行单又**无路由**，能对这个阶段发的请求只剩 `stop`。之后用 `POST /wb/rounds/ROUND_ID/choice` 选 `redo` 并提交新的运行单，或者中止轮次，见[运行一轮研究](Run-a-Research-Round.md)。 |
| `not_connected` | 读不到设备状态。等连接恢复。 |

阶段暂停的时间超过运行单的 `max_wait_seconds`，会收到事件 `max_wait_expired`。运行单里 `on_expiry = "stop"` 时阶段变成 `stopped`，否则保持 `paused`。

## 阶段执行中 BLE 断连

**你会看到。** 连接断开期间，阶段仍然是 `running`。数据足够旧之后，`GET /wb/alerts` 里出现 `run_health`，消息里点名 `growbridge_response` 和 `capture`。连接恢复后，阶段要么仍是 `running`，要么是 `paused`，事件为 `disconnect_affects`。

**系统已经做了。** 自己重连，不重放任何指令。离线期间没有为这个阶段写入任何东西。连接恢复后的第一次评估检查四件事：中断期间运行单里有档位变化到期（`due_action`）；设备状态和已写入的不一致，或者读不到（`device_differs`）；有写入结果未知（`unknown_result`）；中断时间超过运行单的 `sampling.max_gap_seconds`（`gap_too_long`）。任何一条成立，阶段就被暂停。都不成立，记下这段缺口，阶段继续。

**你要做的。** 阶段是 `running` 就什么都不用做。是因 `disconnect_affects` 而 `paused`，系统会自己恢复它：设备控制已打开（运行单要写设备时）、自动浇水已打开（运行单里有自动浇水时）、连接有效、读数新鲜、水泵联锁已解除、服务器时钟没有跳变、设备状态读得到、没有结果未知的动作，并且这些条件连续满足运行单的 `sampling.interval_seconds`（读设备最多每 30 秒一次）。需要的开关关着时，暂停通知会写明是哪个开关，而不是承诺会自动恢复（消息码 `auto_resume_blocked`）：在本机配置里打开它并重启服务，或者手动续跑。它会把与运行单不一致的通道改回去，并记录一条 `outage_realign` 干预。你会先后看到信息级告警 `auto_resume_pending` 和 `auto_resumed`。想让阶段保持暂停，就在阶段页点**保持暂停**：之后它一直等到有人恢复，重启后也一样。如果最长等待时间（`max_wait_seconds`）先到了，严重告警 `auto_resume_expired` 会点名最后失败的那个条件：检查设备，然后手动续跑。连接一直不恢复，到现场检查 AC5 和主机到它的距离。断连期间设备收不到任何指令，所以保持最后一次的设置。

## 读数过期

**你会看到。** 阶段是 `paused`，事件为 `readings_stale`。连接是通的。

**系统已经做了。** 发现超过运行单 `sampling.max_gap_seconds` 的时间里没有一条有效读数，于是暂停了阶段。

**你要做的。** 确认 `growbridge status` 显示的是当前的传感器数值，并到现场检查传感器。因读数过期而暂停的阶段，条件连续满足一个稳定窗口后会像断网之后一样自己恢复。手动续跑的话，要等读数恢复之后，否则下一次评估阶段又会被暂停。

## 连接正常但读不到设备状态

**你会看到。** 阶段是 `paused`，事件为 `readings_stale`，告警是 `auto_resume_pending`（这个暂停可能自己结束；到了最长等待时间才有 `stage_waiting`）。`wf_history` 的记录里带有 `"reason": "state_unreadable"`；在 `wf_events` 里，它的事件 ID 包含 `state-unreadable`。

**系统已经做了。** 连接和读数都正常，但回读设备状态（档位和模式）失败。失败时间短于 `sampling.max_gap_seconds` 时予以容忍，日程照常执行；只要有一次读取成功，计时就重新开始。失败超过这个上限后，执行 Agent 上报事件，阶段被暂停。保护规则要写的档位如果回读不到，会重发，最多每 30 秒一次。断连恢复后读不到状态，按“有差异”处理，上报的是 `disconnect_affects`。

**你要做的。** 在日志里找读取错误。然后发续跑请求：续跑本身会读设备，返回 `not_connected` 说明状态还是读不到。

## 写入结果未知

**你会看到。** 某条动作记录的 `"state"` 是 `"unknown"`。`running` 的阶段变成 `paused`，事件为 `result_unknown`。人工写入被拒绝，拒绝码 `unsettled`，关泵除外。养护规则和空闲档位不再写这个结果未知的动作所在的通道（以 `unsettled` 拒绝），其他通道照常执行；严重告警 `write_refused`（原因 `unsettled`）会点名这个通道，直到它上面不再有结果未知的动作。

**系统已经做了。** 写入发出后没有收到回执，或者发送途中连接断了，或者无法回读。它不会重发这次写入。唯一的例外是保护规则维持的档位：规则的触发条件持续成立期间，这个档位最多每 30 秒重发一次（见[控制与安全模型](Control-and-Safety-Model.md#保护规则不随阶段写入权失效)里的「维持档位」）。续跑时、接管时和待核对期间，它会读设备，把每个结果未知的动作核定为“已生效”或“未生效”。这需要连接有效、读数新鲜，并且旧的写入通路已确认停止。水泵动作不会用这种方式核定。

**你要做的。** 等读数恢复后续跑。如果续跑仍被拒绝，或者阶段处于 `manual`，就去看设备，然后把看到的情况记录下来：

```http
POST /wb/stages/STAGE_ID/onsite-check

{"note": "light at 40 %, pump off"}
```

这个请求在 `paused`、`manual` 和 `recovery_check` 状态下都接受。它保存你的名字和备注，把所有结果未知的动作标为已核定，解除关泵联锁，并把旧的写入通路标为已停止。两个入口都能发，系统完全相信你的话：一定要看过设备再发。

## 关泵未确认（联锁）

**你会看到。** 灌溉请求返回 `"state": "unknown"`，并带有 `pump off unconfirmed; interlock set`；或者你自己的关泵没有得到确认，这同样会设置联锁。除你自己的关泵以外，写入、启动和续跑都被拒绝，拒绝码 `interlock`。正在进行的阶段可能进入 `recovery_check`，事件为 `pump_off_unconfirmed`。

**系统已经做了。** 灌溉结束时尝试关泵两次，然后设置联锁。关泵得不到确认期间，只要连接有效，执行 Agent 每次评估都会再发一次关泵并回读；它上报事件，阶段失去全部写入权。关泵得到确认、并且旧的写入通路已确认停止时，联锁自己解除。关泵已确认、但旧的写入通路还没有确认停止时，联锁保持，执行 Agent 每 30 秒重发一次关泵；只要有任何迹象表明水泵可能开着，下一次评估就发（完整清单见[控制与安全模型](Control-and-Safety-Model.md)的「关泵联锁」）。保护规则仍然执行。

**阶段可能自己恢复。** 在 SSH 边缘设备（Pi）上，边缘设备与服务器的会话断开时，它会发出事先存好的关泵命令，并在下次连接时报告。链路恢复后，联锁路径回读水泵已关，联锁解除。阶段随后从 `recovery_check` 退到 `paused`；原来是 `running`（或因断网而暂停）的，在两样证据都齐了之后自己恢复（原因 `pump_off_cleared`，告警先是 `auto_resume_pending`，然后 `auto_resumed`）：那次回读，以及边缘设备关于同一次浇水已发出关泵命令的报告。`recovery_exit` 这一行写明当时有哪些：`clearance` 为 `edge_confirmed`（两样都有）或 `readback_only`（只有回读）。`readback_only` 的暂停每 30 秒再问一次，因为边缘设备的报告通常在阶段离开核对之后片刻才被收下。所以 `stage_waiting` 警告不会马上出现：恢复待核对结束后过了一次自动检查（30 秒），阶段仍然暂停，才会出现。之后 `auto_resume` 这一行记下恢复时依据的证据。没有边缘设备的报告（没有、读不出、`sent` 为假、属于别的浇水），或者传输没有边缘守护，暂停就等你处理。

**你要做的。** 可以马上关泵，阶段处于任何状态都行，没有阶段也行：点阶段页或设备面板里的「关闭水泵」，或发 `POST /wb/pump/off`，每次用新的 `request_id`。它不需要接管，也不需要手动控制，只需要连接正常；服务还没启动完时会被拒绝。你会看到它有没有得到确认。它不解除联锁，确认了也不解除；解除联锁的是执行 Agent 自己得到确认的关泵，通常只晚一会儿。无论哪种情况，都要到水泵跟前去。如果还在转，在 AC5 上关掉，或者直接断电。然后读一下阶段。联锁解除后，处于 `recovery_check` 的阶段在其他核对项通过时会自己退出。如果它一直不退出，发上面的现场核查请求；阶段回到 `paused`，接管中的阶段回到 `manual`。然后续跑，除非它按上面说的自己恢复（要让它保持暂停，就点**保持暂停**）。没有进行中的阶段时，手动解除联锁**无路由**；执行 Agent 会一直尝试关泵。

## 有人在设备面板上改了设置

**你会看到。** 阶段是 `paused`，事件为 `external_change`。

**系统已经做了。** 每次评估都把各通道的档位和模式与自己上一次写入的值比较。有人在 AC5 面板、App 或设备定时里改了某个通道，执行 Agent 没有覆盖回去，而是暂停。对同一个通道的写入连续失败三次时，上报的也是这个事件。

**你要做的。** 先决定这次改动要不要保留。要回到运行单的设定，就接管再交还；交还的响应会列出差异，带上 `{"accept_as_intervention": true}` 会把差异记录下来。执行 Agent 之后的写入也会把设备上的这个通道切回手动模式。如果写入一直失败，先检查设备和接线，再续跑。

## 控制器不保持的排风档位

**你看到。** 把排风写到一个低档位（例如 20）时失败，提示 "read-back level differs from 20"，设备显示 25，阶段以 `external_change` 处于 `paused`。或者设置了 `exhaust_min_level` 后，运行单检查报告 `level_below_minimum`，写入以 `scope`（`level_below_minimum`）被拒绝，或启动时空闲档位里的排风被拒绝。

**系统做了什么。** SF-GGS-PS5 在写入 1 到 24 时让排风以 25 运行（2026-12-07 观察到；25、35 和 40 到 100 都回读一致）。没有 `exhaust_min_level` 时 DiAGRI 不知道这一点：写入照样发出，回读是 25，执行器暂停。设置后，这样的档位在运行单里被阻断，并在发出任何内容之前被拒绝；0（关）始终允许。

**你要做。** 先把空闲档位里 1 到 24 的排风改成 0 或 25，再在[配置](Configuration-Reference.md)里设置 `exhaust_min_level = 25` 并重启。也检查已批准的安全规则：把排风设在 1 到 24 的规则会引发告警 `safety_below_minimum`，它的保护写入会被拒绝，所以要批准一套改正后的安全设置（含这种规则的新设置会被拒绝批准）。排风只计划 0 或从 25 起。之前批准的 stage 需要续批，而运行单仍把排风设在 25 以下时续批会被拒绝：停止它，按 `redo` 提交一份排风为 0 或不低于 25 的运行单。没有这个设置时已经这样暂停的 stage：接管再交回；执行器会写运行单当前的档位，所以仍处在低档那一步的 stage 会再次暂停。

## 时钟异常

**你会看到。** 阶段是 `paused`，事件为 `clock_anomaly`。

**系统已经做了。** 发现两次评估之间，系统时间相对单调时钟跳变了 5 秒以上（[`executor/outage.py`](../../../src/growbridge/executor/outage.py)），于是暂停了阶段。养护规则按“最后一次可信时间加上单调时钟走过的时间”继续执行。

**你要做的。** 检查主机的时间，修好主机的时间同步。然后续跑被 `clock_anomaly` 暂停的那个阶段。只有操作员能续跑暂停的阶段或交还人工接管的阶段，所以被时钟异常暂停的阶段在新的阶段写入权下重新运行，执行 Agent 就认为操作员已经核对过时钟，之前看到的那次跳变不再计较（[`executor/engine.py`](../../../src/growbridge/executor/engine.py) 的 `_clock_checked`）。时钟存疑期间另一个阶段启动，并不会解除存疑：它同样会被 `clock_anomaly` 暂停，续跑任何一个被暂停的阶段都会解除。不需要重启。如果时钟再次跳变，阶段会再次暂停。

## 进程重启与待核对

**你会看到。** `serve` 启动后，原来处于 `pending_review`、`running`、`paused` 或 `manual` 的阶段都变成 `recovery_check`，`prior_state` 记着原状态，写入权全部为空。

**系统已经做了。** 撤销所有写入权。把可能已经发出的写入标为 `unknown`，不重发；把还在排队的写入作废。要求传输层确认旧的写入通路已经停止。如果有水泵动作尚未核定，设置联锁。审批保留。之后每次评估都尝试退出待核对，条件是：旧的写入通路已确认停止，没有联锁，回读之后没有剩下结果未知的动作；原来是 `running` 或 `paused` 的阶段，还要求设备状态读得到；暂停由重启引起时，不再要求设备与运行单一致（有差异的话，阶段续跑时会改回去）。由关泵未确认（除非边缘设备对这次浇水的报告已经收到，见“关泵未确认”）、传输未确认、结束动作未确认或恢复编号变化引起的恢复，仍要求设备与运行单一致。旧的写入通路确认停止、并且没有联锁之后，养护规则恢复执行；原来是 `manual` 的阶段除外。

**你要做的。** 读一下阶段。原来是 `running` 或 `paused` 的阶段退出后是 `paused`；暂停由重启引起时，稳定窗口之后它会自己恢复（告警 `auto_resume_pending`、`auto_resumed`）。想让它保持暂停，就在阶段页点**保持暂停**，否则也可以自己续跑。原来是 `manual` 的退出后还是 `manual`，带一个新的人工写入权。原来是 `pending_review` 的退出后还是 `pending_review`：照常审批、启动。如果阶段一直停在 `recovery_check`，说明有一个条件不满足：到设备跟前检查，然后发现场核查请求。重启不会让你的会话失效。

**历史里写着“没有做完的命令”。** 暂停、停止、接管或中止正在等设备时，进程结束了（`recovery_exit` 那一行和告警 `stage_waiting` 里的 `unfinished_order`）。阶段不会自己恢复，系统也不替你补做。先看温室的情况。没做完的是暂停时，不用再按：阶段已经是暂停，会一直停到有人恢复它。是停止、接管或中止时，再下一次命令；不想要这个命令了，就恢复阶段。原来是 `manual` 的阶段仍由你控制。

## 服务启动不了

**你会看到。** 工作台打不开；服务日志里，`serve` 报错退出，又被反复重启。这时 DiAGRI 不产生告警。如果原因是数据库或它所在的磁盘，连续失败约一分钟后，每个配置好的渠道会收到一条“DiAGRI cannot start”。配置了外部心跳时，对方也会因为收不到信号而报警。

**系统已经做了。** 如果原因是数据库或它所在的磁盘，已经检查过泵是否可能还开着，需要时关了一次。日志写明是哪一种：

- `the pump was switched off and read back off`：已关并回读确认。
- `the pump was read back off after an earlier failed start`：这次故障里已经关过并确认，现在不再动它。此后可能有人在面板上开过泵。
- `the pump-off is not confirmed`：没有确认，下次失败的启动会再试。
- `no pump-off is sent`：没有发送，附原因。
- `no pump-off is sent without the lock`：拿不到 `daemon.lock`。要么另一个 DiAGRI 服务正在用这个数据目录、管着设备，要么这个文件不存在或读不了。

日志也写明通知的结果：`the notice that the service cannot start, on channel <渠道>: accepted` 是已收下，`unknown` 或 `failed` 会稍后再试。`nobody is told` 表示没有配置渠道，`no notice is sent` 表示没有地方记下它。

灯、排风和风扇保持原样，保护规则也不起作用。见[控制与安全模型](Control-and-Safety-Model.md)里的“服务根本启动不了时”。

**你要做的。** 先去看水泵，确认它关着；日志写明已回读确认关上的除外。日志说读不出本机是设备的写入主机时尤其要去：`control.sqlite3` 已经损坏到看不出设备归谁管，什么都没有发。日志是 `no pump-off is sent without the lock` 时也一样。无线电直接接在服务器上时，没有别的东西会关泵；用边缘电脑时，它会在会话断开时发出自己存着的关泵。然后看日志里最后的错误：腾出磁盘空间，让文件可写，或关掉锁住数据库的程序。文件损坏时，先留一份整个数据目录的副本，然后分两种情况。只有 `growbridge.sqlite3` 损坏时，什么都不用恢复：照下面“从备份恢复或更换写入主机”开头的“只有采集库丢了或坏了”做。其他数据库损坏时，按那里的步骤做。下次成功的启动会再关一次泵，原来在运行的阶段和其他重启一样自己恢复。做过那些步骤之后则不会：它们要重新批准（那里的第 7 步）。

## 设备控制关闭

**你会看到。** 运行单要写设备时，启动、续跑和交还以 `controls_disabled` 被拒绝（只观察的运行单仍然可以启动）。被拒绝的交还会让阶段留在 `manual`。执行中的阶段如果一直被拒绝，会出现严重告警 `write_refused`（每个阶段、通道和原因一条）。重启之后，原状态是 `running`、`paused` 或 `manual`、运行单要写设备、正处于 `recovery_check` 的阶段，会立刻出现 `write_refused`，键为 `STAGE_ID:startup:controls_disabled`。设备控制关闭期间，本来会自动结束的暂停保持暂停（条件 `controls` 不满足）。

**系统已经做了。** 没有向设备写任何东西。其他持续性的拒绝（`storage_guard`、`readback_failing`、`right_invalid`、`scope`、`host_unregistered`）会产生同样的告警；短暂的情况（连接断开、联锁、读数过期）不会。

**你要做的。** 在配置里设置 `controls_enabled = true`（或用 `--enable-controls` 启动），然后重启。某个通道的告警在该通道再次写入成功、或阶段不再是 `running` 时关闭；启动时的那条在下一次控制已开的启动时关闭。然后续跑或交还。

## 一次操作停在中间（`right_lost`）

**你会看到。** 接管、停止、中止、暂停或切换运行单被拒绝（常见原因 `ledger_locked` 或 `database_locked`），约两秒后阶段变成 `paused`，告警是 `stage_waiting`，事件是 `right_lost`。`workflow.sqlite3` 被锁期间，阶段仍显示 `running`，放锁后才会暂停。交还被拒绝时，阶段会短暂处于 `recovery_check`，然后回到 `manual`。

**系统已经做了。** 操作没做完，阶段的写入权已先被收回，所以运行单不再写设备。设备保持最后的状态；控制记录和实验流程记录空出来后，养护在几个 tick 内恢复；保护规则和关泵一直照常。

**你要做的。** 把刚才想做的再按一次：接管、停止、中止或续跑。阶段不会从这种暂停自己恢复。如果又被拒绝，见下面的 `database_locked`。拒绝原因是 `stage_changed_concurrently` 时，说明阶段恰好同时变了，例如接管途中养护重新拿到了写入权：看一眼阶段，再按一次。

## 从备份恢复或更换写入主机

**只有采集库丢了或坏了**（`growbridge.sqlite3`，它不在备份里）。什么都不用恢复，跳过下面的步骤。停掉服务，把 `growbridge.sqlite3` 和它的 `-wal`、`-shm` 中剩下的文件一起移走，再启动服务。六个数据库和 `control_late` 开头的文件都不要动，也不要提高恢复编号。丢失的只有还没归档的读数。

恢复其他数据库和更换写入主机，最后都要把恢复编号加一，此前所有的写入权、审批和会话随之作废。

1. 停掉守护进程。如果它还在运行、告警 `ledger_unwritable` 开着，先照下面“其他告警”里的那一行做：备份准备好，并在现场确认水泵已关。换主机时，先确保旧主机再也不能写入：卸掉它的服务，删掉它的配置（[架构设计文档](../../diagri-agent-architecture.zh-CN.md) 12.2 节）。代码不会替你做这件事，也不检查。
2. 把数据库放回去。目前没有恢复命令。先把数据目录里这六个数据库旧的 `*.sqlite3` 文件，以及它们旁边的 `-wal` 和 `-shm` 文件移走，再把六个备份文件复制进来。还有两个文件不在备份里：`growbridge.sqlite3` 里有备份之后收到的读数，`control_late.sqlite3` 里可能有某次关泵、某个未知结果或水泵联锁的唯一记录。
   - **同一台机器：** 完好的 `growbridge.sqlite3`、`control_late.sqlite3` 和它们旁边的 `-wal`、`-shm` 文件（如果有）都留在原处。
   - **新机器：** 不管哪种情况，先到现场确认水泵已关。等旧机器的服务停掉、再也不能写入之后，从旧机器复制。要在第 3 步之前做：那条命令第一个打开控制记录，会接收 `control_late.sqlite3` 里的内容。每个文件都连同旁边的 `-wal` 和 `-shm`（如果有）一起复制。旧机器的六个数据库都完好时，复制它们，不用备份文件；否则六个全用备份文件，不要混用。`control_late.sqlite3` 两种情况都要复制。`growbridge.sqlite3` 完好才复制：坏的可能让服务启动不了，不带它，丢失的只有还没归档的读数。用旧机器自己的数据库时，第 3 步同样要做。

   文件清单、怎样判断数据库是否完好，以及 `growbridge.sqlite3` 也坏了时怎么办，见[通知、日报与备份](Notifications-Reports-and-Backup.md)的“恢复备份”。未验证。
3. 提高恢复编号：

   ```sh
   .venv/bin/growbridge recovery bump --reason "restored from backup"
   ```

   应该看到 `Recovery number is now N; confirm the safety config and review live stages`。如果提示 `a daemon is running on this data directory; stop it first`，说明第 1 步没做。
4. 仅换主机时：`.venv/bin/growbridge host register`。恢复回来的控制数据库里登记的如果是旧主机，命令会被拒绝，提示 `another host is registered for this device`。目前**没有命令**可以替换已登记的主机。代码比较的是数据目录里的 `host_id` 文件和控制数据库里的记录，所以把这个文件连同数据库一起搬过来，登记也就跟着过来了。未验证。
5. 启动 `serve`，重新登录。旧的 Cookie 会被拒绝，拒绝码 `session`。
6. 重新批准安全配置：见[启用 DiAGRI](Enable-DiAGRI.md)第 8 步。旧编号下批准的那一份已经无效。
7. 所有没结束的阶段都在 `recovery_check`。设备状态和运行单不一致时，它会一直停在那里，直到你发现场核查请求。之后它回到 `pending_review`，原有审批作废。重新批准、重新启动。启动会记一个新的开始时间，阶段的时长从这里重新算起。

## 卡住的计算尝试

**你会看到。** `GET /wb/compute` 在 `stuck` 里列出这次尝试，并给出 `reason`：在等对账（提交的结果未知）、上一次轮询的错误（`outcome_unknown`：集群的作业列表里没有这个作业）、一个小时没有刷新，或者结果一个小时没有人取回（`not_fetched`，失败的作业也算；还在传输的大文件也会被列出）。`since` 是开始等待的时间；列表里查不到的作业，是第一次查不到的时间。还没计账的尝试，额度仍被预留着。已经结束的尝试（`done` 或 `failed`），只要目录没能删掉（`cleanup_failed`），或作业可能还在运行（`cancel_failed`、`cancel_unknown`、`orphan_not_cancelled`），也会列出。

**系统已做的。** 每分钟，tick 会再看一遍没有人回应的尝试：超过 5 分钟没有回执的提交，按作业名去查，绝不会再提交一次；排队或运行中的作业会被轮询，结束时结算。列表里查不到作业，不等于它失败了：它可能早已结束，也可能还在运行。这次尝试保持未结，不计账，远端目录保留，tick 继续查；作业重新被列出时，尝试会自己接上。在那之前，完全相同的工作会被以 `state` 拒绝（`attempt_unresolved`）。代码不认识的 Slurm 状态无法轮询：tick 记下错误，继续重试。远端目录只在两种情况下删除：结果已取回、校验并记录，或操作员结算了这次尝试。

**你要做的。** 先到 CSC 上（MyCSC，或 `squeue`/`sacct`）查清名为 `gb-<尝试编号>` 的作业怎么了。对 `not_fetched`，让研究 Agent 用尝试编号再调用一次 `fetch_compute_artifacts`：见过完成的作业按名字取回，还在不在列表里都行。这次尝试还在传输时，第二次取回会被拒绝（`attempt_fetch_running`），没有害处。从没见过完成的作业不会自动取回，因为半份输出可能被当成全部：结算之前，请自己从 `FIRECREST_WORKDIR` 下的 `gb-<尝试编号>/out` 把需要的结果复制出来。**结算会删除这个目录，包括还没取回的结果。** 复制好了再结算这次尝试：

```http
POST /wb/compute/attempts/ATTEMPT_ID/settle

{"reason": "作业 123456 已在 CSC 上结束但不再被列出，产物已手工取走"}
```

需要重新认证，登录后整整 8 小时内都算。尝试变成 `failed`；如果它的用量还没计账，就按全额预留计账（真实用量未知），记下你的名字和原因，服务还会尽力取消作业并删除它的目录（失败的步骤写进这次尝试的 `error`）。清理或取消失败时，尝试仍留在列表里：再结算一次（计算页面上的**再清理一次**），只重做那一步，阶段和计账都不变。失败的尝试，作业可能还在运行或文件没有取回的，也这样清理，不会再计账。除此之外，重复结算会被以 `state` 拒绝。没有任何东西会重试失败的尝试：还需要这份工作的话，由研究 Agent 作为新作业重新提交。如果作业的产物还在 CSC 上，也可以不动这次尝试，先排除原因（凭据、网络），tick 会自己恢复。

## 计算产物过大

**你会看到。** `GET /wb/compute` 在 `stuck` 里列出这次尝试，阶段是 `needs_review`，原因以 `output limit:` 开头，并指明超了哪一项：文件数量、列表中的总大小对比模板的 `max_storage_gb`，或实际下载到的字节数。研究 Agent 的 `fetch_compute_artifacts` 会被 `state` 拒绝，也不会再重试。

**系统已做的。** 列表本身就超限、或某个文件单独就放不进剩余额度时，在下载之前拒绝。每次下载都有看门：每 0.25 秒检查一次磁盘上这个文件的大小，一超限就取消传输，然后删除这次取回已下载的所有文件，这样运行守护进程的机器（它同时存放归档）的磁盘不会被写满。远端文件仍留在 CSC 上。看门反应之前，磁盘上可能短暂地多出一点：最多是链路在 0.25 秒内传送的量（1 Gbit/s 时约 31 MB）加一个数据块，随后立刻被删除。

**你要做的。** 到 CSC 上查看这个作业的输出目录（`FIRECREST_WORKDIR/gb-<尝试编号>/out`）。需要其中的产物时，先自己复制出来：结算会把它们从 CSC 上删除。如果是模板或参数的问题导致体积过大，就修正它。然后再结算这次尝试。没有任何东西会重试失败的尝试：还需要这份工作的话，由研究 Agent 作为新作业重新提交。结算这次尝试：

```http
POST /wb/compute/attempts/ATTEMPT_ID/settle

{"reason": "产物 80 GB，预留只有 5 GB；模板已修正"}
```

结算会把这次尝试标为 `failed`，并删除它的远端目录。要更大的上限，需要发布一个 `max_storage_gb` 更高的新模板版本。

## 抓取被拒

**你会看到。** 文献任务以 `needs_attention` 结束，原因是「ended without proposing an evidence card or reporting that no sources were found」，或者它的轨迹里 `fetch_source` 返回了一条写明原因的拒绝。文献 Agent 只通过 `fetch_source` 读网页，被拒的抓取不会存档任何东西。

**系统已做的。** 每次拒绝都写明原因（拒绝的 `reason`，登记在 [`denial_codes.py`](../../../src/growbridge/denial_codes.py)，工作台里有中英文文案）。拒绝之后运行继续，可以换别的来源再试。网页服务器连主机名和媒体类型里都能夹带文字，所以拒绝只会复述模型传入网址里的主机（重定向选出的主机显示为 `redirect`），内容类型也只会从一份固定的常见类型里取；其他一律显示为 `unrecognised`。

| 原因 | 含义 | 你可以做什么 |
| --- | --- | --- |
| `scheme_not_allowed` | 网址不是 `http` 或 `https`，或者带有用户名、密码。 | 没有办法：这类网址永远不抓。换一个来源另开任务。 |
| `host_not_resolved` | 主机名解析不出任何地址。 | 检查拼写；网站可能已关闭或名字有误。稍后再试。 |
| `address_not_public` | 主机或某次重定向解析到非公网地址（内网、回环、链路本地等）。 | 没有办法，这是设计：服务器从不抓内部地址。 |
| `http_status` | 最终响应不是 200；`status` 给出状态码。 | 404 或 403 说明页面已不存在，或不让程序访问，换来源；5xx 可能是暂时的。 |
| `too_many_redirects` | 重定向超过 5 次。 | 找到页面的最终地址，写进任务里。 |
| `content_type_not_allowed` | 页面不是 HTML、纯文本或 PDF。 | 找该来源的文本版或 PDF 版。 |
| `source_too_large` | 页面或文件超过大小上限（`max_source_bytes`，默认 20 MB）。 | 在 `[literature_limits]` 里调高上限，或换一份较短的来源。 |
| `fetch_timeout` | 服务器没有及时响应。 | 稍后再试。 |
| `fetch_failed` | 抓取的其他任何失败：网址格式错误、重定向没有目标、压缩数据损坏或种类不支持、连接失败。 | 再试一次；反复出现说明这个页面无法这样抓取。 |
| `no_readable_text` | 页面里没有能读出的文字（空页面、依赖脚本的页面、扫描版 PDF）。 | 换来源或找文本版。 |
| `pdf_unreadable` | PDF 读不出来：已损坏、加密、过于复杂，或者文本抽取子进程撞到了时间或内存上限。 | 换一个来源。 |
| `literature_run_limit` | 这次运行已经抓满 `fetches_per_run`（15）次或搜满 `web_searches_per_run`（5）次；`tool` 和 `limit` 说明是哪一个。 | 在 `[literature_limits]` 里调高上限，或让任务更窄一些。 |
| `page_out_of_range` | `read_source` 要的页码超过最后一页（`pages` 是总页数）。 | 没有办法：Agent 会重新读。 |
| `source_not_read_in_run` | 某张卡或 `read_source` 指向本次运行没读过的来源。 | 没有办法：Agent 必须先抓取或检索。 |
| `source_file_missing` | 某张卡所依据（或 `read_source` 需要）的来源文件在 `sources/` 里缺失、损坏或读不出来；拒绝里写明它的 `sha256`。提议卡时和工作台下载来源时都会出现。 | 从当初复制 `sources/` 的地方恢复。数据库留着 sha256，所以能分辨是哪一个文件。 |
| `source_backend_failed` | 论文或网页搜索失败（OpenAlex 或网页搜索工具；`backend` 说明是哪个）。这不是抓取被拒。 | 检查服务器能否连到该服务，然后再试。 |

如果所有工具都回答 `unavailable`，说明服务没有设置好：`literature_search` 是 `false`，或者来源存档缺失。

**你做。** 在任务的轨迹或对话里读到拒绝，按上表处理，然后换一个更好的来源或另一个主题，另开一个文献任务。对这次运行确实提议出来的卡，核实也是你的事：打开工作台的证据页（`/workbench`，证据），文献卡在那里显示原句、来源地址、三项核对（`quote_found`、`value_in_quote`、`doi_matches`），以及下载存档原文的按钮（始终保存为文件，从不在页面里打开）；只有原句确实支持论断时才核实这张卡。在你核实之前，其他角色看不到它的任何文字。

## 模型运行出了问题：看它的轨迹

**你会看到。** 某个模型任务（编排、规划、研究、审计、文献）以 `needs_attention` 结束、给出了错误的答案，或者以你没想到的方式调用了工具，而日志里看不出原因。

**系统已经做了。** 除非 `model_trace` 开着，否则什么也没记。配置里写 `model_trace = true` 后，每次模型角色运行写一个 JSONL 文件：`<data_dir>/model_traces/<YYYY-MM-DD>/<task_id>-<HHMMSS>-<4 位十六进制>.jsonl`（目录权限 0700，文件权限 0600）。文件第一行记下这次运行的设置，`token` 除外。轨迹写不进去时，运行不受影响。轨迹不是档案记录，见[数据、档案与可追溯性](Data-Archive-and-Traceability.md)。

**你要做的。**

1. 打开 `model_trace` 并重启 `serve`。从这时起才会记录，已经发生的那次不会补记。轨迹里是明文的提示词、用户消息、网页内容、思考和完整的工具结果，DiAGRI 从不删除它们。
2. 把任务再跑一次，然后找到文件：先找日期目录，再按工作台任务列表里的任务 id 找。
3. 用 `growbridge trace show FILE` 列出内容（长内容加 `--full`）。它不需要配置文件，逐步打印这次运行。文件被截断时，它打印能读到的部分并以退出码 2 结束。
4. 用 `growbridge trace replay FILE` 在当前代码上把它重跑一遍。模型回复取自文件，所以不调用模型，也不花钱。命令在数据的临时副本上、按轨迹记下的设置工作，从不启动设备连接。只有退回到配置里的数据目录时（或者轨迹是没有记下设置的旧轨迹时），它才读配置文件。它每个工具调用打印一行，`ok` 或 `DIFFERENT`，在第一处不一致时停下，并给出工具名、输入和差异。录下的模型回复在重放里没有用完，也算不一致。退出码 0 表示每一步都一致，1 表示有不一致，2 表示无法重放。`--keep-going` 在不一致之后继续；`--keep-copy` 保留副本供查看。
5. 查完把 `model_trace` 关掉，不再需要的轨迹手动删除。

**重放从哪份数据开始。** 依次是：`--data-dir DIR`、轨迹旁边的运行前副本（`<轨迹名>.pre/`）、配置里的数据目录。只有运行前副本能给出可靠的重放。用其他来源时，输出里会写 `results are for reference only`：数据在运行之后变过，读状态的步骤即使代码没变也可能不一致。

**为什么 `serve` 的轨迹只能作参考。** `serve` 不做运行前副本，它的轨迹通常没有。拿当前数据目录去重放，常常从第一个读状态的步骤起就不一致，比如任务在这之后已经结束。开发工作台带 `--trace` 会在每次运行之前做一份运行前副本（见[环境搭建、测试与 CI](Development-Setup-Testing-and-CI.md)）。要在正式主机上得到可靠的重放，请在再次运行任务之前复制数据目录，并用 `--data-dir` 传给重放命令。

**已知限制。**

- 会访问本机以外的工具直接返回当时记录的结果，处理函数不会运行（`search_papers`、`search_web`、`fetch_source`、`submit_compute_job`、`get_compute_job`、`fetch_compute_artifacts`）。`read_source` 不在其中：它真的运行，读的是已存档的来源。
- 重放读的是原数据目录（配置或轨迹里记录的 `data_dir`）下的 `sources/`，只读，从不复制也从不写入。如果用 `--data-dir` 指向一份搬走或备份出来的副本，或者换一台机器重放，`sources/` 不会自己跟过去，要一起带上：否则 `read_source` 会显示一条 `unavailable` 的不一致，写明缺失文件的 sha256（不会崩溃，也不会写入任何东西）。复制数据目录时把 `sources/` 一起复制。`submit_compute_job` 和 `fetch_compute_artifacts` 写下的内容在重放里不会发生，所以之后读取这些内容的本地步骤可能显示不一致，而这并不是代码变了。
- 恢复出来的备份不是受支持的来源：它没有 `archive/` 和 `agent_work/` 下的文件。
- 重放不会改动来源数据库的内容，但 SQLite 读取一个正在使用的数据库时，可能在它旁边创建 `-wal` 和 `-shm` 附属文件。运行前副本保持逐字节不变。

## 其他告警

| 告警类型 | 含义 | 怎么办 |
| --- | --- | --- |
| `runtime`，键 `write_host` | 这台机器不是登记的写入主机，BLE 不会打开。 | 见[启用 DiAGRI](Enable-DiAGRI.md)第 3 步，然后重启。 |
| `run_health` | 消息里列出没通过的探测项：`growbridge_response`、`executor_evaluation`、`capture`、`archive_write`、`control_write`、`alert_write`、`oldest_undelivered_alert`、`offsite_backup`。 | 按探测项去查：设备连接、守护进程、通知或备份。`control_write`：控制记录已有 60 秒写不进；按下面 `ledger_unwritable` 或 `database_locked`（键 `control`）一行处理。`alert_write`：告警已有 600 秒存不进 `observer.sqlite3`。工作台上看得到这些告警，严重的会发给你，较轻的等文件能写后再发。关掉服务器上打开着这个文件的其他程序，并检查磁盘空间。不要先重启服务：崩溃会丢掉等待中的告警，文件仍写不进时停止服务也会。只有文件损坏时（日志写着 `observer.sqlite3 is damaged`）才需要重启：先记下没解除的告警，再按上面的“从备份恢复或更换写入主机”做。 |
| `tick_step` | 每秒评估里的某一步报错，键就是那一步的名字。其他步骤照常执行。 | 看日志。这一步恢复正常后告警自动解除。`ledger_unwritable` 也开着时，先看那一行，不要先重启。 |
| `samples_waiting`（键 `archive`） | 别的程序占着 `archive.sqlite3` 的写锁已满 60 秒，新样本还没进项目档案。样本仍在 `growbridge.sqlite3` 里，不会丢。警告级。样本归档和备份检查不等这把锁，所以不会拖住 tick 和水泵的关泵。 | 关掉服务器上打开着档案文件的其他程序。样本会在几个 tick 内补进档案，各归收到时所属的阶段，告警随后自动解除。满 600 秒后，`run_health` 也会点名 `archive_write`。 |
| `database_locked`（键 `control`） | 别的程序占着 `control.sqlite3` 的写锁已满 60 秒，例如有改动没保存的数据库工具。严重级。关泵和保护照常发到设备，它们的记录先放在 `control_late.sqlite3`；设备控制关着时（`controls_enabled`），保护规则什么都不写，工作台上的“关泵”也被拒绝（`controls_disabled`）：要停水，到现场在控制器上关。其他设备操作都被拒绝（`ledger_locked`）。 | 关掉服务器上打开着这个文件的其他程序。下一个 tick 补进记录，告警自动解除。被锁期间不要重启服务：这时启动等 5 秒后失败，放锁之前没有保护，没有看门狗，最多只有启动失败时的那一次关泵。不要删除或修改 `control_late.sqlite3`：里面可能有某次关泵的唯一记录。 |
| `database_locked`（键 `workflow`） | 别的程序占着 `workflow.sqlite3` 的写锁已满 60 秒。严重级。关泵和保护照常到达设备；设备控制关着时（`controls_enabled`），保护规则什么都不写。正在运行的阶段继续按计划写设备，但暂停、停止、接管和人的其他操作都被拒绝（`database_locked`），也没有人能登录。 | 关掉服务器上打开着这个文件的其他程序，下一个 tick 告警就关闭。再按之前先看页面：设备测试可能已经做完，只差记录。要停水时，已登录的人按“关泵”；没有登录的，以及设备控制关闭时（`controls_enabled`；这时工作台发不出关泵，原因 `controls_disabled`），到现场在控制器上关。在人工控制期间按的关泵，控制记录里有，那次人工控制的列表里没有。被锁期间不要重启服务。内存里等待的内容会丢失；有阶段没结束或仍在养护时，服务也启动不了：等 5 秒后失败。这样在放锁之前没有保护，没有看门狗，最多只有启动失败时的那一次关泵。 |
| `database_locked`（键 `agents`） | 别的程序占着 `agents.sqlite3` 的写锁已满 60 秒。警告级。设备控制照常，AI 助手的工作暂停。 | 关掉服务器上打开着这个文件的其他程序。这期间不要重启服务：刚完成的 AI 回答的记录可能丢失。放锁后工作自动继续，告警自动解除。 |
| `database_locked`（键 `compute`） | 别的程序占着 `compute.sqlite3` 的写锁已满 60 秒。警告级。设备控制照常，计算作业和 AI 助手的工具调用暂停。 | 关掉服务器上打开着这个文件的其他程序。放锁后工作自动继续，告警自动解除。如果期间结算作业被拒绝，或作业仍列在待处理里，再结算一次。 |
| `ledger_unwritable`（键 `control`） | 控制记录写不进：磁盘满（`full`）、文件只读（`readonly`）、磁盘报错（`io`）或文件损坏（`damaged`）。严重级。关泵照常到达设备，保护只在还能留下记录时照常，文件损坏时还要读得出规则（不要指望它）；其他设备操作都被拒绝。磁盘满时，这条告警照样从内存显示和发出；还没登录的人可能登录不了。 | **磁盘满：** 在服务器上腾出磁盘空间；真的写成功后告警自动关闭。**文件损坏，或空间够而告警还在，** 按这个次序：（1）当作保护已经停了。马上去看帐篷的温度、灯和排风，需要时在控制器上直接调：这时工作台上只能关泵。设备控制关着时（`controls_enabled`），工作台上连关泵也不行（`controls_disabled`）：水泵也要在控制器上操作。（2）可用的备份准备好之前，或找到原因、能够排除之前，不要停止或重启服务：运行中的服务还能自动关泵，重启后可能什么都发不出。（3）在现场确认水泵已关；如果开着，先在现场的控制器上关掉。然后再停下服务。（4）留好 `control.sqlite3` 和 `control_late.sqlite3` 的副本，各自连同旁边的 `-wal` 和 `-shm` 文件。（5）文件损坏时，按上面的“从备份恢复或更换写入主机”做；重新批准安全配置（那里的第 6 步）之前没有保护。其他原因，排除后再启动。绝不要删除 `control_late.sqlite3`：里面可能有某次关泵的唯一记录。 |
| `spare_ledger`（键 `control`） | 启动时读不出 `control_late.sqlite3`。警告级。`controls_enabled` 开着时，水泵被锁住，直到一次关泵得到确认。 | 停下服务，留好 `control_late` 开头的文件的副本，把它们移开，再启动。 |
| `action_archive`（键 `waiting`） | 设备动作记录没能抄进 `archive.sqlite3`：文件被锁，或者磁盘满了、写不进去。记录在 `control.sqlite3` 里是安全的，设备命令不等这次抄写，也不会因为它失败。警告级。 | 自动关闭就不用管：档案一能写，tick 就补上。一直不关时，检查磁盘空间，并关掉打开着档案文件的其他程序。 |
| `action_archive`（键 `refused`） | 档案拒收了个别动作记录，或者 `control.sqlite3` 里的这一行读不出来。研究数据里缺这几条；技术详情里列出最多 20 个请求和第一个错误。警告级。 | 把技术详情发给管理员。这个动作有新状态时，以及每次重启后，会再试一次；没有被拒收的记录后告警自动解除。 |
| `pump_unexpected`（键 `pump`） | DiAGRI 没有灌溉时，水泵读回为开。正文写明关泵是否已确认。 | 严重。查水泵和面板：有人或者面板定时器把它打开了。正文若写“未确认”，联锁已设置，需要做现场检查。 |
| `pump_unreadable`（键 `pump`） | 设备状态里读不出水泵插座，看门狗无法判断泵是否开着。警告。 | 查设备连接，以及状态里有没有插座这一块（可能是固件或格式不同）。能再读到状态时自动解决。锁存告警，见表格下方。 |
| `pump_watchdog`（键 `step` 或 `intervention`） | `step`：看门狗自己出错。`intervention`：`unexpected_watering` 干预没能记下来（泵仍然被关掉了）。严重。 | 看日志。`step` 在一次读过水泵的步骤完成后解决；`intervention` 在之后有干预记录成功后解决。锁存告警，见表格下方。 |
| `frozen_reading`（键为传感器名） | 某个传感器的读数在超过门槛的时间里完全不变。保护规则用到它时为严重，否则为警告。规则依赖它的阶段会被暂停（事件 `alert_pause`，`rule` 为 `frozen:<传感器>`）。 | 检查探头和线缆。读数变化或传感器移出检查后告警解决。传感器恢复或改了规则后，再恢复阶段。 |
| `frozen_watch`（键 `check`） | 冻结读数检查本身出错。严重。 | 看日志。一次检查完整结束后解决。 |
| `light_dark`（键 `light`） | 从 `since_at` 起，灯的实际档位至少 10%，PPFD 却低于 5 µmol m⁻² s⁻¹，已持续 15 分钟以上。严重。只告警，不暂停阶段。 | 检查灯有没有电（插头和它所在的插座）、调光线是否插在控制器的 LIGHT 口而不是 LIGHT2、PPFD 探头的盖子是否取下、探头是否在灯下。灯开着且 PPFD 达到 5 以上的第一条样本出现时解决；夜里不会解决。 |
| `light_watch`（键 `check`） | 光照检查本身出错。严重。 | 看日志。一次检查完整结束后解决。 |
| `task_missed`（键 `stage:task:due`） | 某次人工任务已过准时截止时间，却没有记录。警告。 | 还来得及就去做，并在控制台里录入记录。有记录后告警自动解决。 |
| `measurement_missing`（键 `stage:task:due`） | 测量任务已记为完成，但记录 2 小时后，该实验没有任何一条有效测量的时间落在「任务应做时间前一小时」到截止时间之间。警告。 | 按真实时间录入测量；如果其实没有测，就更正任务记录。窗口内有了测量后告警解决。 |
| `measurement_outside_window`（键 `stage:measurement`） | 有一条有效测量的时间在窗口之外，快照会把它排除。警告。 | 检查录入的时间，用更正后的测量替换它；被替换后告警解决。 |
| `stage_checks`（键 `check`） | 阶段检查本身出错。严重。 | 看日志。一次检查完整结束后解决。其他告警规则照常运行。 |
| `audit_finding` | 监察 Agent 发现了需要人处理的事。信息或警告级，不会暂停任何东西，消息里写明内容。 | 读这条发现，以及项目对话里监察 Agent 的说明，必要时自己处理阶段。 |
| `audit_schedule`（键 `schedule`） | 安排监察时出错。其他模型任务照常运行。 | 看日志。调度恢复后监察继续。 |
| `audit_task`（键 `audit:stage`） | 一次监察运行失败，或者结束时需要处理。警告，每个阶段一条：同一阶段之后再失败的监察只累加次数。不会暂停任何东西，阶段执行不受影响。 | 看日志和消息里点名的任务，检查 SDK 和凭据。该阶段有一次监察以 `done` 结束，或者该阶段不再是当前阶段时，告警解决。 |
| `write_refused`（键 `STAGE_ID:CHANNEL:CODE`，或 `STAGE_ID:startup:controls_disabled`） | 对某个通道的写入因持续性原因一再被拒绝：`controls_disabled`、`storage_guard`、`readback_failing`、`right_invalid`、`scope` 或 `host_unregistered`。严重。 | `controls_disabled` 见“设备控制关闭”；其他的按消息里点名的原因处理。该通道再次写入成功，或阶段不再是 `running` 时解决；读不到阶段时保持打开。启动时产生的那条（通道 `*`）在设备控制打开后的下一次启动时解决；它打开期间，不再为单个通道另开 `controls_disabled` 告警。 |
| `safety_below_minimum`（键 `safety`） | 正在生效的安全设置里有规则把通道设在控制器最低档位以下，这些保护写入会被拒绝。严重。 | 批准一套规则档位为 0 或不低于下限的安全设置（见“控制器不保持的排风档位”）。它生效后告警关闭。 |
| `auto_resume_pending` | 一次会自动结束的暂停正在等它的稳定窗口。信息。消息说它不会自动恢复时（消息码 `auto_resume_blocked`），是运行单需要的本机开关关着。 | 不用管，或在阶段页点**保持暂停**让它一直停着（之后大约 30 秒内告警关闭）。写明了开关的话：在本机配置里打开它并重启服务，或者自己恢复阶段。暂停结束时解决。 |
| `auto_resumed` | 系统恢复了阶段，并改回了消息里列出的通道。信息。 | 想知道改了什么，就看记录下来的 `outage_realign` 干预。发出后立即解决。 |
| `auto_resume_expired` | 最长等待时间先到了，阶段没能自己恢复。消息点名最后失败的条件（`link`、`readings`、`interlock`、`controls`、`clock`、`state_unreadable`、`unsettled`、`refused` 或 `window`）。严重。 | 解决那个条件，检查设备，然后手动续跑。阶段继续往下走时解决。 |
| `stage_waiting` | 系统暂停了某个阶段，或把它送进了恢复待核对，阶段在等人处理（会自己结束的暂停改为产生 `auto_resume_pending`，直到最长等待时间用完）。消息里写明事件和事件携带的内容。 | 按事件名到上面对应的小节处理。阶段离开这个状态时告警自动解除。 |
| `backup`、`backup_unconfigured` | 备份失败，或者没有配置 `backup_dir`。 | 见[通知、日报与备份](Notifications-Reports-and-Backup.md)。 |
| `notify_unconfigured` | 没有配置任何通知渠道。告警会记录，但不会发出。 | 见[通知、日报与备份](Notifications-Reports-and-Backup.md)。 |
| `monitor_unconfigured` | 两个心跳 URL 都没有设，主机或运行停了也没有人会被通知。 | 设置 `GROWBRIDGE_HEARTBEAT_HOST_URL` 和 `GROWBRIDGE_HEARTBEAT_RUN_URL`；见[通知、日报与备份](Notifications-Reports-and-Backup.md)。 |
| `external_monitor`（键为 `host` 或 `run`） | 心跳或失败信号没有送达。 | 检查监控 URL 和网络；见同一页。 |
| `model_client` | 模型角色没启用。阶段执行不受影响。 | 检查 SDK 和凭据。 |
| `task_deadline`（键 = 任务 id） | 某个模型任务到截止时间还没结束，因此被移到 `needs_attention`。警告。监察和文献任务有截止时间。监察的截止时间是开出后一天：这里的监察是一次没有跑完的监察，运行中进程停了，或者运行抛出了错误（这时上面的 `audit_task` 也会说）。文献任务的截止时间从运行开始时起算，为文献运行上限再加 50 分钟（默认一小时）；还在排队的任务没有截止时间，所以这里的文献任务是运行中进程停了的那种。依赖它的任务已经放行，会在没有这些文献的情况下继续（它的上下文写明这个前置任务需要关注）；重试会开出一个新的文献任务，没有任务在等它。阶段执行不受影响。 | 看日志和消息里点名的任务。任务不再等人处理时，下一次 tick（一秒内）告警解决：任务已 `ended` 或已完成，或者被移回 `in_progress` 且还能运行（模型角色启用时运行）。任务在 `needs_attention`、或者被移回却不会再运行（调度器每个触发只运行一次任务，一个任务也只会超期一次）时，告警一直开着。用 `POST /wb/tasks/TASK_ID/end`（写明理由）或 `POST /wb/tasks/TASK_ID/retry` 处置；重试会结束原任务，新建一个问题相同、截止时间重新算（一天）、由模型循环运行的任务。两种办法下，告警都在下一次 tick 关闭。重试后又超期，会以新任务的 id 另开一条告警。 |
| `agent_task`（键 = 任务 id） | 某个监察以外的模型任务失败（代码 `agent_task_failed`），或者结束时需要处理（`agent_task_attention`）。严重。阶段执行不受影响。 | 看日志和消息里点名的任务，检查 SDK 和凭据。任务不再等人处理时，模型循环的下一轮告警解决：任务已 `ended` 或已完成，或者被移回 `in_progress` 且还会再运行。任务在 `needs_attention`、运行失败后仍是 `in_progress`、或者被移回却不会再运行（调度器每个触发只运行一次任务）时，告警一直开着。重试运行后又需要处理，会开一条新告警。`needs_attention` 的任务用 `POST /wb/tasks/TASK_ID/end`（写明理由）或 `POST /wb/tasks/TASK_ID/retry` 处置；重试会结束原任务，新建一个问题相同、由模型循环运行的任务。两种办法下，告警都在下一轮关闭。重试后又需要处理，会以新任务的 id 另开一条告警。 |

**锁存的看门狗告警。** 只要原因还在，`pump_unreadable` 和 `pump_watchdog` 就每 5 分钟重新写入一次。已读标记会保留；但原因还在时手动关掉（在数据库里解决）的告警，会在 5 分钟内作为一条新告警回来，并再发一次通知。应当消除原因，告警随后会自行解决。见[控制与安全模型](Control-and-Safety-Model.md)。

如果工作台完全连不上，[架构设计文档](../../diagri-agent-architecture.zh-CN.md)第 10 节给出的最后手段是：停掉守护进程，然后用 AC5 面板操作，或者断电。

## 另见

- [人工接管、灌溉与交还](Manual-Takeover-and-Irrigation.md)
- [拒绝码与事件类型](Denial-Codes-and-Events.md)
- [控制与安全模型](Control-and-Safety-Model.md)
- [工作流与状态机](Workflow-and-State-Machines.md)
- [通知、日报与备份](Notifications-Reports-and-Backup.md)
