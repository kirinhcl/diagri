# 收到读数时就记下它属于哪台设备、哪个阶段（设计）

**日期：** 2026-12-23 · **状态：** 团队设计（T-0268） · **分支：** `feat/received-row-owner`（从 `origin/main` 77dfcfb7 开）

## 1. 为什么

读数先写进采集库 `growbridge.sqlite3` 的 `samples` 表，再由 tick 的归档步骤抄进研究存档。采集表只有收到时间和内容，不知道读数来自哪台设备、当时是哪个阶段。所以归档晚了（存档被锁、服务重启）就只能推断：

- `main` 用**归档那一刻**的当前阶段。阶段已换时，晚到的行不归任何实验；时钟回拨后，还可能归给新阶段。
- PR #180 的 `Owners` 用时钟和行的先后倒推，仍有几种次序会归错。
- 游标按设备分。设备从 A 换成 B，B 从第 1 行重读，A 的行被存成 B 的；再换回 A，B 的行被存成 A 的。

存档只增不改，归错了不能更正。收到读数的那一刻，两件事都是已知的，应当那时就记下。

## 2. 用户和设备看到什么

- 平时没有变化：样本照样约一秒内归档。发给设备的命令不变，页面和接口不变。
- 归档晚了多久都不影响归属：读数属于收到它时的阶段，即使阶段已经结束、时钟被调过或服务重启过。
- 换设备后，每条读数仍记在收到它的设备名下，换回来也一样。
- 升级时尚未归档的旧行存成“设备未知、不属于任何实验”，数据不丢。

## 3. 收到时记什么

`Bridge.packet` 收到 `getDevSta` 时，先把应答交给等它的命令，随后在同一次调用里、没有 `await`，问一次归属，放进不可变的 `Reading.owner`，和读数一起排队。`Store` 把两者放在**同一个事务**里写入；晚写时也不再问。

- **设备**：`bridge.settings.device`，即这条连接所用的设备号。
- **阶段**：新属性 `Bridge.stage_now`，一个返回 `(experiment_id, stage_id)` 的函数，默认 `None`。`build_runtime` 建好工作流后接上，方式与 `may_open` 相同；连接在这之后才打开。
- 函数放在 `runtime_ingest.py`：读 `workflow.store.active()`，即现在归档用的同一个“当前阶段”。没有阶段，或该阶段的 `device_id` 不是本设备，返回 `(None, None)`。所以阶段正常结束后、轮次交付前的读数仍归该阶段，与现在相同。

工作流的状态变化在一个没有 `await` 的事务里提交，读数也在同一个事件循环上处理。因此一条读数要么在变化之前，要么在之后，两条读数之间换阶段不会归错。**不再比较** `received_at` 和 `started_at`，时钟回拨与归属无关。

一处细小差别：开始时间在交接写入权之前取，阶段在交接之后才生效。这中间收到的读数，现在归新阶段，以后归收到时仍有效的阶段（通常是没有）。

**读不到阶段时**（函数抛错，或没有接上函数，如只开桥接模式）：读数和设备照写，阶段记为“未知”，不沿用上一次的值，也不在归档时补猜。异常不得传出 `packet`，否则经 SSH 的会话会结束。连续读不到只在开始和恢复时各写一行日志。不加新告警：执行器同一秒也读这个阶段，读不到时已有 `tick_step` 告警。

## 4. 采集库的表

不给 `samples` 加列，新建一张表：

```sql
CREATE TABLE IF NOT EXISTS sample_owners(
    sample INTEGER PRIMARY KEY,    -- samples 的 rowid
    at REAL NOT NULL,              -- 与 samples.at 相同
    device_id TEXT NOT NULL,
    stage_known INTEGER NOT NULL,  -- 0：当时读不到阶段；1：读到了，空表示没有阶段
    experiment_id TEXT,
    stage_id TEXT);
```

**为什么不加列。** 现在的程序用 `INSERT INTO samples VALUES(?,?)` 写入。已验证：表多出一列，这句就报错。部署手册允许只换回旧代码、不动数据库；那时每条读数都会写失败，等待应答的命令（包括关泵确认）也收不到结果。单独一张表，旧程序看不见，也不受影响。

- **迁移**：打开时 `CREATE TABLE IF NOT EXISTS`，不改旧行，不扫描，瞬间完成。
- **旧行**：没有对应的归属行，设备和阶段都是未知。换回旧程序期间写的行也一样。
- **读取**：`LEFT JOIN`，要求行号**和** `at` 都相同。行号万一被重用，对不上的归属作废，算未知。
- **写入**：`Store.sample(data, at, owner=None)`。读数先排队，`save_waiting` 在一个 `_transaction`（`BEGIN IMMEDIATE`）里写一批：插入读数，用得到的行号插入归属。任何一句失败就一起回滚，读数继续等，下一次两者一起写入。`owner=None` 时不写归属。
- **归属不会卡住队列**：归属用 `INSERT OR REPLACE`，盖掉行号相同的残留，所以没有主键冲突；`RowOwner` 在建立时就检查类型和文字编码，数据库会拒绝的归属根本建不出来，也就进不了队列。
- **清理**：`prune` 删完样本后，在同一个事务里删掉行号小于最小样本行号的归属行；`samples` 为空时全删。查询走主键，不扫全表。

**谁读写这个文件。** 只有运行服务的那台机器（服务器）上的 DiAGRI 进程：`Store`、归档步骤和 `/history` 接口。复制数据目录的工具会复制它，但不解释内容。树莓派上的 `remote_ble.py` 不打开它，也不导入 `Store`。所以**只需部署服务器，不动树莓派**。

## 5. 归档怎么用

- `RawSample` 加三个字段：`device_id`（默认常量 `UNKNOWN_DEVICE = "unknown"`）、`experiment_id`、`stage_id`（默认空）。`LegacySampleSource.read_after` 填好它们；`stage_known = 0` 时后两个为空。
- `Archive.ingest(source, device_id, limit)` 去掉 `context` 参数。每条 `SampleRecord` 用自己行里的设备和阶段，编号是 `<该行的设备>:<rowid>`。归档步骤不再读工作流。
- 设备未知的行存成 `unknown:<rowid>`，不归实验。不把当前设备当成它的设备。
- `SampleRecord` 不加字段。“没有阶段”和“当时读不到阶段”在存档里都是空；区别只留在采集表和日志里。

**进度改为全表一个。** 所有设备的行按行号一起归档，不跳过也不留下别的设备的行。

- 起点 `Archive.cursor()`（去掉参数）是 `ingest_cursor` 里**各设备游标的最大值**。每个设备都是从头连续归档的，所以最大值以下的行至少已经归档过一次。
- 每批在同一个事务里，把新进度写给当前设备和这一批里出现的每个设备（`ingest` 的 `device_id` 只作此用）。存档的表不改。这样换回旧程序时，旧程序从已有进度继续，不会用不同的内容重写同一个编号而卡住。
- `protect_history` 用同一个 `cursor()`，所以没归档的行不论属于哪台设备都不会被清理。

| 情况 | 结果 |
| --- | --- |
| 顺序、不丢、不重 | 按行号；样本和进度在同一个事务里；编号含行号 |
| 每步上限 | 不变：每批 500 行，每个 tick 最多 10 批 |
| 存档锁几小时 | 行和归属都在磁盘上，内存不排队；放锁后每个 tick 补 5,000 行，归属已定 |
| 中途重启、时钟回拨 | 从进度继续；归属随行保存，不受影响 |
| 设备 A→B→A | A 的行归 A，B 的行归 B，各存一次 |
| 归档时轮次已中止或交付 | 仍归收到时的阶段 |

## 6. PR #180 留下什么，合并次序

**先合并缩小后的 #180，再合并本设计。** #180 解决的是锁住存档会拖住保护规则和关泵，更急，而且已经写好。

**#180 留下：**

- `archive/db.py`、`archive/store.py`、`archive/backup.py` 的全部改动。
- `runtime_ingest.py` 的 `SampleIngest`（`step`、`_store`、`_written`、`_locked`）、`ReadBatch`、批量上限和告警常量；`runtime.py` 的接线；告警 `samples_waiting` 的代码、文字和生成的夹具。
- 归属用 `main` 现在的规则：每步在读写存档之前取一次 `workflow.active_stage()`，收到时间不早于它的 `started_at` 就归它，否则不归。

**#180 去掉：**

- `runtime_ingest.py`：`Owners`、`_received`、`_watch_clock`、`clock_seen`、`went_back_from`、`CLOCK_DRIFT_SECONDS`、`Owner`、`NOBODY`，以及只为它们服务的导入。
- `workflow/store.py` 的 `last_started_before`，连同 `tests/workflow/test_workflow_active_stage.py` 里的测试。这两个文件回到与 `main` 相同。
- `tests/test_runtime_sample_lock.py`：从 `test_waiting_samples_go_to_the_stage_they_were_received_in` 到 `test_another_device_in_the_same_folder_adds_nothing_to_the_experiment` 的全部测试、夹具 `ended`，以及不再使用的辅助函数。`test_a_long_backlog_is_archived_over_several_ticks_in_order` 留下。
- `test_a_lock_elsewhere_is_not_taken_for_the_archives` 留下；`stages` 一例改为让 `active_stage` 报锁，并直接调用归档步骤。
- 它的设计第 4.4 节、决定 6 和测试 5、14、15、16 改为指向本设计。文档页里关于归属和时钟回拨的改写去掉；`samples_waiting` 处理办法里的“归到收到它们时的阶段”，以及更新记录的第三条，也去掉。

**每一步单独都不比 `main` 差：**

- **只合并 #180**：归属规则与 `main` 相同，已知的错误（第 1 节）照旧，没有新的归错方式。一个差别：锁不到 5 秒时，`main` 会停住循环等到写成；以后这几秒的行留到下个 tick，若阶段恰好在这时结束，它们不归任何实验。锁更久时 `main` 也是这样。
- **再合并本设计**：晚归档的行归属正确，换设备的问题消失。

若本设计先合并也成立，但两边都改 `runtime.py` 的归档步骤，冲突更多，不建议。

## 7. 对“采集库被锁会丢读数”（T-0255）的影响

T-0255 已先合并（PR #193）：写不进的读数在内存里按次序等。归属随读数一起等，补写时用收到时的归属，不重新问。所以等待期间换阶段、时钟回拨或停机后换设备，都不影响归属。以后把等待的读数落盘时，备用文件也要带上归属。

## 8. 要改的文件（开发的认领）

源码：

- `src/growbridge/reading_queue.py`（`RowOwner`、`Reading.owner`）
- `src/growbridge/store.py`（新表、`sample`、写一批的事务、`prune`）
- `src/growbridge/service.py`（`Bridge.stage_now` 和 `packet`）
- `src/growbridge/ports.py`（`RawSample`）
- `src/growbridge/archive/source.py`
- `src/growbridge/archive/store.py`（`cursor`、`ingest`）
- `src/growbridge/runtime_ingest.py`（由 #180 建立）
- `src/growbridge/runtime.py`（**热点文件**；只改接线和 `protect_history` 一行，不得超过 800 行）

测试：

- `tests/test_sample_owner.py`（新：`Store` 和 `Bridge`）
- `tests/test_runtime_sample_owner.py`（新：真实运行时）
- `tests/test_runtime_sample_lock.py`（`cursor`、积压和 `stages` 一例）
- `tests/archive/archive_helpers.py`、`tests/archive/test_archive_store.py`、`tests/archive/test_archive_source.py`

文档，中英文同一次提交：

- `docs/wiki/{en,zh-CN}/Data-Archive-and-Traceability.md`（归属、游标、`growbridge.sqlite3` 的表、编号 `unknown:<rowid>`）
- `docs/wiki/{en,zh-CN}/Code-Structure-and-Extension-Points.md`（`runtime_ingest.py` 的说明）
- `docs/wiki/{en,zh-CN}/Troubleshooting-Runbook.md`（`samples_waiting`：补齐后归到收到时的阶段）
- `deploy/SPLIT-DEPLOYMENT.zh-CN.md`（回滚一节：旧代码不读 `sample_owners`）
- `changelog.d/feat-received-row-owner.md`（新）

## 9. 先写的测试

全部用模拟设备和假时钟，锁由第二个连接握住。

`tests/test_sample_owner.py`：

1. 打开有旧行的旧库：表建好，旧行和行号不变；再打开一次也不出错。
2. 读数和归属一起写入。任何一句失败时两者都没有，连接不在事务里，读数继续等，下一次两者一起写入。
3. 旧程序的 `INSERT INTO samples VALUES(?,?)` 在新库上仍成功，该行归属未知。
4. `prune` 一起删归属，未归档的行和归属都留下；表清空后重用的行号不会得到旧归属。
5. `stage_now` 抛错或没有接上：读数照存，`stage_known` 为 0，等待这条应答的 `request` 照常得到结果。

`tests/archive/`：

6. `read_after`：有归属、已知没有阶段、阶段未知、旧行、行号相同但 `at` 不同。
7. `ingest`：一批里有 A、B 和未知设备的行，编号和设备各用各的，未知的不归实验；重放不重复；中途失败时样本和进度都不变。
8. `cursor()` 取最大值；旧库里 A、B 两个游标不同时，从大的继续；写完后当前设备和批内各设备的游标都前进。

`tests/test_runtime_sample_owner.py`：

9. 存档锁住期间中止轮次、再开始新阶段：之前的行归旧阶段，中间的不归，之后的归新阶段。
10. 同一情形加时钟回拨，两例都要：回拨后立刻开始新阶段，中间没有 tick；回拨后先走一个 tick 再开始。阶段内的回拨不影响归属。
11. 锁住、停机、重启后放锁：归属不变，不丢不重。
12. 两条读数之间开始和结束阶段，中间没有 tick：各归各的。开始时交接写入权还没完成，此时的读数不归新阶段。
13. 设备 A→B→A，每次换之前都留下未归档的行，工作流里还有 A 的运行中或待审阶段：B 的行从不存成 A 的，A 的实验不变大，每行只存一次。
14. 工作流读取失败期间的读数不归实验；恢复后的归当前阶段。
15. 随机历史（固定种子，几百次；开始、结束、回拨、锁、重启、换设备）：每行存一次、按顺序，归属等于收到时的事实。

不依赖 `asyncio` 的超时或取消，新代码里没有 `await`，本地 3.14 与 CI 的 3.11 行为相同；第 12 项用事件对象控制交接的先后，不用睡眠。

## 10. 安全审查要点

对照[控制与安全模型](../../wiki/zh-CN/Control-and-Safety-Model.md)：不增加写设备的路径，模型没有新权限，tick 的步骤和顺序不变。`packet` 在控制链路上，合并前必须做安全审查，重点看：

- 问阶段时的任何异常都不能挡住读数更新和命令应答，尤其是关泵确认。
- `packet` 里只多一次小查询。工作流库是 WAL，读取不等别的程序的写锁；不得在这里写工作流库，也不得读整张运行单。
- 两次插入只提交一次，不增加落盘次数，失败后不留下打开的事务。
- 只换回旧代码后，读数、归档和关泵确认都正常。

## 11. 不做

- 不改存档里已经归错或没有归属的旧样本。
- 不改等待中的读数在崩溃时会丢这一点（T-0255 的后续）。
- 不改备份范围，`growbridge.sqlite3` 仍不在备份里。因此，用备份恢复了存档、采集表却是空的，会报 `source_rewound`，新行要等行号超过进度才归档。同一设备现在就是这样；改动后，同时换了设备也会这样。

## 12. 决定

1. 设备和阶段在收到读数时取，与读数同一个事务写入；归档只照抄，不推断。
2. 当时读不到阶段就记“未知”，读数照存，归档时不归实验。
3. 归属放在新表 `sample_owners`，不给 `samples` 加列，保证只换回旧代码仍能运行。
4. 旧行的设备和阶段都是未知，存成 `unknown:<rowid>`，不归实验。
5. 每行按自己的设备归档；进度是全表一个，取各设备游标的最大值。
6. 归属按事件先后，不按时钟。阶段从状态提交时起算，到轮次交付或中止为止。
7. 先合并只含锁部分的 PR #180，再合并本设计。
8. 只部署服务器，不动树莓派。
