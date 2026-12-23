# 存档库被锁时样本归档不挡住控制循环（设计）

**日期：** 2026-12-23 · **状态：** 团队设计（T-0245） · **分支：** `fix/sample-archive-lock`（从 `origin/main` 2de8379b 开）

## 1. 为什么

每秒一次的 tick（保护规则、水泵联锁、看门狗）和水泵的关泵计时共用一个事件循环，样本归档也在上面。研究存档 `archive.sqlite3` 被别的连接锁住时，SQLite 默认等约 5 秒才报错，这段时间整个循环停住：保护规则不评估，正在浇水的泵也关不掉。

## 2. 实测

草稿脚本，真实运行时加模拟设备，Python 3.14，Apple M4。服务器没有测。另一个连接执行 `BEGIN IMMEDIATE` 后不放手。

| 情况 | 结果 |
| --- | --- |
| 没有锁，一个 tick | 0.003 秒 |
| 存档被锁，没配置备份 | 每个 tick 5.4 秒，都在 `archive` 步骤 |
| 存档被锁，配置了备份 | **每个 tick 16 秒**：`archive`、`backup`、`health` 各约 5.4 秒 |
| 六个库中任何一个被锁，配置了备份 | `backup` 和 `health` 合计至少 10.7 秒 |
| 控制服务的开泵计时设为 2 秒，中途存档被锁，tick 照常 | 没有备份时 7.0 秒才到时，有备份时 **17.8 秒** |
| 本进程的线程在等这把锁，循环只是读存档 | 也停 5.3 秒 |

后四行说明，只改样本归档不够：

- **备份检查每个 tick 都要写锁。** `last_backup()` 每次先调用 `migrate()`，后者无条件开写事务。`backup` 和 `health` 各查一次六个库。
- **线程等锁时握着 `Database.lock`。** 备份记完成时间、冻结快照登记样本编号都在线程里用主连接写。它们等 SQLite 锁时，循环连读都要排队。

### 改后重测

同一台电脑，Python 3.14，锁住期间改后跑 30 个 tick，改前跑 3 个：

| 情况 | 改前 | 改后 |
| --- | --- | --- |
| 最慢的 tick，没配置备份 | 5.5 秒 | 0.003 秒 |
| 最慢的 tick，配置了备份 | 16.2 秒 | 0.003 秒 |
| 2 秒的开泵计时，没有备份 / 有备份 | 7.0 / 17.6 秒 | 2.0 / 2.0 秒 |
| 本进程的线程在等锁，循环读存档 | 5.3 秒 | 不到 1 毫秒 |

### 谁会占着写锁

合成存档，10 万条样本，284 MB：

| 谁 | 占多久 |
| --- | --- |
| 备份、复制数据目录 | 不占。两者都用只读连接；备份整个文件期间，写锁探测一次也没有失败 |
| 冻结快照 | 读样本用只读连接，不占。登记样本编号每批 2,000 条，最长测到约 55 毫秒（可能是连着的几批） |
| 数据集导出打开存档 | 只在 `migrate()` 时占一瞬间，没有测到 |
| 其他命令 | 添加操作员写的是 `workflow` 库；恢复编号加一要求服务已停止 |
| 人用外部工具执行 `VACUUM` | 约 0.4 秒，随文件变大 |
| 人用外部工具打开存档、改了没提交 | **没有上限** |

所以平时的冲突只有几毫秒到几十毫秒，不应惊动任何人；几十秒以上的锁几乎只会来自外部工具或卡死的进程。

## 3. 选哪种做法

| 做法 | 评价 |
| --- | --- |
| **不等锁，下个 tick 再试** | 选它。样本早已落盘在采集表 `growbridge.sqlite3` 里，样本和游标又在同一个事务里存进存档，所以顺序、不丢、不重、停机和崩溃都已有保证，内存里不需要队列 |
| 把等待时间改短，如 0.1 秒 | 每个 tick 仍白等，而且 tick 里有好几处。没有好处 |
| 专门的写线程 | 要自己的队列、内存上限、停机收尾和第二个连接；与主连接互相锁。它解决的“数据只在内存里”的问题这里不存在 |

用补丁试过选定的做法（样本归档不等锁，`migrate()` 先读）：存档一直被锁，30 个 tick 里最慢的 0.003 秒；放锁后一个 tick 补齐，编号按顺序、没有重复。

## 4. 改什么

### 4.1 `archive/db.py`：唯一的一套“不等锁”

- `transaction(wait=True)` 加参数。`wait=False` 时，最外层的 `BEGIN IMMEDIATE` 期间把 `busy_timeout` 设为 0，之后无论成败都恢复；锁着就立刻抛出原来的 `sqlite3.OperationalError`。嵌套时参数不起作用。
- `is_busy(error)`：错误码低 8 位是 `SQLITE_BUSY` 才算。磁盘满、读写错误都不算。
- `transaction_in_thread()`：给线程用。反复以 `wait=False` 尝试，两次之间**放开 `Database.lock`** 再睡 0.05 秒，最多约 5 秒，仍锁着就抛出同样的错误。不得在事件循环上调用。
- `migrate()` 先读 `schema_steps`，没有要做的步骤就直接返回，不开写事务。有要做的步骤时，在事务里重新读一遍再做，与现在相同。

常数 `BUSY_SECONDS = 5.0` 同时用作连接的等待时间。其他写入照旧等待，行为不变。

### 4.2 使用它的地方

- `Archive.ingest` 用 `wait=False`。先读采集表、后开事务的顺序不变，所以锁着的时候时钟是否同步仍然每个 tick 观察一次。
- `Archive.add_snapshot_samples` 和 `backup()` 记完成时间改用 `transaction_in_thread()`。

### 4.3 新文件 `runtime_ingest.py`

`Runtime._ingest` 移过来，成为 `SampleIngest.step(runtime)`，`runtime.py` 因此变短。步骤仍在 tick 的第一位、同步执行，每个 tick 最多 10 批，每批 500 条。

- **锁着（`is_busy`）：** 本 tick 不再试，步骤正常结束，记下从什么时候开始等。只在开始等和恢复时各写一行日志。
- **其他错误：** 照旧抛出，由 tick 发 `tick_step` 告警。
- **写成功或没有新样本：** 清除等待状态，关闭告警。

### 4.4 样本归给谁

现在一条样本归给**写入时**的当前阶段。锁跨过阶段结束时这是错的：实测轮次在锁期间被中止，66 条样本里有 61 条存成了“不属于任何实验”。存档只增不改，以后没法更正，等于从实验里丢了。

改为按**收到的时间**归属：

1. 收到时间不早于当前阶段的开始：归当前阶段，与现在相同。
2. 否则取该时间之前最后开始的阶段。它已结束，且收到时间不晚于它的结束时间（`state_at`）：归它。
3. 都不符合：不归任何实验，与现在相同。

第 2 条用 `WorkflowStore` 的一个新的只读方法 `last_started_before(at)`，不改表。平时样本一秒内就写入，结果不变；服务重启后补写积压时也按这条规则。

一处差别：阶段结束后、轮次交付前收到的样本，平时归该阶段；若因锁延迟到交付之后才写，则不归任何实验。它们在阶段的时间窗之外。

## 5. 用户和设备看到什么

- 存档被锁时，保护规则、看门狗和正在浇水的泵的关泵计时不再因样本归档或备份检查而停顿。发给设备的命令不变。
- 短于 60 秒的锁没有任何提示。现在一次 5 秒的锁就会发严重告警。
- 超过 60 秒（按单调时钟）出现新告警 `samples_waiting`，键 `archive`，级别警告，没有参数：

| | 中文 | 英文 |
| --- | --- | --- |
| 内容 | 存档数据库被别的程序占用，新的采样数据已超过 1 分钟没能写进存档。数据没有丢，恢复后会自动补上。 | Another program is holding the archive database, and new readings have not reached the archive for over a minute. No reading is lost; they are added once it is free. |
| 处理办法 | 如果有人在用其他软件打开服务器上的存档文件，请先关掉。补齐后告警自动关闭；一直不关就通知管理员。 | If someone has the archive file open in another program on the server, close it. The alert closes once the readings are added; if it stays open, tell an administrator. |

- 超过 600 秒，已有的 `run_health`（`archive_write`）照旧发严重告警，外部心跳也会报失败。两条可以同时打开。
- 告警没存成就下个 tick 再试；关闭没存成也一样。进程启动后第一次写成功时也关闭一次，清掉上个进程留下的告警。
- 锁着的时候页面和检查仍能读存档，只是看不到最新的样本。

## 6. 锁很久、停机、崩溃

| 情况 | 结果 |
| --- | --- |
| 锁很久 | 内存里最多一批 500 条，用完即弃。样本留在磁盘上的采集表里；清理旧数据时只删已归档的行，所以不会删掉等着的 |
| 放锁 | 每个 tick 补 5,000 条，实测 0.2 到 0.3 秒。每 6 秒一条时，积压一天是 14,400 条，三个 tick 补完 |
| 停机 | 不做最后尝试，不占停机时间。下次启动从游标继续 |
| 写入时崩溃 | 样本和游标要么都在，要么都不在，重启后接着写 |
| 重启后 | 编号是设备加采集表行号，重复写入也不会多一条 |

原始数据不改，不加表，也不加列。

## 7. 循环上其余的写入

本设计覆盖：样本归档、备份检查、线程等锁。其余的写入仍可能让循环等约 5 秒：

| 写入 | 何时 | 归谁 |
| --- | --- | --- |
| 动作状态抄进存档 | 每次发送设备命令前后 | T-0139 的设计 |
| 自动浇水和边缘关泵的任务记录 | tick 的 `auto` 步骤。自动浇水的记录写不进时，按代码会**每个 tick 再试**，锁着时每次都停约 5 秒 | 新任务 A，优先 |
| 干预记录的抄写 | tick 和操作员动作。失败后不重试，所以不能只改成不等锁 | 新任务 A |
| 读数不变的开始和结束 | 每 5 分钟检查一次，有变化才写 | 新任务 A |
| 操作员录入、模型工具写证据和产物、登记快照 | 有人或模型操作时 | 新任务 B：改为等待时让出循环 |
| 采集表 `growbridge.sqlite3` 被锁 | 每次收到状态。实测停 5.4 秒，而且**这条读数丢失** | 新任务 C |
| `observer`、`workflow`、`control` 等库被锁 | tick 的多个步骤。没有备份检查时，实测每个 tick `observer` 16 秒，`workflow` 5.4 秒 | 新任务 D |

`control` 账本必须先于设备命令写好，不能简单改成不等，所以 D 要单独设计。

## 8. 与另外两份设计的关系

开发顺序：

1. **T-0238**（最近 7 天样本移出循环，`perf/recent-samples-off-loop`）已合并。它从 `runtime.py` 移走了报告的代码。与本设计只在 `runtime.py` 和几页文档上相邻，没有共用机制。
2. **本设计。**
3. **T-0139**（动作记录补写，`fix/action-archive-retry`）。它原本也要给 `transaction` 加 `wait=False`，语义相同：由本设计先做，它直接使用，不再认领 `archive/db.py` 和 `tests/archive/test_archive_db_wait.py`。

两种补写不合并。样本有游标和只增的采集表，继续往后读即可；动作要与控制账本比较。两边共用的是不等锁的写法和“下个 tick 再试”。两条告警也分开，因为缺的东西不同。

## 9. 安全

对照[控制与安全模型](../../wiki/zh-CN/Control-and-Safety-Model.md)：不增加写设备的路径，不给模型任何新权限，tick 的步骤和顺序不变，没有设备步骤移到后台。因为改了 tick，合并前要做安全审查。

## 10. 要改的文件（开发的认领）

源码：

- `src/growbridge/archive/db.py`
- `src/growbridge/archive/store.py`（只改两处事务，现有 757 行）
- `src/growbridge/archive/backup.py`
- `src/growbridge/workflow/store.py`（`last_started_before`，现有 765 行）
- `src/growbridge/runtime_ingest.py`（新）
- `src/growbridge/runtime.py`
- `src/growbridge/codes.py`
- `src/growbridge/web/workbench/i18n/` 下的 `codes.en.js`、`codes.zh.js`、`messages.en.js`、`messages.zh.js`

测试：

- `tests/archive/test_archive_db_wait.py`（新）
- `tests/archive/test_archive_store.py`
- `tests/archive/test_archive_storage_backup.py`
- `tests/workflow/test_workflow_active_stage.py`
- `tests/test_runtime_sample_lock.py`（新）
- `tests/web/fixtures/known-codes.json`
- `tests/web/fixtures/message-codes.json`（由 `scripts/export_message_codes.py` 生成）
- `tests/workbench/test_message_codes.py`（登记的告警代码总数，43 改为 44）

文档，中英文同一次提交：

- `docs/wiki/{en,zh-CN}/Data-Archive-and-Traceability.md`（被锁时怎样、样本归给谁）
- `docs/wiki/{en,zh-CN}/Troubleshooting-Runbook.md`（新告警）
- `docs/wiki/{en,zh-CN}/Code-Structure-and-Extension-Points.md`（新文件）
- `docs/wiki/{en,zh-CN}/Status-and-Known-Limitations.md`（第 7 节剩下的）
- `changelog.d/fix-sample-archive-lock.md`（新）

## 11. 测试

先写测试，全部用模拟设备。锁由测试里的第二个连接用 `BEGIN IMMEDIATE` 握住，由测试放开。“没有等锁”的判断是用时少于 2 秒：现在是 5 秒以上，改后是几毫秒，余量足够。

`tests/test_runtime_sample_lock.py`（真实运行时）：

1. 存档被锁，配置了备份：三个 tick 各少于 2 秒，每个 tick 执行器都运行，没有 `tick_step`、`backup` 和 `run_health` 告警。放锁后样本全部在，编号按顺序、无重复。
2. 开泵期间存档被锁、tick 照常：模拟设备在计划时长后 1 秒内收到关泵。
3. 保护规则在锁期间被触发：命令发给了设备。T-0139 合并前，抄写动作记录仍会等锁，所以这里只看命令已发出，不看用时。
4. 锁着时停机，重启后补齐，不丢不重；停机没有因此变慢。
5. 锁期间轮次中止、新阶段开始：放锁后，中止前的样本归旧阶段，两阶段之间的不归任何实验，之后的归新阶段。
6. 积压超过 5,000 条：分几个 tick 补完，顺序不变。
7. 锁 59 秒没有告警；到 60 秒一条警告；继续锁不重复通知；放锁后关闭。上个进程留下的告警在第一次写成功后关闭。告警库写失败时下个 tick 再报。时间用假时钟。
8. 磁盘满（用 `max_page_count` 模拟）：不算锁，照旧发 `tick_step`。

`tests/archive/`：

9. `wait=False`：锁着立刻报错，`is_busy` 为真；之后等待时间已恢复，嵌套深度归零，同一连接能继续写。嵌套使用时不改等待时间。
10. `transaction_in_thread`：等锁期间另一个线程能立刻读同一个 `Database`；放锁后写入成功；一直锁着则到时报错（等待时间由测试改短）。
11. `migrate` 没有新步骤时，锁着也立刻返回；有新步骤时照常执行，两个连接同时做也只做一次。
12. `last_backup` 在锁着时立刻返回。备份线程等锁记完成时间时，循环读存档不等待。
13. `ingest` 遇到锁：游标和样本都不变，再次调用后全部写入。插入中途失败：两者都回滚。

`tests/workflow/test_workflow_active_stage.py`：

14. `last_started_before`：没有阶段、恰在开始时刻、两个阶段之间、被中止的阶段。

不依赖 `asyncio` 的超时或取消，新代码里也没有 `await`。第 1 到 7 项合并前仍在本地 Python 3.11 环境（按 `ci.yml` 安装）跑一遍，并把第 2 节的测量重做一次写进 PR。

## 12. 不做

- 第 7 节里 A 到 D 的写入。
- 锁着时生成的每日报告会缺当时没归档的样本，之后不重做。放锁后一两个 tick 内冻结的快照可能缺末尾的样本；缺口够长时清单会列出，重新冻结即可。
- 不去查是哪个程序占着锁，也不强行解锁。
- 已经存成“不属于任何实验”的旧样本不改。

## 13. 决定

1. 存档被锁时样本归档不等，下个 tick 再试；不用写线程，也不在内存里排队。
2. 采集表是等待归档的样本的唯一存放处，存档里的游标是唯一的进度。
3. “不等锁”只有一套：`Database.transaction(wait=False)` 和 `is_busy`。T-0139 使用它。
4. 线程用主连接写时，等 SQLite 锁期间不得握着 `Database.lock`。
5. 没有新步骤的 `migrate()` 不开写事务；tick 里的检查只读。
6. 样本按收到的时间归给当时的阶段，不按写入时的当前阶段。
7. 锁不到 60 秒不提示；满 60 秒发警告 `samples_waiting`；600 秒的严重告警不变。锁不再算作步骤失败。
8. 停机时不为样本做最后一次尝试。
9. 顺序：T-0238，本设计，T-0139。
