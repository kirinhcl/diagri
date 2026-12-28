# 通知、日报与备份

[English](../en/Notifications-Reports-and-Backup.md)

这一页写给负责配置“守护进程往外发什么、往下存什么”的操作员：日报时间，通知渠道和它们的凭据，发给外部监控的心跳，以及数据库备份和恢复。

> **未验证。** 经 Telegram 和邮件投递，以及发给外部服务的心跳，都只用假的传输层测试过，没有任何消息真正发到过外部服务。见[状态与已知限制](Status-and-Known-Limitations.md)。

## 现在有什么

| 功能 | 用什么配置 | 状态 |
| --- | --- | --- |
| 日报 | 配置文件里的 `report_time`、`report_timezone` | 有阶段管着设备时，由 `serve` 生成。 |
| Telegram 渠道 | 环境变量 | 设了对应变量，`serve` 就会建立。 |
| 邮件渠道 | 环境变量 | 设了对应变量，`serve` 就会建立。 |
| 发给外部监控的心跳 | 环境变量 | 两个 URL 都设了时由 `serve` 构建；只设一个则拒绝启动。 |
| 数据库备份 | `backup_dir`、`backup_interval_seconds` | 配了 `backup_dir`，`serve` 就会执行。 |

这一页的所有改动都在 `serve` 启动时生效。配置项的说明见[配置参考](Configuration-Reference.md)。

## 设置日报时间

1. 停掉守护进程。
2. 在配置文件里填这两项：

   ```toml
   report_time = "08:00"
   report_timezone = "Europe/Helsinki"
   ```

   `report_time` 是 24 小时制的 `HH:MM`。`report_timezone` 是 IANA 时区名。默认值是 `08:00` 和 `UTC`。
3. 启动 `serve`。

之后的行为（[`runtime_report.py`](../../../src/growbridge/runtime_report.py) 的 `daily_report` 和 [`observer/report.py`](../../../src/growbridge/observer/report.py)）：

- 本地时间过了 `report_time`，就生成昨天（按本地日期）的日报。只有在有阶段管着设备时才生成：从一轮里第一个阶段启动开始，到这一轮交付或中止为止。
- 停机之后会补报漏掉的每一天，从最早的开始，最多补最近七天。
- 日报包含各项读数的时间加权均值、数据覆盖率和缺口、当天的保护动作和人工干预，还有一节“Frozen readings”（读数冻结），列出当天传感器一直报同一个值的各个时段（例如 `temp stuck at 24 from 08:00 to 10:05`，还没结束的会标 `(still frozen)`；时段是因为传感器被移出检查而结束、并非读数又变了，会再加 `(no longer checked)`；在记录原因之前就关闭的时段标 `(close reason unrecorded)`，不能当作恢复），方便看出哪些数据段不可信。最多列五个时段，还没结束的排在前面，其余按开始时间排；多出的合并成最后一行 `and N more (temp, co2)`，写出被省略时段的传感器名。时间按日报时区显示；不在当天的时间会连日期一起显示，无法显示的时间写作“unknown time”。任何部分都不是模型写的。运行时没有传入范围、作物观察和待办，所以这几部分是空的。
- “Protective actions”（保护动作）一节列出保护规则的每一次写入，算在发出请求的那一天，写明规则、通道和档位，例如 `protect:overheat-light-off: light -> 0`。没有结尾标注，表示这次写入自己的回读确认了该档位。否则会带以下三种结尾之一：
  - `(not set)`：写入已作废、没有发出或被设备拒绝，没有改变设备上的任何东西。
  - `(not confirmed)`：写入可能改变了什么，但不能证明档位已经设好。可能是设备显示了别的档位或模式不对，可能是经插座供电的灯需要两步写入而只完成了一步，也可能是结果未知或档案里没有结果。
  - `(confirmed later)`：起初结果未知，后来的读数显示了该档位。这不能证明是这次写入造成的。
- 重复的保护写入合并成一行。同一条规则在同一通道上接连写入，档位和结尾都相同时，这一行会加上写入次数，以及第一次和最后一次的时间，例如 `protect:overheat-light-off: light -> 0 (not confirmed), 120 writes, first at 14:02, last at 15:01`。同一规则、同一通道出现档位或结尾不同的写入（包括已确认的）时，另起一行；中间夹着其他规则的写入则不会。这两个时间不表示该档位从第一次一直保持到最后一次。没有写次数的一行就是一次写入，所以不会漏算任何一次。各行按各自第一次写入的先后排列，先后以档案的顺序为准，不看时钟：如果时钟被往回调过，最后一次的时间可能早于第一次。夏令时结束那天也可能这样。
- 只有当天设备测到了 PPFD，日报才有日累积光量（DLI）这一行，绝不会用灯的档位去估算。如果当天只有一部分时间测到 PPFD，这一行会标明 `partial sum`（部分累计）和测到的时间占全天的比例；没测到的时间不计入总和，所以真实值可能更高。冻结的读数仍然计入均值和 DLI，请对照“Frozen readings”一节来看。
- 每个项目每个日期只保存一份，存在 `observer.sqlite3` 的 `observer_reports` 表里，并在同一步里排进每个通知渠道的队列：要么都完成，要么都不做。
- 日报在后台生成，期间保护规则和水泵限制照常工作。生成失败，或总共超过 300 秒，会发出一条类型为 `tick_step`、键为 `report` 的告警，5 分钟后再试；已经生成的日报会保留，其余的补齐后告警关闭。

时区名写错，加载配置时不会报错。之后它会表现为一条类型为 `tick_step`、键为 `report` 的告警。

读取已保存的日报**无路由**。只能通过通知渠道看到它。

## 配置通知渠道

渠道的实现在 [`observer/channels.py`](../../../src/growbridge/observer/channels.py)。它们的设置只来自 `serve` 的进程环境，不来自配置文件。[`runtime.py`](../../../src/growbridge/runtime.py) 的 `default_channels` 只有在启动时某个渠道的两个必需变量都已设置，才会建立这个渠道。

| 渠道 | 必需 | 可选 |
| --- | --- | --- |
| Telegram | `GROWBRIDGE_TELEGRAM_TOKEN`（机器人令牌）、`GROWBRIDGE_TELEGRAM_CHAT_IDS`（会话 ID，逗号分隔） | 无 |
| 邮件 | `GROWBRIDGE_SMTP_HOST`、`GROWBRIDGE_EMAIL_TO`（收件地址，逗号分隔） | `GROWBRIDGE_SMTP_PORT`（默认 587）、`GROWBRIDGE_SMTP_USER`、`GROWBRIDGE_SMTP_PASSWORD`、`GROWBRIDGE_SMTP_FROM` |

1. 停掉守护进程。
2. 在启动 `serve` 的环境里设置变量：

   ```sh
   export GROWBRIDGE_TELEGRAM_TOKEN='YOUR_BOT_TOKEN'
   export GROWBRIDGE_TELEGRAM_CHAT_IDS='YOUR_CHAT_ID'
   ```

   `scripts/` 里的安装脚本不会往后台服务里写环境变量，所以装成服务时，要自己把变量加进服务定义。未验证。
3. 启动 `serve`。

渠道的行为：

- Telegram 只向登记的会话 ID 发消息，没有任何读取来信的代码。邮件使用 STARTTLS，只有设了 `GROWBRIDGE_SMTP_USER` 才登录。发件地址依次取 `GROWBRIDGE_SMTP_FROM`、用户名、`growbridge@localhost`。
- 发出的消息有两类：告警，格式是 `[severity] message`；日报，发全文。每条告警发一次；之后每当它的严重程度高过已经发过的级别（例如从 `warning` 升到 `critical`），再发一次。以相同或更低的级别再次触发时不发消息，级别来回摆动时也一样；告警解除时也不发。如果较轻的那条还没有投递出去，较重的会取代它，并从头开始尝试投递。告警解除后再次触发，算一条新告警。
- 渠道返回 `accepted`、`unknown` 或 `failed`。没有被接收的消息 30 秒后重试，之后间隔逐次加倍，最长 30 分钟，一直试到入队满 7 天为止（[`observer/outbox.py`](../../../src/growbridge/observer/outbox.py)）。结果为 `unknown` 表示消息可能已经送到，所以同一条消息可能收到不止一次；这样的消息尝试满 20 次后，每 6 小时才重发一次。邮件渠道在连接、服务器问候或登录失败时，以及服务器拒绝发件人或全部收件人时，返回 `failed`；开始发送之后的其他错误都是 `unknown`。Telegram 只有在消息肯定没有到达任何一个会话时才返回 `failed`；有的会话收下了、有的没有时，结果是 `unknown`，重发时只发给还没有收下的会话。哪些会话已经收下只记在内存里，所以 DiAGRI 重启后，仍在等待的消息下一次重发会再发给所有会话一次。各渠道轮流发送，所以某个渠道中断时积压的消息不会拖住其他渠道。同一渠道上，从未尝试过的消息最先发，然后是尝试次数最少的；每四次发送中有一次留给已经超时 30 分钟以上的消息（如果有）。这些数字是代码里的常量，不是配置项。结果存不下来时（例如磁盘满了），DiAGRI 会先记在内存里，直到能存为止：已被接收的消息不会重发，也不算没投递出去，其余的仍按上面的间隔重试；只有 DiAGRI 在此期间重启，才可能再发一次。
- `tick_step` 和 `ledger_unwritable` 例外：解除后 30 分钟内又出现同一个故障（步骤或原因，以及错误信息，都与告警打开时相同），就重新打开原来的告警。工作台上重新等人读，但不再发消息，所以时好时坏的磁盘不会刷屏。磁盘错误里出错的文件名不算不同。同一个步骤因为别的错误失败，算新告警，会发消息。其他告警（例如水泵和运行健康的）每次都算新告警，每次都发消息。
- `observer.sqlite3` 写不进时（被别的程序锁住、磁盘满、文件只读或损坏、磁盘报错），新告警留在内存里，工作台上看得到。严重的直接从内存马上发出，每个渠道一次，重试照旧，期间已经解除的也发。较轻的等文件能写后再发。能写后全部存入，时间是发生时的时间，不会再发一次。不是锁的故障，最多每 10 秒试写一次。文件损坏后不再写它，直到有人修好文件并重启服务。内存里最多保留 1,000 条已解除的告警；没解除的一条也不丢。崩溃，或者文件仍写不进就停止服务，会丢掉还在内存里的告警；重启后仍然存在的问题会重新报，可能多发一次消息。停止时，日志会写明丢了哪些告警（类型和键，不含内容），以及丢了几条通知。

目前没有发送测试消息的命令。要确认投递是否正常，看 `GET /wb/alerts`：已配置渠道上的某条通知 900 秒还没投递出去时，`run_health` 告警里会点名 `oldest_undelivered_alert`。告警本身随时可以在这个路由读到，和有没有渠道无关。

### 一个渠道都没配时

两个渠道都没配置时，`serve` 的行为如下，已在模拟设备上核对过：

1. 告警和日报都不会入队等待发送。告警照常记录，日报照常保存。
2. 启动时产生警告级告警 `notify_unconfigured`。下次 `serve` 带着渠道启动时，它会被解除。
3. 运行健康不受影响：`oldest_undelivered_alert` 只统计记在有发送器的渠道名下的通知。
4. 以后配置了渠道并重启，所有仍未解除的告警会入队并从这个渠道发出。这期间已经解除的告警和已经生成的日报不会补发。

去掉一个渠道时也一样：已经记在它名下的通知保持 `pending`，不再计入运行健康；仍未解除的告警会在剩下的渠道上入队。

目前没有清空队列的命令。7 天内一直没有被接收的通知会被放弃：不再发送，不再让 `oldest_undelivered_alert` 不通过，服务日志里记一次，写明事件编号和渠道。DiAGRI 启动时已经超过 7 天的通知，以及已去掉的渠道名下的通知，也是这样处理。告警本身仍留在工作台上。它以后如果变得更严重，更严重的消息会作为新消息发送，重新计 7 天。更严重的消息取代一条仍在等待的消息时，如果那条入队已超过一天，也重新计 7 天，`oldest_undelivered_alert` 的 900 秒随之重新计时；否则沿用原来那条的入队时间。

这 7 天按主机时钟计算。如果主机时钟被拨快了 7 天或更多，而 DiAGRI 又重启了，重启前入队、还没投递出去的通知会被放弃，日志里同样记一次。

### 服务启动不了时

服务因数据库或它所在的磁盘启动不了时，不会产生告警，也排不进待发列表。DiAGRI 模式下（`auto_research` 开着），它自己给每个配置好的渠道发一条严重通知（[`start_notice.py`](../../../src/growbridge/start_notice.py)）：“DiAGRI cannot start (disk full). Protection, watering and the workbench are not running. ...”

- **什么时候发。** 连续启动失败满 60 秒才发，不会每次重启都发。成功启动一次，或 10 分钟内没有失败的启动，这次故障就算结束；下一次失败算新的故障，重新计 60 秒，也会另发一条。故障解除后不另发消息。
- **再试。** 渠道没收下时，由之后失败的启动再试，间隔和其他通知相同，最多 7 天。已经收下的会话不再收到。
- **记下什么。** `$XDG_RUNTIME_DIR`、`/dev/shm` 或临时目录里的一个小文件记着发过什么，不含会话编号、地址和原文。这个文件写不下时（例如磁盘已满的 Mac）不发通知，日志会写明。
- **不发的情况。** 配置错误、程序错误，或者另一个服务持有 `daemon.lock`。

## 发给外部监控的心跳

已经实现的部分，在 [`observer/health.py`](../../../src/growbridge/observer/health.py) 和 [`observer/channels.py`](../../../src/growbridge/observer/channels.py) 里：

- 两个信号：主机心跳每次发信号时都发；运行心跳只在运行健康正常时发。运行健康不正常时，改发失败信号，并停发运行心跳。
- 运行时每 60 秒发一次信号（[`runtime_heartbeat.py`](../../../src/growbridge/runtime_heartbeat.py) 的 `HEARTBEAT_SECONDS`），运行健康由好变坏或由坏变好时立即再发一次。外部监控的宽限期要设得比 60 秒长。
- `HeartbeatChannel` 从某个环境变量里读 URL：发心跳时请求这个 URL，报失败时请求这个 URL 加上 `/fail`。
- 信号发不出去时，产生告警 `external_monitor`，键是 `host` 或 `run`。

### 怎样配置

`serve` 读取两个环境变量（[`runtime_heartbeat.py`](../../../src/growbridge/runtime_heartbeat.py)，由 [`cli.py`](../../../src/growbridge/cli.py) 的 `_serve_auto_research` 调用）。两个都填监控服务给你的 URL，例如 Healthchecks.io 的 ping 地址：

| 变量 | 信号 |
| --- | --- |
| `GROWBRIDGE_HEARTBEAT_HOST_URL` | 主机心跳。 |
| `GROWBRIDGE_HEARTBEAT_RUN_URL` | 运行心跳。失败信号发到同一个 URL 加上 `/fail`。 |

- **两个都设或者都不设。** 两个都设时，`serve` 发送心跳。只设一个时，`serve` 拒绝启动，并说明缺哪个变量：只监控一半的故障，看起来像有监控，其实没有。空白值按未设置处理。
- **都不设。** 不发任何请求。运行时发出常驻警告告警 `monitor_unconfigured`（键 `heartbeats`），下次 `serve` 带着两个变量启动时自动解除。
- **URL 是机密。** 只从环境变量读取，在发送信号时才读。它不会出现在任何日志行、告警文本、错误信息或 `repr` 里。请求 URL 从不写进日志：`serve` 以 INFO 级别运行，HTTP 库在这个级别会记录每个请求的 URL，所以 [`logging_setup.py`](../../../src/growbridge/logging_setup.py) 把 `httpx` 和 `httpcore` 的日志级别固定在 WARNING。这同时保护了 Telegram 机器人令牌，它是 Bot API 请求路径的一部分。
- 监控服务的宽限期要设得比 60 秒长；心跳停了，由监控服务自己向手机发告警。

未验证：心跳只用假的 HTTP 客户端测试过，没有任何信号发到过真实的监控服务。

运行健康本身每次评估都会计算，结果体现为 `run_health` 告警。探测项和阈值如下：

| 探测项 | 什么情况下不通过 |
| --- | --- |
| `growbridge_response` | 60 秒没有收到设备的数据包。 |
| `executor_evaluation` | 30 秒没有执行 Agent 的评估。 |
| `capture` | `stale_seconds` 秒内没有样本；有阶段管着设备时，改用运行单的 `sampling.max_gap_seconds`。 |
| `archive_write` | 600 秒没有写入项目档案。 |
| `control_write` | 等着写进 `control.sqlite3` 的内容有 60 秒写不进，不论什么原因，被锁也算。 |
| `alert_write` | 告警、通知或发送结果有 600 秒存不进 `observer.sqlite3`，不论什么原因：从第一次失败算起，直到等着的全部存好。文件损坏时，一直到重启服务都不通过。 |
| `oldest_undelivered_alert` | 已配置渠道上有通知 900 秒还没投递出去。 |
| `offsite_backup` | 最近一次备份早于两个备份间隔。只有配了 `backup_dir` 才检查。 |

## 配置备份

1. 停掉守护进程。
2. 填写配置项：

   ```toml
   backup_dir = "/absolute/path/to/backup"
   backup_interval_seconds = 21600
   ```

   目录要放在和数据目录不同的介质上。代码不检查这一点。间隔最小 60 秒，默认 21600（6 小时）。
3. 启动 `serve`。第一次备份在第一次评估时开始。完成后目录里有十二个文件：`control`、`workflow`、`archive`、`observer`、`compute` 和 `agents`，各有一个 `<name>.sqlite3` 和一个 `<name>.sqlite3.manifest.json`。

工作方式（[`runtime_backup.py`](../../../src/growbridge/runtime_backup.py)、[`archive/backup.py`](../../../src/growbridge/archive/backup.py)）：

- **多久一次。** 六个数据库各自记着上次成功备份的时间，其中最早的那个超过间隔，就开始一次备份。备份在后台进行，不会拖住执行 Agent。
- **一致性。** 每个数据库通过一个单独的只读连接、在同一个读事务里复制，所以副本是一个一致的状态，写入方也不会被阻塞。
- **完整性。** 副本先用 `PRAGMA integrity_check` 检查，通过后才替换上一份备份。复制或检查失败时，上一份备份原样保留。清单文件记录该文件的 `sha256`、`size` 和 `created_at`（UTC 秒）。
- **只留一代。** 每次备份都会覆盖上一份。要保留更早的副本，需要自己安排。
- **失败时。** 产生带有错误信息的 `backup` 告警，300 秒后才会再试。没配 `backup_dir` 时，`backup_unconfigured` 警告一直挂着。

**不在备份里的东西：** 桥接收到的样本历史 `growbridge.sqlite3`，备用的控制记录 `control_late.sqlite3`，数据目录下 `archive/` 里的文件（数据快照文件），`agent_work/` 里的文件（研究报告文件），`host_id` 文件，以及配置文件。数据库里保存的是这些文件的记录和摘要，不是文件本身。

想手动检查一份备份，把文件和清单对一下即可，例如 `shasum -a 256 /absolute/path/to/backup/control.sqlite3`。这用的是产品之外的工具。

## 恢复备份

目前没有恢复命令。下面的步骤没有测试覆盖；只有一个测试打开备份文件，确认里面的记录和原库相同（[`tests/archive/test_archive_storage_backup.py`](../../../tests/archive/test_archive_storage_backup.py)）。

**只有 `growbridge.sqlite3` 丢了或坏了时，什么都不用恢复。** 停掉守护进程，把 `growbridge.sqlite3` 和它的 `-wal`、`-shm` 中剩下的文件一起移走，再启动 `serve`。六个数据库和 `control_late` 开头的文件都不要动，也不要提高恢复编号。服务会新建一个文件，新读数立刻开始归档。丢失的只有还没归档的读数。以后找到原文件，停掉服务，三个文件一起换回，换下来的也留着；已归档的读数不会重复。

其他情况：

1. 停掉守护进程。如果它还在运行、告警 `ledger_unwritable` 开着，先照[故障处理手册](Troubleshooting-Runbook.md#其他告警)那一行的次序做：备份准备好，在现场确认水泵已关，然后才停。换新机器时，先做[故障处理手册](Troubleshooting-Runbook.md)里“从备份恢复或更换写入主机”的第 1 步。
2. 逐个把备份文件和清单核对一遍。换新机器、而旧机器的六个数据库都完好时，用不到备份（见第 3 步）。
3. 把数据目录里这六个数据库原有的 `*.sqlite3` 文件，以及旁边的 `-wal` 和 `-shm` 文件移走，再把六个备份文件复制进来；换新机器时，旧机器自己的六个数据库如果完好，就改用它们。

   还有两个文件不在备份里。`growbridge.sqlite3` 里有备份之后收到的读数，启动后会自动补进档案。`control_late.sqlite3` 里可能有某次关泵、某个未知结果或水泵联锁的唯一记录。它们各自和旁边的 `-wal`、`-shm` 文件（如果有）是一套，不能分开。正常停止后没有这两种文件，崩溃后会留下。

   - **在同一台机器上**，只移走六个数据库的文件，这两个留在原处。如果 `growbridge.sqlite3` 也丢了或坏了，把它那三个文件中剩下的一起移走。这时，备份之后、丢失之前的读数找不回来，除非以后找到原文件（见上文）。
   - **换新机器时**，不管哪种情况，先到现场确认水泵已关。等旧机器的服务停掉、再也不能写入之后，从旧机器的数据目录复制。要在第 4 步之前做：那条命令第一个打开控制记录，会接收 `control_late.sqlite3` 里的内容。每个文件都连同旁边的 `-wal` 和 `-shm`（如果有）一起复制。
     - **六个数据库：** 六个都完好时，复制它们，不用备份文件。它们记到停止那一刻，备份只记到做备份的时候。检查方法：先复制到一个空文件夹，对每个副本运行 `sqlite3 <文件> "PRAGMA integrity_check"`（产品之外的工具），必须回答 `ok`。有一个不完好，就用六个备份文件；两种不要混用，因为它们的记录互相引用。
     - **`control_late.sqlite3`：** 两种情况都要复制。
     - **`growbridge.sqlite3`：** 完好才复制。坏了就不要带过去，它可能让服务启动不了；服务会新建一个文件，丢失的只有还没归档的读数。

     用旧机器自己的数据库时，第 4 步同样要做。
4. 提高恢复编号：

   ```sh
   .venv/bin/growbridge recovery bump --reason "restored from backup"
   ```

5. 接着从[故障处理手册](Troubleshooting-Runbook.md)里“从备份恢复或更换写入主机”的第 4 步往下做：登记新机器、启动 `serve`、重新批准安全配置、逐个查看阶段。

**恢复对恢复编号有什么影响。** 把文件复制回去本身什么都不改变：恢复回来的控制数据库带着做备份或复制那一刻的恢复编号，也没有任何机制能发现“发生过一次恢复”。让恢复变得安全的是第 4 步。它把编号加一，撤销所有写入权，作废排队的写入和所有审批，把没结束的阶段都移到 `recovery_check`，并让此前的会话和安全配置审批全部失效。为什么必须这样做，见[控制与安全模型](Control-and-Safety-Model.md)。

## 另见

- [启用 DiAGRI](Enable-DiAGRI.md)
- [故障处理手册](Troubleshooting-Runbook.md)
- [配置参考](Configuration-Reference.md)
- [数据、档案与可追溯性](Data-Archive-and-Traceability.md)
- [状态与已知限制](Status-and-Known-Limitations.md)
