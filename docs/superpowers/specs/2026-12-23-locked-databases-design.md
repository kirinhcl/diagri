# 告警库、工作流库或控制账本被锁时不挡住保护和关泵（设计）

**日期：** 2026-12-23 · **状态：** 团队设计（T-0256） · **分支：** `fix/locked-databases`（从 `origin/main` b429a0df 开）

## 1. 为什么

保护规则、关泵计时和所有同步的数据库写入共用一个事件循环。别的程序锁住 `observer`、`workflow` 或 `control` 库时，每次写入让循环停约 5 秒。控制账本还有更严重的问题：设备命令必须先记账再发送，账记不进去，**关泵命令就根本不发**。[存档库的设计](2026-12-23-sample-archive-lock-design.md)解决了存档，本设计解决这三个库。

### 服务器上怎么会被锁

少见。备份和报告用只读连接，不占写锁；服务自己每个库只有一个写连接。剩下的是：

- 有人在服务器上用数据库工具打开文件，改了没提交，或工具卡死。没有时间上限。
- 服务运行时执行会写库的命令，如登记写入主机（`control`）、添加操作员（`workflow`）。通常只占一瞬间。

因为少见，本设计不加写线程，也不改 tick 的顺序。因为后果可能是水泵一直开着，控制账本必须有明确的规则。

## 2. 实测

草稿脚本，真实运行时加模拟设备，Python 3.14，开发用的电脑，没有配置备份。服务器没有测。另一个连接执行 `BEGIN IMMEDIATE` 后不放手。

| 被锁的库 | 每个 tick | 联锁关泵 | 操作员关泵 | 计划开 2 秒的泵，何时发出关泵 |
| --- | --- | --- | --- | --- |
| 没有 | 0.002 秒 | 已发，已确认 | 已发，已确认 | 2.0 秒 |
| `observer` | **15.6 到 16.2 秒** | 已发，已确认 | 已发，已确认 | **11.1 秒** |
| `workflow` | **5.4 秒** | 已发，已确认 | 已发，已确认 | **5.9 秒** |
| `control` | 0.003 秒（这时没有要写的） | **没有发出**，5.4 秒后报错 | **没有发出**，10.6 秒后报错 | 2.0 秒，但结果没记下，账本停在“可能已发送” |
| 采集库 `growbridge` | 第一个 5.3 秒 | 已发，**没有确认** | 已发，**结果未知** | 2.0 秒，但没有确认，联锁被置上 |

把前三个库的等待时间改成 0 再测：最慢的 tick 0.003 秒，这三个库被锁时开 2 秒的泵都在 2.0 秒发出关泵；控制账本被锁时，联锁和操作员的关泵命令仍然不发。所以不等锁解决“停住”，控制账本还需要第 4 节的规则。

存档步骤的安全审查另测到：刚启动或有 `samples_waiting` 要关闭时，`observer` 被锁会让保护规则之前的存档步骤每个 tick 停约 5.3 秒。

### 循环上的写入

以下按代码读出，没有逐项测：

| 库 | tick 里的写入 | 设备和操作员路径上的写入 |
| --- | --- | --- |
| `observer` | 各步骤的告警。**没有告警要关闭时，`resolve` 也执行一次 `UPDATE`，也要写锁。** 每条打开的告警每个 tick 还为每个通知渠道开一次事务 | 看门狗的告警，在保护规则之前 |
| `workflow` | 任务到期检查每个 tick 都开写事务，没有到期的也开；阶段事件有变化才写 | 联锁关泵没确认时向阶段报告、看门狗的干预记录，两者都在保护规则之前；操作员关泵发送前先登记到手动会话 |
| `control` | 每次设备写入至少三次：意图、可能已发送、结果。保护写入之前还有一次“作废排队的写入” | 联锁和看门狗关泵、操作员关泵、开泵（冷却时间、意图）、联锁标志、边缘报告 |

每次写入最多等约 5 秒，期间保护写入、关泵计时、操作员的关泵和联锁重发全部推迟。

## 3. 共同做法：不等锁

`Database.never_wait()` 把这个连接的等待时间设为 0，之后所有写入，包括单条语句，锁着就立刻报 `is_busy` 的错误。`wait=False` 和线程用的事务结束时恢复成连接自己的值，不再固定恢复成 5 秒。

- 对三个库各调用一次，时机是 `Runtime.start()` 结束时，包括没登记为写入主机而提前返回的情况。启动过程照旧最多等 5 秒，这时还不允许开泵。
- `Database.locked_since`（单调时钟）记下第一次遇到锁的时间，只在开始和结束各写一行日志。已知被锁的库，健康步骤每个 tick 用一个空的 `wait=False` 事务探一次，成功就清除。
- 读不受影响：WAL 模式下写锁不挡读。

不等锁以后，再试一次几乎没有成本。所以**不需要间隔 30 到 60 秒，也不需要把任何步骤移到执行器之后**。

没选的做法：

| 做法 | 为什么不选 |
| --- | --- |
| 等待时间改成 0.1 秒 | 一个 tick 有好几次写入，仍会累加 |
| 间隔重试，或放到执行器之后 | 每次试仍停 5 秒，关泵计时照样晚 |
| 写线程 | 发送前仍要等意图写好，没有解决关泵 |
| 服务一直独占数据库文件 | 备份和只读工具也打不开了 |

## 4. 控制账本：规则

> **意图必须先记下，字节才能离开。账本被锁时，只有关泵和保护写入可以改记到备用账本，记好就发；其他写入一律拒绝，设备不动。关泵即使连备用账本也写不进，也照发。**

| 命令 | 账本被锁 | 账本被锁，备用账本也写不进 |
| --- | --- | --- |
| 联锁、看门狗、操作员的关泵（泵，档位 0） | 意图记到备用账本，立刻发送 | 记在内存和服务日志，**仍然发送** |
| 开泵运行到时间或提前结束的关泵 | 照旧立刻发送：它属于开泵时已记好的那次运行。结果记到备用账本 | 同上，仍然发送 |
| 保护写入（已批准的安全规则的档位） | 意图记到备用账本，立刻发送 | **不发送**，这个 tick 失败并告警，下个 tick 再试 |
| 开泵、阶段、照护、空闲、手动、设备测试 | 不发送，拒绝并说明原因；执行器下个 tick 自己再试，人要再按一次 | 不发送 |

**理由。** 停水在任何状态下都是安全的方向，已有的规则也已允许它越过联锁和未知结果。漏掉一次关泵的损失是淹水，漏掉一条记录的损失是一处可以从日志补回的缺口。保护写入只能写人已批准的档位，等待会伤到植物；但它会改变处理条件，所以必须有一份落盘的记录。其余命令晚几秒没有危险，不值得为它们放宽。

**错了的代价。** 规则太严：锁多久，泵就可能开多久。规则太宽：设备被改了而账本里没有，实验记录不可信，之后的写入也会按错误的状态判断。备用账本就是为了两边都不发生。

### 4.1 备用账本

`data_dir/control_late.sqlite3`，表结构与控制账本相同，平时是空的。它在正常启动时打开；打不开就按“写不进”处理，不挡启动。用 SQLite 是为了直接沿用同一套代码和落盘保证。

新文件 `control/late_ledger.py` 的 `LateLedger` 扩展 `Ledger`，`ControlService` 改用它。

**能写进备用账本的，只有：**

1. 发送之前：上表关泵和保护写入的意图；操作员按下关泵的事件；把排队的写入改成“作废”。
2. 发送之后：**任何**命令的结果。已经发出的命令，结果一定要记下。
3. 联锁标志的**置上**，以及联锁、关泵和边缘保护未撤下的事件。

不能写进去的：发放或收回写入权、安全规则、恢复编号、**清除**联锁、现场检查、冷却时间。

**只有锁（`is_busy`）才改用备用账本。** 磁盘满、文件损坏照旧报错。

**读：** 单个动作、按状态列动作、未知结果、联锁标志和事件，都合并两本账，同一动作以备用账本为准。因此重复的请求编号、联锁和“有未知结果就不写”在锁期间照样有效。

**合并：** 备用账本不空时，每次写入之前和每个执行步骤开始时，先试着在主账本的一个事务里全部写入，成功后再清空。合并之前，后来的写入继续进备用账本，次序不会乱。每批有一个编号，与内容在同一事务里写进主账本；写入后、清空前崩溃，下次看到编号相同就只清空，不会重复。启动时先合并，再处理上个进程没完成的动作。

内存里的那一份只给关泵用，也参加合并。进程在合并前崩溃时只剩日志。

### 4.2 联锁

- 锁期间关泵已确认，但联锁清不掉：联锁保持置上，不算这次关泵失败，不向阶段报“未确认”。
- 现在的规则是，旧写入路径已确认停止时，联锁关泵每个 tick 都发，因为下一次确认就会清除联锁。账本被锁时清不掉，所以这时改按已有的 30 秒间隔重发，前提不变：最近的状态显示泵是关的。放锁后的下个 tick 立即再发一次并清除。
- 没有确认的关泵仍然每个 tick 重发。

### 4.3 拒绝

新拒绝原因 `ledger_locked`（类别 `unsettled`）：“另一个程序占用了控制记录，这次操作没有发给设备。请稍后再试；一直这样就通知管理员。”意图已记下、“可能已发送”没写成时，字节还没离开，这条改为作废。

## 5. 告警库

`AlertBook` 在库被锁时把告警留在内存，对调用者来说一切照常：

- `raise_alert` 照常合并或新建，返回带编号的告警。`resolve` 和 `open()` 也看内存里的内容。所以调用者不用改，也不会漏掉只报一次的告警。
- 放锁后，下一次写入或健康步骤先把内存里的全部写入，时间用发生时的时间，编号不变，然后排队通知。锁期间开了又关的告警也会写入并通知一次。
- 没有打开的告警时，`resolve` 只读不写。通知已经排过、严重程度没变时，`queue_alert` 只读不写。
- 操作员把告警标为已读：锁着就报错，请再按一次。
- 进程崩溃会丢掉内存里的告警，和现在写不进时一样。停机时不等锁地试写一次。

锁期间通知发不出去，因为待发列表也在这个库里。为了不至于没人知道，运行健康检查增加一项 `alert_write`：告警库被锁满 600 秒算失败，外部心跳随之报失败。这与 `archive_write` 的时限相同。

## 6. 工作流库

- 任务到期检查先读，有到期的才开写事务。
- 阶段事件（关泵未确认、断线、暂停等）锁着就立刻报错。执行器和卡住读数检查现在就会在下个 tick 重报，保持不变；补测试。
- 系统写的干预记录（看门狗的意外浇水、边缘关泵）现在写不进就丢了。改为留在内存，带着发生的时间，由恢复步骤每个 tick 再试，成功后照常抄进存档。
- 操作员关泵登记到手动会话时锁着：照现有规则记日志，关泵照发。账本里的触发来源仍写明是哪个会话。
- 人的操作锁着就立刻失败，请再按一次。以前 5 秒以内的锁会等到写成，现在也会失败；这是为了不停住关泵计时而接受的代价。接口返回 503 和 `database_locked`，不再是没有说明的内部错误。

## 7. 用户和设备看到什么

- 三个库任何一个被锁，保护规则、看门狗和关泵计时都不再停顿。
- 控制账本被锁时，关泵和保护写入照常发到设备，之后账本里能查到。其他设备写入暂停，直到放锁。
- `control` 或 `workflow` 被锁满 60 秒，出现新告警 `database_locked`，级别严重，键和参数 `database` 为库名，恢复后自动关闭：

| | 中文 | 英文 |
| --- | --- | --- |
| `control` | 另一个程序占用控制记录已超过 1 分钟。关泵和保护动作照常，其他设备操作都暂停。 | Another program has held the control records for over a minute. Pump-offs and protection still work; every other device action is on hold. |
| `workflow` | 另一个程序占用实验流程记录已超过 1 分钟。保护动作照常，阶段的变化和操作员的操作记不下来。 | Another program has held the workflow records for over a minute. Protection still works; stage changes and operator actions cannot be saved. |
| 处理办法 | 如果有人在服务器上用其他软件打开了这个文件，请关掉。一直不关就通知管理员。 | If someone has this file open in another program on the server, close it. If the alert stays open, tell an administrator. |

`tick_step` 告警的规则不变：步骤真的有东西写不进而报错时照旧立即告警。

## 8. 采集库不并进来

不能共用一套做法：采集库不走 `Database`，等待写入的读数要有自己的有序队列，而且 T-0268 要改同一处写入（读数和归属一起存）。它是单独的任务 T-0255，已经先做完（见[它的设计](2026-12-23-locked-collection-database-design.md)）。

但它比“丢一条读数”更急。按代码，`Bridge.packet` 先存读数，再把设备的回应交给等它的命令；存读数报错时，回应就没有交出去。实测结果是关泵已发却没有确认，联锁被置上。T-0255 至少要做到：回应先交出去，存读数不等锁也不影响它。

## 9. 分成三个 PR

每个单独合并都安全，每个都要安全审查。

| 顺序 | 内容 | 为什么单独合并也安全 |
| --- | --- | --- |
| **A. 告警库** | `never_wait`、`locked_since`、第 5 节 | 不改设备命令；停顿最长的一处先去掉 |
| **B. 控制账本** | 第 4 节、`database_locked`（`control`） | “不等锁”和备用账本必须在同一个 PR：只做前者，现在等 3 秒能发出的关泵会立刻失败 |
| **C. 工作流库** | 第 6 节、`database_locked`（`workflow`）、503 | 失败的写入都由已有或新加的重试补上 |

B 最重要，但要等 T-0139 合并，因为两者都改 `control/service.py` 和 `control/ledger.py`。A 可以先做。T-0255 排在这三个 PR 之前，已经合并。

T-0139 比较账本和存档时只读主账本。锁期间存档可能比主账本更新，按它的规则不动；合并后两边一致。

### 要改的文件（开发的认领）

**A**

- `src/growbridge/archive/db.py`、`src/growbridge/observer/alerts.py`、`src/growbridge/observer/late_alerts.py`（新）、`src/growbridge/observer/outbox.py`
- `src/growbridge/runtime_locks.py`（新：探锁、写入留下的告警、排队通知）、`src/growbridge/runtime.py`
- `src/growbridge/web/workbench/i18n/` 的 `codes.en.js`、`codes.zh.js`（`probe.alert_write`）
- `tests/archive/test_archive_db_wait.py`、`tests/observer/test_observer_late_alerts.py`（新）、`tests/test_runtime_locked_observer.py`（新）、`tests/web/fixtures/known-codes.json`
- `docs/wiki/{en,zh-CN}/` 的 `Notifications-Reports-and-Backup.md`、`Troubleshooting-Runbook.md`、`Code-Structure-and-Extension-Points.md`、`Status-and-Known-Limitations.md`
- `changelog.d/fix-locked-alert-database.md`（新）

**B**

- `src/growbridge/control/late_ledger.py`（新）、`src/growbridge/control/ledger.py`、`service.py`、`sending.py`、`service_checks.py`、`refusals.py`、`pump_guard.py`。`service.py` 已有 781 行，新代码放进新文件
- `src/growbridge/executor/interlock.py`、`src/growbridge/ports.py`、`src/growbridge/sim/control.py`
- `src/growbridge/runtime.py`、`src/growbridge/runtime_locks.py`、`src/growbridge/codes.py`、`src/growbridge/denial_codes.py`
- `i18n/` 的 `codes.*.js`、`messages.*.js`、`denials.*.js`
- `tests/control/test_control_late_ledger.py`（新）、`tests/control/test_control_locked_ledger.py`（新）、`tests/control/test_control_denial_reasons.py`、`tests/control/test_fake_control_port.py`、`tests/executor/test_executor_locked_ledger.py`（新）、`tests/test_runtime_locked_control.py`（新）、`tests/workbench/test_message_codes.py`、`tests/web/fixtures/` 的 `known-codes.json` 和 `message-codes.json`（后者由脚本生成）
- `docs/wiki/{en,zh-CN}/` 的 `Control-and-Safety-Model.md`、`Denial-Codes-and-Events.md`、`Architecture.md`（新的数据文件）、`Troubleshooting-Runbook.md`、`Code-Structure-and-Extension-Points.md`、`Status-and-Known-Limitations.md`
- `changelog.d/fix-locked-control-ledger.md`（新）

**C**

- `src/growbridge/workflow/tasks.py`、`src/growbridge/workflow/service.py`、`src/growbridge/workflow/late_interventions.py`（新）
- `src/growbridge/runtime.py`、`src/growbridge/runtime_locks.py`、`src/growbridge/api.py`、`src/growbridge/workbench/api.py`、`src/growbridge/codes.py`、`src/growbridge/denial_codes.py`、`i18n/` 的 `messages.*.js` 和 `denials.*.js`
- `tests/workflow/test_workflow_locked.py`（新）、`tests/tasks/test_task_expire_locked.py`（新）、`tests/test_runtime_locked_workflow.py`（新）、`tests/workbench/test_workbench_locked.py`（新）、`tests/web/fixtures/message-codes.json`
- `docs/wiki/{en,zh-CN}/` 的 `Denial-Codes-and-Events.md`、`Troubleshooting-Runbook.md`、`Code-Structure-and-Extension-Points.md`、`Status-and-Known-Limitations.md`
- `changelog.d/fix-locked-workflow-database.md`（新）

## 10. 测试

先写测试，全部用模拟设备。锁由测试的第二个连接用 `BEGIN IMMEDIATE` 握住。“没有等锁”的判断是用时少于 2 秒。

**A**

1. `never_wait` 之后，单条语句和事务都立刻报锁；`wait=False` 和 `transaction_in_thread` 之后等待时间仍是 0。没调用的库仍是 5 秒。
2. 真实运行时，`observer` 被锁，三个 tick 各少于 2 秒，没有失败的步骤；开泵 2 秒，关泵按时发出。
3. 锁期间新开、重复、变严重、关闭、开了又关的告警：放锁后各一条，编号、次数、时间和级别正确，通知各排一次。
4. 没有打开的告警时，`resolve` 在锁着时成功且不写。同一告警在锁前已打开、已读，锁期间变严重：放锁后重新等人读。
5. 锁满 600 秒 `alert_write` 失败，心跳报失败；放锁后恢复。时间用假时钟。

**B**

6. 账本被锁：联锁、看门狗、操作员的关泵和保护写入都发出，**发出第一个字节时备用账本已有意图**（由模拟设备在收到命令时检查）。放锁后主账本有完整的最终记录，备用账本为空。
7. 备用账本也写不进：关泵照发，日志有记录，放锁后补进主账本；保护写入不发，tick 失败，恢复后下个 tick 发出。
8. 开泵、阶段、照护、空闲、手动、设备测试写入：设备没有收到任何命令，原因是 `ledger_locked`，放锁后能正常写。模型身份仍不能关泵或写设备。
9. 开泵途中被锁：关泵按时发出。已确认则放锁后记录为已确认；没有确认则联锁置上，锁期间也读得到，下个 tick 重发。
10. 保护写入作废了排队的普通写入，之后立刻放锁：那条普通写入不会发出。
11. 同一请求编号在锁期间和放锁后重复：只发一次。
12. 在四处模拟崩溃后重启：意图记下后、发送后、合并事务提交后、清空后。没有丢失或重复的记录；发送过但没有结果的泵命令使联锁置上。
13. 关泵已确认而联锁清不掉：30 秒内不重发，不向阶段报未确认；放锁后的下个 tick 再发并清除。泵的状态变成开或读不出：立即重发。
14. 磁盘满（用 `max_page_count` 模拟）不走备用账本。
15. 锁 59 秒没有告警，60 秒一条，放锁后关闭。

**C**

16. `workflow` 被锁，没有到期任务：tick 不失败、不停顿。
17. 联锁关泵没确认且阶段事件写不进：保护规则在同一个 tick 照常写设备；放锁后事件只记一次。
18. 看门狗和边缘的干预记录在放锁后写入一次，时间是发生时的时间，存档里也只有一条。
19. 操作员关泵在有手动会话时照发。人的其他操作返回 503 和说明，工作流状态没有改一半。

新代码不加 `await`，也不用超时或取消。开泵途中的测试依赖现有的 `asyncio.timeout`，由 CI 在 3.11 和 3.13 上跑。

### 安全审查重点

- 能进备用账本的写入只有 4.1 列的几类；开泵和模型没有任何新路径。
- 字节离开之前的那一刻，记录在哪里；关泵的每条路径是否都不会被账本的锁挡住。
- 合并的次序、崩溃和重复；联锁不会因为合并或只读一本账而消失。
- 对照[控制与安全模型](../../wiki/zh-CN/Control-and-Safety-Model.md)：没有给模型任何权限，没有设备步骤移到后台，tick 的顺序不变。

## 11. 不做

- `agents`、`compute` 库被锁。按代码，有模型任务或计算时它们也会停住循环；没有时实测 tick 不受影响。另开任务。
- 账本因磁盘满或损坏写不进时的关泵。按代码，现在同样不发，值得另开任务，优先级高。
- 服务启动时账本就被锁：照旧等 5 秒后启动失败。
- 账本读不出来（如别的程序独占整个文件）。
- 备份不包含备用账本：它只在锁期间有内容。
- 不查是谁占着锁，也不强行解锁。

## 12. 决定

1. `observer`、`workflow`、`control` 三个库在启动完成后一律不等锁，失败后下个 tick 再试；不设 30 到 60 秒的间隔，不改 tick 的顺序。
2. 控制账本被锁时，关泵和保护写入先记到备用账本再发；其他设备写入拒绝，不发送。
3. 关泵在两本账都写不进时仍然发送，记在内存和日志；保护写入必须有一份落盘的记录才发送。
4. 已经发出的任何命令，结果都可以进备用账本；联锁只能在那里置上，不能清除。
5. 备用账本只在锁（`is_busy`）时使用；合并在一个事务里，按批次编号防重复，先合并才写新的。
6. 联锁清不掉只是因为账本被锁时，已确认的关泵按 30 秒间隔重发。
7. 告警在锁期间留在内存，放锁后按发生时间写入；崩溃会丢。告警库被锁满 600 秒算运行不健康。
8. 系统的干预记录在工作流库被锁时留在内存再试；人的操作立刻失败并说明。
9. `control`、`workflow` 被锁满 60 秒发严重告警 `database_locked`。
10. 采集库留给 T-0255，但优先级提高，因为它被锁时设备命令无法确认。
11. 三个 PR，顺序 A、B、C；B 在 T-0139 之后。
