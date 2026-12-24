# 动作记录写不进存档时告警并补写（设计）

**日期：** 2026-12-22 · **状态：** 团队设计（T-0139） · **分支：** `fix/action-archive-retry`（从 `origin/main` 18ba0a8f 开）

本设计按 PR #166（冻结快照移出事件循环）已合并来写。开发时（2026-12-23）`main` 还多了 PR #180：“不等锁”的写法 `Database.transaction(wait=False)` 和 `is_busy` 已经有了，这里直接使用，不改 `archive/db.py`；样本归档也不再等锁。PR #170 的操作员关泵（`operator_pump_off`）走同一条抄写路径，也包括在内。

## 为什么

控制服务每次改动作状态，先写自己的账本（`control.sqlite3`），再抄一份到研究存档（`archive.sqlite3`）。抄写失败时，`ControlService._publish` 只记一行日志。设备和账本都没错，但存档、快照和导出从此缺这条记录，没有人知道，也不会补。进程恰好在两次写之间退出，结果相同。

干预记录的抄写（`runtime_mirror.py`）失败时会告警，但**也不重试**：工作流交出一次就清空待发列表。所以没有现成的重试可以复用，本设计也不改它。

另有一处影响设备：抄写发生在发送设备命令之前。用脚本实测，存档库被别的连接锁住时，这次抄写会让整个事件循环等 5.4 秒（SQLite 默认的等待时间）才报错。

## 用户和设备看到什么

- 抄写失败后最迟下一个 tick（约 1 秒）出现告警，系统每个 tick 自动补写，补齐后告警自动关闭。
- 设备写入不再等被锁住的存档库，也不会因为存档失败而失败。
- 每次启动后，系统在后台核对一遍账本和存档，把以前丢的也补上。
- 控制权不变：补写只读账本、只写存档，不向设备发任何东西，也没有给模型角色新入口。

## 真相在哪里，怎么找出缺的

**账本是真相。** 账本里每个请求只有一行，存着该请求的最新完整记录；存档里每次状态变化一行，也是完整记录。

判断一条动作“没归档”，用**比较**，不加游标，也不加标记列：

- 取账本里该请求的记录，和存档里同一动作（`request_id` 和 `created_at` 都相同）的最后一行（`seq` 最大）比较。
- 两边都解析成 `ActionRecord` 再比，不比文本，否则旧版本写的行会因为缺新字段而被误判。
- 相同：已归档。存档里没有，或不同：缺，补写账本**现在**的记录。
- 例外：存档里的状态比账本走得更远（顺序为 `pending`、`maybe_sent`、`unknown`、`unknown` 且有 `settled_at`、结局已知的终态即 `confirmed`、`failed`、`void`），就不补。这会在从备份恢复出较旧的账本时发生；没有恢复过时只有一种情况：了结之后才到、仍是 `unknown` 的回执（见下）。
- 恢复之后，启动（`startup`）和新的恢复编号（`bump_recovery`）会把账本里没走完的动作记为 `void` 或 `unknown`。存档已有终态时，这种记录不写进去，否则 `confirmed` 会被盖成“没发送”。按错误代码（`void_restart`、`lost_receipt`、`void_recovery_changed`）识别，所以进程重启后也成立。
- 这样记为 `unknown` 的动作，之后会由人（`onsite_check`）、联锁的关泵（`pump_off`）或回读（`reconcile_unsettled`）了结：状态仍是 `unknown`，只多了 `settled_at`（回读还会改错误代码和说明）。它说的是事后看到的设备，不是当时发生了什么，所以**从不盖住存档里已知的结局**，否则一次真的浇过的水会变成结果未知，`ran_seconds` 也丢了。存档里是还没了结的 `unknown`、`maybe_sent` 或 `pending` 时照常写入。
- 反过来，已知的结局总是写在 `unknown` 后面，不管后者有没有 `settled_at`：同一进程里再次启动后，在途写入的回执可能晚到。

- 存档里已经是了结的 `unknown` 时，另一次了结也不写进去：离事发最近的那次了结算数，之后设备可能早已改过。
- 存档里已有 `maybe_sent` 或更靠后的状态时，`void` 从不写进去：命令可能已经发出，不能说成“没发送”。存档停在 `maybe_sent`。
- 恢复之后，请求编号可能被再用一次，那是另一个动作。`created_at` 从不随状态改变，所以它不同就是另一个动作：上面的顺序不适用，照常写入，前一个动作的行留在存档里。
- 同一进程里，动作了结之后才到的回执如果仍是 `unknown`，而且它的抄写要等，就按同一顺序算作已被存档里的了结盖过：不写，也不再列为缺。这个动作之后再次了结，也不写。

### 全部次序

账本记录（行）遇到存档里该动作的最后一行（列）时写不写。“写”是写在它后面，“—”是不写，存档保持原样。同一动作，补写或下一个进程核对时：

| 账本记录 | 没有 | `pending` | `maybe_sent` | `unknown` | 了结的 `unknown` | `confirmed` | `failed` | `void` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `pending` | 写 | — | — | — | — | — | — | — |
| `maybe_sent` | 写 | 写 | — | — | — | — | — | — |
| `void`（启动、新的恢复编号或其他原因） | 写 | 写 | — | — | — | — | — | — |
| `unknown`，由启动关闭 | 写 | 写 | 写 | — | — | — | — | — |
| `unknown`，设备回执 | 写 | 写 | 写 | 写 | — | — | — | — |
| 了结的 `unknown` | 写 | 写 | 写 | 写 | — | — | — | — |
| `confirmed` | 写 | 写 | 写 | 写 | 写 | — | 写 | 写 |
| `failed` | 写 | 写 | 写 | 写 | 写 | 写 | — | 写 |

- 与存档完全相同的记录从不再写。`confirmed` 与 `failed` 互相跟随、或跟在 `void` 后面，正常运行中不会出现；出现时以账本为准。
- **直接抄写**（`publish`，没有积压）时，由启动或新的恢复编号关闭的记录和了结的记录先读存档，结果同上表。其余记录不读存档，一律写入，因为下一步可能就是设备命令。它们在同一进程里按先后产生，所以只有一种会让知道得少的跟在知道得多的后面：了结之后才到、仍是 `unknown` 的回执。此时存档与账本一致，动作重新算未了结，之后的了结照常写入。
- **另一个动作**（`created_at` 不同）：它的行不参与比较。存档里只有另一个动作的行时，等于表里的“没有”，任何途径都写。
- 账本先后恢复两次，第二次的备份里又是前一个动作时，它只与自己的最后一行比较，不受后一个动作的行影响：启动把它关成的 `void` 或 `unknown` 不会跟在后一个动作后面再写一次。时间先后不作依据，因为时钟可能往回拨。

`tests/control/test_control_action_archive_restore.py` 里有一个测试走完这张表的每一格、三种途径和另一个动作。

由此得到：

- **顺序。** 补写的永远是当前记录，不是当初失败的那一条，所以旧状态不会落在新状态后面。
- **不重复。** 每次写之前在同一段没有 `await` 的代码里先比较，已经一致就不写。
- **数值原样。** 补写整条照抄账本，包括实测的 `ran_seconds`。
- **中间状态不补造。** 如果丢的是 `pending`，而 `confirmed` 已写入，就视为已归档。每条记录都带着此前的时间和错误，不缺信息；账本里也没有旧状态可抄。

### 读者怎么受影响

| 读者 | 现在怎么取 | 补写之后 |
| --- | --- | --- |
| 训练数据集、结果导出 | 每个动作（`request_id` 加 `created_at`）取存档里的最后一条 | 正确 |
| 历史摘要、每日报告 | 按 `created_at` 选时间段 | 正确，补写不改 `created_at` |
| 快照的 `actions.jsonl` | 按写入存档的顺序列出每一行 | 同一请求内顺序正确；**不同请求之间**，补写的行可能排在更晚的动作后面。文档写明跨请求要按时间字段排序 |

恢复后请求编号可能再用一次，所以读者要用 `request_id` 和 `created_at` 一起认动作。`actions.csv` 两个动作各有一行；`supersedes` 只存了请求编号，所以另有一列 `supersedes_created_at`，只在本数据集里恰好一个动作用过这个编号、且创建不晚于本动作时才填；时间窗之外或存档里缺失的同编号动作看不到，所以恢复之后它可能指错。清单里的 `actions_not_archived` 仍只写请求编号，新的 `actions_not_archived_keys` 写明每个动作的 `created_at`。每日报告的保护动作一节也按两个字段认动作，两次写入都列出。

## 新模块 `control/action_archive.py`

`ActionArchive(ledger, sink, clock, timer)`（`timer` 默认是单调时钟，测试里注入），由 `ControlService` 持有（`self.action_archive`）。内存里记三样：待补的请求（`waiting`）、被拒收的请求（`refused`，带错误）、启动核对走到的 `rowid`。

**`publish(records)`** 代替 `_publish` 里的循环，从不抛出异常：

- `waiting` 为空时照旧立刻写存档；失败就把请求记进 `waiting`。
- `waiting` 不为空时不再尝试，直接记进 `waiting`。存档已知有问题时，设备写入前不再碰它。
- 写成功的请求从 `refused` 里去掉。
- 只有启动和新的恢复编号关闭的记录，以及有 `settled_at` 的记录，写之前先读存档比较。后者都在关泵已写入设备之后、回读之后或现场检查时才产生；一次写入在发送前抄写的记录从不属于这两类，所以发送前不读存档。

**`step()`** 由 tick 调用，同步，中间没有 `await`：

1. 逐个处理 `waiting`：重读账本、比较、需要时写入。每条是一个独立的小事务。
2. `waiting` 空了，或者本次写不进去，就继续启动核对（核对只读，写锁挡不住它，所以缺的名单总能列全；存档读不了才停）：按 `rowid` 每次读 1,000 行账本并比较，缺的放进 `waiting`，走到末尾就结束。每个进程只核对一遍。
3. 用时超过 0.1 秒就停，下个 tick 继续，但每次至少处理一条。

失败分两类：

| 类别 | 判断 | 处理 |
| --- | --- | --- |
| 存档暂时写不了（锁住、磁盘满、读写错误） | `OSError`；`sqlite3.Error`，但 `IntegrityError`、`DataError` 除外 | 本次不再写，全部留在 `waiting`，下个 tick 再试；没做完的核对照常继续。失败很快返回，所以不需要退避 |
| 这条记录不被接受 | 其他异常，包括账本里的行无法解析 | 移到 `refused`，继续处理后面的。该请求有新状态或下次启动时再试 |

日志只在第一次失败、转入 `refused` 和补齐时各记一次，不每秒刷屏。补写成功的请求编号写进控制事件 `actions_archived_late`，这样能查出哪些存档行是后来补的。

**不等锁。** `Archive.append_action` 改用 PR #180 已有的 `Database.transaction(wait=False)`：别的连接占着写锁时立刻报错。实测此时锁冲突在 0.01 毫秒内返回。进程内的 `Database.lock` 仍要等，最多等 #166 的一小批样本编号（那份设计里测得中位数 3 毫秒）。

**存档侧。** `Archive.last_action(request_id, created_at)` 返回该动作的最后一行，无法解析时当作没有；它经下面的索引查找，只读这个编号的几行。`actions` 表加索引 `(request_id, seq)`，作为 `STEPS` 的新一步追加。`RecordSink` 协议加上 `last_action`。

**规模。** 笔记本实测：6 万行建索引 13 毫秒，比较 200 条约 1.5 毫秒，写一条约 0.06 毫秒。服务器没有测，所以用 0.1 秒上限兜底，而不是只限条数。

## tick、停机、重启

- `Runtime.tick` 加一步 `actions`，排在 `compute` 之后、`report` 之前。保护规则和水泵联锁先跑，当天的报告能看到补好的记录。它在循环上运行，因为每次很短，而且“比较后写入”中间不能让出。
- 停机时不做最后一次尝试，也不延长停机时间。没补完的由下次启动的核对找到。
- 崩溃同理，`waiting` 不需要落盘。

## 告警

新种类 `action_archive`，级别 `warning`（设备不受影响；存档超过 10 分钟写不进时，已有的 `run_health` 会报严重告警）。逻辑放在 `runtime_mirror.py` 的 `ActionCopies.step(runtime)`，由 tick 调用。

| key 和 code | 何时出现 | 中文 | 英文 |
| --- | --- | --- | --- |
| `waiting` / `action_archive_waiting`，参数 `count`、`error` | 有新的抄写失败，即使同一步就补好了；或补写后仍有剩余 | 有 {count} 条设备动作记录没能及时写进存档。设备控制不受影响，系统会自动补写。 | {count} device action records could not be written to the archive in time. Device control is not affected; the system writes them again by itself. |
| 处理办法 | | 补齐后告警自动关闭。如果一直不关，请检查服务器的磁盘空间，并通知管理员。 | The alert closes once they are written. If it stays open, check the server's disk space and tell an administrator. |
| `refused` / `action_archive_refused`，参数 `count`、`request_ids`（最多 20 个）、`error` | `refused` 不为空 | 存档拒收了 {count} 条设备动作记录。设备控制不受影响，但研究数据里缺这几条。 | The archive refused {count} device action records. Device control is not affected, but the research data lacks them. |
| 处理办法 | | 请把技术详情发给管理员。修好并重启服务后会自动补写。 | Send the technical details to an administrator. They are written again after a fix and a restart. |

- `waiting` 在待补清空**且**启动核对完成后关闭；`refused` 在清单为空**且**核对完成后关闭。所以重启不会提前关掉上次留下的告警。
- 只在条数或错误变化时再次调用告警。告警没存成（返回 `False`）就下个 tick 再试；关闭没存成也一样。
- 启动核对找到旧缺口并当场补好时不告警，只留日志和控制事件；补不上才告警。

告警种类写在 `Troubleshooting-Runbook.md`，不在 `Denial-Codes-and-Events.md`，所以不碰 PR #167 占用的页面。两边都改 `message-codes.json`，但段落不同；后合并的一方重新运行导出脚本。

## 冻结快照时还有记录没归档

先补，补不上就注明，不拒绝。因为一条永远被拒收的记录不应让整轮研究停住；而存档整个写不了时，快照本身也登记不了。

1. `freeze_dataset` 通过原有检查后，先 `await deps.control.catch_up_archive()`：反复执行 `step()`，每次之间让出事件循环，直到核对完成且待补清空，或某一步因存档写不了而停下。然后把 `_may_freeze` 再查一遍，再取时间窗和参数。
2. 准备开始前、线程的读事务打开之后和登记时，各取一次本实验没归档的请求（`waiting` 加 `refused`），用三次的**并集**。只取最后一次会漏掉“准备读完之后才补上”的记录；中间那次补上“第一次询问之后才缺、登记之前又补上”的记录。三次都在事件循环上问。
3. 并集不为空时，`manifest.json` 多一个字段 `actions_not_archived`（排好序的请求编号），工具结果多一个同名的条数。为空时都不出现，所以平常的快照与现在逐字节相同。`freeze_in_thread` 用一个可选的回调取这份名单；同步的 `freeze` 不变。
4. 研究报告读清单里的这个字段，非空时由服务器加一条局限 `actions_not_archived`：“第 {round} 轮：冻结数据时有 {count} 条设备动作记录还没存档，动作记录不完整”。英文为 “Round {round}: {count} device action records were not in the archive when the data was frozen, so the action record is incomplete”。它不改变结论等级，因为处理是否执行是按样本核对的，不按动作记录。
5. 存档读不了，核对做不完时，名单可能不全。`actions_compared()` 在其中第一个和最后一个时刻各问一次，任何一次为否，清单就多一个字段 `actions_not_fully_compared: true`，工具结果有同名字段，报告加一条同名的局限。核对做完时都不出现。

`ControlPort` 加 `catch_up_archive()` 和 `unarchived_actions(experiment_id)`，`FakeControl` 给出空实现。已经冻结的快照不改，也不标为失效。

## 服务器上的旧缺口

部署后第一次启动就会核对**整个账本**，不设起始日期，已结束的实验也包括在内。账本从不删除动作，所以每个请求的最终状态都能补回；丢掉的中间状态补不回。之前冻结的快照保持原样，需要补全的数据时重新冻结一版。

## 要改的文件（开发的认领）

- `src/growbridge/control/action_archive.py`（新）
- `src/growbridge/control/service.py`：`_publish` 改为转交，加两个端口方法的转交，行数应基本不变，仍低于 800
- `src/growbridge/control/ledger.py`：按 `rowid` 分批读动作
- `src/growbridge/archive/store.py`、`src/growbridge/archive/snapshot.py`
- `src/growbridge/ports.py`、`src/growbridge/sim/control.py`
- `src/growbridge/runtime.py`：只加一个导入和一个步骤，现有 795 行
- `src/growbridge/runtime_mirror.py`、`src/growbridge/codes.py`
- `src/growbridge/agents/handlers_researcher.py`、`src/growbridge/agents/handlers_report.py`、`src/growbridge/research/notes.py`
- `src/growbridge/web/workbench/i18n/` 下的 `codes.en.js`、`codes.zh.js`（告警种类、`tickStep.actions`）、`messages.en.js`、`messages.zh.js`
- `docs/wiki/en/` 和 `docs/wiki/zh-CN/` 下的 `Data-Archive-and-Traceability.md`、`Troubleshooting-Runbook.md`、`Architecture.md`（tick 步骤、`RecordSink`）、`Code-Structure-and-Extension-Points.md`（`runtime_mirror.py` 一行）
- `changelog.d/fix-action-archive-retry.md`（新）
- 测试：
  - `tests/control/test_control_action_archive.py`（新）
  - `tests/control/conftest.py`（`ListSink` 加 `last_action`）
  - `tests/control/test_fake_control_port.py`
  - `tests/archive/test_archive_store.py`
  - `tests/archive/test_archive_snapshot_prepare.py`
  - `tests/e2e/test_e2e_action_archive.py`（新）
  - `tests/agents/test_snapshot_freeze_rechecks.py`
  - `tests/agents/test_report_actions_not_archived.py`（新）
  - `tests/web/fixtures/known-codes.json`、`tests/web/fixtures/message-codes.json`（后者由 `scripts/export_message_codes.py` 生成）

## 测试

先写测试，都用模拟设备。

`tests/control/test_control_action_archive.py`：

1. 存档每次都报错时，`submit`、`irrigate`、`pump_off` 的结果和发给设备的命令与正常时相同。
2. `confirmed` 抄写失败：`step()` 后存档最后一行等于账本记录，再跑几次也不多一行。
3. `pending` 失败而后续状态已写入：不补，不重复。
4. `maybe_sent` 失败后动作走到 `confirmed`：只补 `confirmed`，之后没有更旧的状态。
5. `waiting` 不为空时，新动作在发送前不调用存档。
6. 存档写不了：一次 `step()` 只试一条就停；恢复后全部补齐。
7. 一条被拒收：后面的照常补上，它留在 `refused`；该请求有新状态并写成功后移出。
8. 新的服务实例（重启）：账本有而存档没有、或状态较旧的都补上；旧版本写的、缺新字段的行不算缺；存档走得更远的不动；无法解析的账本行不挡住其余的。
9. 超过时间上限就停，下次从原处继续。时间源由测试注入，不用真实等待。
10. 补写的灌溉记录保留账本里实测的 `ran_seconds`。

`tests/archive/`：

11. 另一个连接握着写锁：`append_action` 立刻报错，放开后能写（等待时间的恢复和嵌套深度由 PR #180 的测试覆盖）；此时保护写入和操作员的关泵不等待就到达设备，记录之后补写一次。磁盘满（用 `max_page_count` 模拟）后，同一连接仍能继续写。
12. `last_action` 取 `seq` 最大的一行；已有数据的库升级后有新索引。

`tests/e2e/test_e2e_action_archive.py`（真实运行时）：

13. 抄写失败一次：下个 tick 有告警记录，记录补上，告警关闭。持续失败：告警保持打开，执行步骤照常，恢复后关闭。
14. 被拒收的记录：告警保持打开，重启后仍在；修好并重启后关闭。
15. 核对没完成时，上个进程留下的告警不关闭。告警库写失败时，下个 tick 再报。
16. 有未补完的记录时停机：正常停下，下次启动补上。

冻结和报告：

17. 有可补的记录时冻结：先补上，快照里有它，清单没有新字段，字节与从未失败时相同。
18. 有被拒收的记录：冻结成功，清单和工具结果写明；别的实验的缺失不写进来；准备期间才补上的仍写明。
19. 等待补写期间轮次变了：用现有拒绝码拒绝，不登记快照。
20. 报告有这条局限，两种语言都有，结论等级不变；没有该字段的旧快照照常出报告。

本设计不依赖 `asyncio` 的超时或取消：`step()` 是同步的，`catch_up_archive()` 只用 `asyncio.sleep(0)` 让出。取消只能落在让出处，那时没有打开的事务。第 13、16 到 19 项合并前在本地 Python 3.11 环境再跑一遍。

## 不做

- 干预记录的重试。它的失败仍只告警，应另立任务。
- 样本归档。它有自己的游标，失败后下个 tick 自动重来；PR #180 之后它遇到锁也不再等。
- 不给存档行加“补写”标记，也不改快照里 `actions.jsonl` 的排序。
- 不提供手动补写的按钮或命令。

## 决定

1. 控制账本是动作状态的真相；存档缺不缺，由两边最新记录比较得出，不另存游标或标记。
2. 补写的永远是账本当前的记录；丢失的中间状态不补造。
3. 存档的状态比账本更靠后时不动存档；启动或新的恢复编号随后关闭的记录也不盖住存档里的终态。之后才了结、状态仍是 `unknown` 的记录，不盖住存档里已知的结局（终态且不是 `unknown`），也不盖住更早的了结，但照常写在还没了结的 `unknown`、`maybe_sent` 或 `pending` 之后。`void` 从不写在 `maybe_sent` 或更靠后的状态之后。`created_at` 不同的是另一个动作，总是写入。
4. 抄写动作记录不等数据库锁；已知有积压时，发送设备命令前不再尝试写存档。
5. 补写在 tick 的 `actions` 步骤里，在循环上同步执行，每次约 0.1 秒以内。
6. 存档写不了就全部等下个 tick；单条被拒收不挡住后面的，并一直可见。
7. 每次启动核对整个账本，旧缺口一并补上，不设期限。
8. 新告警 `action_archive`，分 `waiting` 和 `refused`，级别为警告；补齐且核对完成才关闭。
9. 冻结前先补；补不上就在清单、工具结果和报告局限里写明，不拒绝冻结。
10. 跨请求的先后以时间字段为准，不以存档行的顺序为准。
