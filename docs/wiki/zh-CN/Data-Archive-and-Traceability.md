# 数据、档案与可追溯性

[English](../en/Data-Archive-and-Traceability.md)

这一页写给需要信任、核对或备份数据的人。它说明 DiAGRI 记录了什么、每类记录放在哪里、原始记录为什么从不修改，以及报告里的一个数字怎样一步步追回到设备读数。

以下内容只在模拟的 AC5 上跑过，还没有用这套代码归档过真实实验，见[状态与已知限制](Status-and-Known-Limitations.md)。设计背景在[架构设计文档](../../diagri-agent-architecture.zh-CN.md)的 11.1 到 11.5 节。本页讲的是代码现在的实际行为，两者不一致的地方列在最后一节。

## 记录了什么，由谁记录

记录类型都是不可变的模型，定义在 [`archive/models.py`](../../../src/growbridge/archive/models.py)。保存它们的是项目档案，也就是 [`archive/store.py`](../../../src/growbridge/archive/store.py) 里的 `Archive` 类。

| 记录 | 模型 | 由谁写入 | 标识 |
| --- | --- | --- | --- |
| 样本 | `SampleRecord` | 运行时的归档步骤 `SampleIngest.step`（[`runtime_ingest.py`](../../../src/growbridge/runtime_ingest.py)），每个 tick（每秒一次）执行一次 | `<device_id>:<rowid>` |
| 动作 | `ActionRecord` | 控制服务，经 `RecordSink.append_action` 写入。状态每变一次就多一行 | `request_id` 和 `created_at` |
| 人工测量 | `ManualMeasurement` | 操作员，通过 [`workbench/api.py`](../../../src/growbridge/workbench/api.py) 的 `POST /wb/measurements` | `id` |
| 干预 | 表里的一行，没有模型 | 工作流服务。`InterventionMirror` 把每条干预向档案复制一次 | `intv_...` |
| 数据快照 | `Snapshot` | 研究 Agent 的 `freeze_dataset` 工具 | `snap_...`，每个实验另有版本号 |
| 产物 | `Artifact` | [`research/report.py`](../../../src/growbridge/research/report.py) 的 `publish_research_report` | `artifact_...` |
| 证据卡 | `EvidenceCard` | `POST /wb/evidence`（操作员）、`POST /wb/rounds/{round_id}/evidence`（操作员，来自已交付轮次的报告）或文献 Agent 的 `propose_evidence_card` 工具，都经 `Archive.add_evidence` | `evidence_...` |
| 证据来源 | `EvidenceEntry` | 同一次调用，写入表 `evidence_sources` | 卡编号 |
| 证据核实 | `EvidenceVerification` | `POST /wb/evidence/{card_id}/verify`，或操作员自己录入时，经 `Archive.verify_evidence` 写入表 `evidence_verifications` | 卡编号 |

有三点容易忽略：

- **样本属于收到它时正在进行的阶段。** 收到每条读数的那一刻，就把设备和阶段一起存下，归档时照抄。归档晚了多久、时钟回拨过、重启过或换过设备，都不影响归属。阶段从它的启动存好时算起。结束以后，样本仍归它，直到所在轮次交付或中止、温室被释放，或另一个阶段启动。以最后启动的阶段为准，按启动的先后，不按时钟；绝不退回更早的阶段，即使更早的轮次还没结束。这段时间以外收到的样本照样保存，但不挂在任何实验下；收到时读不出阶段的样本也一样。
- **动作账本有两份。** 控制服务在自己的数据库里保留工作副本。每个状态都会向档案追加一份，所以一次写入从 `pending` 到 `maybe_sent` 再到 `confirmed` 的经过，事后都查得到。
- **证据卡记着是谁加的，核实是一条独立的记录。** 来源是 `operator:<姓名>`，或 `model:literature` 加提议它的任务 ID（`model:planner` 只出现在计划 Agent 失去这个工具之前的旧记录里）。卡片原文永不改动。核实（谁、什么时候、备注，以及操作员对“数值已用本地测量校准”的证明）追加在自己的表里，每张卡一条，第一条保留；对已核实的卡再加证明不会改变任何东西。`Archive.evidence()` 只在这条记录存在时才把卡报告为已核实，卡里存了什么都不算，所以模型永远产生不了已核实的卡：文献 Agent 的工具把每个提议都存成未核实，并且只接受 `paper` 和 `handbook` 类别，从不接受 `local`，因为只有操作员才能把本地测量记成证据。运行单的审阅对任何类别的未核实卡，包括 `local`，都给出 `unverified_source` 提示。`calibrated` 用同样的办法得出：模型提议的卡，只有操作员的核实记录证明了才为真，所以模型不能声称已校准（提议工具没有这个字段，档案也把这样的卡存成未校准）；操作员录入的卡，则是操作员录入的值。操作员录入的卡，由这位操作员当场核实。图像记录在代码里完全没有。
- **卡与卡之间的关系是独立的记录，卡的状态在读取时才算出来。** 关系表示一张卡取代、反驳或撤回另一张卡。它追加在表 `evidence_relations` 里（命名空间 `evidence_ledger`，在 `archive.sqlite3` 中）；审核、撤销和轮次卡的来源（轮次、报告、快照、标签）各有一张只追加的表（`evidence_relation_reviews`、`evidence_relation_withdrawals`、`evidence_origins`）。什么都不改：一条关系的第一次审核和第一次撤销为准，后来的会被拒绝。操作员记下的关系当场确认。模型的关系（计划 Agent 的 `propose_evidence_relation`）保持待定，直到操作员确认，在那之前不改变任何卡；模型不能审核或撤销任何东西。卡的状态——`active`、`superseded`、`retracted` 或 `dependency_invalid`——从不存储。每次读取时，按某个时刻 `as_of` 推算：关系从确认时起算（恰好在 `as_of` 确认也算），到撤销时结束（恰好在 `as_of` 撤销，就已经结束），所以同样的记录永远得出同样的状态。`retracted` 高于 `dependency_invalid`，`dependency_invalid` 高于 `superseded`。轮次卡是操作员从已交付轮次的报告生成的、已核实的 `local` 卡；报告或它依据的某个快照一旦因更正而失效，它就变成 `dependency_invalid`，而且不会再恢复有效：需要新开一轮。一张卡只能在同一范围内取代另一张卡，轮次卡只在它自己的项目里可见、可建立关系。模型写的理由留在它提出的那个项目里。
- **一次引导设置是一份独立的、只追加的记录。** [引导](Guided-Setup.md)把它放在 `workflow.sqlite3` 的命名空间 `guide` 里：`guide_sessions` 里一行会话（项目、操作员、开始时间、语言、种子），`guide_events` 里是它按序号编号的事件，每条带步骤、谁、何时。事件有 `offered`（展示的选项）、`chosen`（回答、来源 `system`、`own` 或 `carried`、选项 ID，沿用的回答还带 `carried_from`：它来自哪个协议 ID 和版本）、`reopened`，以及 `saved`（会话最后保存成的协议 ID、版本和摘要，还有 `edited`：保存的版本与选择组成的结果不同的字段；选择已组不成协议时为 null）。什么都不更新、不删除，草稿在读取时由 `chosen` 事件推算。协议本身只由 `POST /wb/protocols` 保存，所以它的摘要与引导无关。
- **帐篷标定只引用原始样本，从不改动它们。** `workflow.sqlite3` 的命名空间 `calibration` 存运行、步骤、水泵毫升数、结果和标记。只增加行，只有运行的结束会补填。每一步记下取样窗口和所用样本的摘要，任何人都能从 `archive.sqlite3` 重算。更正毫升数是新的一行，新结果是新版本，是否过期在读取时才推算。打开这个存储时才建表，目前还没有代码打开它。
- **正在执行的命令留下的记录是工作状态，不是档案。** `workflow.sqlite3` 的命名空间 `stage_orders` 只有一张表 `so_orders`：阶段、命令（`pause`、`stop`、`takeover`、`abort`）、操作员和时间。命令被拒绝，或阶段重新运行时，行会被删除。留下来的在阶段历史里：命令做完了，就是命令本身那一行；进程先结束了，就是 `recovery_exit` 那一行里的 `unfinished_order`。

## 数据放在哪里

所有数据都在 `data_dir` 下。每个 SQLite 文件只有一个所有者，其他服务只能通过所有者提供的方法读写。文件名来自 [`runtime.py`](../../../src/growbridge/runtime.py) 里的 `DATABASES`。为什么这样拆分，见[设计决策记录](Design-Decisions.md)第 7 条。

| 文件或目录 | 所有者 | 内容 |
| --- | --- | --- |
| `growbridge.sqlite3` | 基础守护进程，[`store.py`](../../../src/growbridge/store.py) 的 `Store` | 旧的 `samples` 表（接收时间和读数）和 `operations` 表；`sample_owners` 表（每条样本的设备和阶段） |
| `control.sqlite3` | 控制服务 | 写入主机、写入权、动作账本、安全配置、控制事件 |
| `workflow.sqlite3` | 工作流服务、`TaskBoard`、`Operators` | 项目、研究协议、轮次、运行单、阶段、审批、研究任务、操作员账号和会话 |
| `archive.sqlite3` | 项目档案 | 样本、动作、测量、证据、产物、干预、读数冻结时段、快照索引和失效标记 |
| `observer.sqlite3` | 观察与通知 Agent | 告警、通知发件箱、日报 |
| `compute.sqlite3` | 计算服务 | 作业尝试、预算和额度 |
| `agents.sqlite3` | 模型角色的支撑数据 | 调用预算、派发登记、冻结的分析脚本和确认性运行、留出数据登记 |
| `archive/snapshots/<snapshot_id>/` | 项目档案 | 一份数据快照的文件 |
| `analysis/` | `ConfirmatoryRunner` | 每次确认性运行一个目录 |
| `agent_work/` | 模型角色的工具 | `local/` 下是探索性运行，`reports/` 下是报告文件 |

## 原始记录为什么只追加

一个结果要让人信得过，前提是用同样的输入能重算出来。原始行如果可以改，旧报告就会悄悄对不上数据，而且没人察觉。所以原始记录只增不改，由它派生的东西（快照、日报指标、报告）随时可以重建。

[`archive/store.py`](../../../src/growbridge/archive/store.py) 这样落实这条规则：

- **没有修改，也没有删除。** `Archive` 没有任何修改或删除记录的方法。`_insert_once` 遇到内容完全相同的重复写入就当作没有新内容；同一个 ID 带着不同内容再来，就报错。
- **动作状态变化是新的一行。** 一次写入的每个状态都追加保存，不覆盖前一个。
- **更正是一条新记录。** 更正人工测量时，新写一条 `ManualMeasurement`，用 `corrects` 字段指向原记录。`measurements()` 默认返回当前有效的值，加上 `include_corrected=True` 返回全部。
- **更正会标记依赖旧值的结果。** `mark_dependents_invalid` 为包含被更正记录的每份快照、以及基于这些快照的每个产物，在 `invalidations` 表里各写一行。`publish_research_report` 拒绝使用已失效的快照。

举例：操作员给植株 `p3` 录入冠层面积 12.5，后来发现应该是 15.2。他再提交一条测量，`corrects` 填第一条的 ID。两条记录都留在档案里。更正之前冻结的快照被标记为失效，不能再用它发布报告，研究 Agent 需要重新冻结一个新版本。

有一个限制：这条规则靠 `Archive` 类来保证。数据库里没有触发器，所以拦不住绕过它直接打开文件的程序。

## 样本怎样进入档案

基础守护进程仍然把每条读数写进自己的表，和 DiAGRI 其余部分出现之前一样。档案再从那里复制。这样 BLE 链路不用改，复制过程也可以随时中断、随时续上。代码在 [`archive/source.py`](../../../src/growbridge/archive/source.py) 和 `Archive.ingest`。

- **游标。** `LegacySampleSource.read_after` 返回 `rowid` 大于档案游标的行。`ingest` 把一批数据（每批 500 行，每个 tick 最多 10 批）和新游标放在同一个事务里保存，崩溃之后要么两者都在，要么都不在。重放不会写入重复数据，因为记录 ID 就是 `<device_id>:<rowid>`。整张表只有一个游标：所有设备的行按同一个次序归档，各自记在自己的设备名下。它存在 `ingest_cursor` 表的 `(whole file)` 一行；旁边每台设备各有一行，供上一版程序读取。
- **游标属于哪个文件。** `growbridge.sqlite3` 不在备份里，丢失之后可能是一个从第 1 行重新开始的新文件，也可能是放回的旧副本。上一版程序在这样的文件里也从设备的游标往下接，把前面的行漏掉。所以档案只用 `(whole file)` 一行，它只由本程序写；并且要有两行都已在档案里、接收时间也相同，它才算数：它所在的那一行（后来被删除的也算），以及文件里剩下的第一行。不算数时，从剩下的第一行接着归档，补上漏掉的行，跳过已有的行。新文件的行若会用到丢失文件的行已占用的 ID，就在后面加上接收时间：`<device_id>:<rowid>@<received_at>`。
- **升级后过一遍。** 上一版程序不写 `(whole file)` 一行，所以这一版第一次启动后，档案会把表里现有的行从头过一遍。这一行不算数时也一样，例如换过文件之后。跳过 500 条已归档的行约需 4 到 7 毫秒，每个 tick 过 10 批：几十万行要一两分钟（在空闲的机器上测得，忙的时候更久）。新读数排在这一遍之后，所以比平时晚一些进档案；它们在表里等，不会丢。过完以后从这一行接着归档，不再重读旧的行。
- **游标分辨不出的情况。** 放回旧副本、时钟又被回拨之后，新行若与某个已归档的行行号和接收时间都相同，会被当成那一行。
- **每行的归属。** 读数到达时，`Bridge.packet` 先把设备的应答交出去，再询问正在进行的阶段（`Bridge.stage_now`）。`Store` 在同一个事务里把读数写进 `samples`，把归属写进 `sample_owners`，两者行号相同。读不出阶段时，归属里会注明（`stage_known = 0`），以后也不补猜；归档后的样本不属于任何实验。没有归属的行（例如这张表出现之前的行）归档为 `unknown:<rowid>`，不属于任何实验。旧的行和以前已归档的样本都不改动。
- **接收表写不进时。** 设备的应答先交给等它的命令，再存读数。`growbridge.sqlite3` 写不进时（别的程序占着写锁、磁盘已满或文件损坏），读数带着收到的时间和归属在内存里等。每来一条新读数、设备连着时每秒一次、每次尝试重连前后，都会再试。等待的读数按收到的次序存入，每个事务最多 500 条，一提交就从内存移除，所以不会重复。最多等 50,000 条，再来的不收，日志写明条数和起止时间。停机时用最多 1 秒把等着的存进去；那时仍存不进的，以及崩溃时还在等的，会丢失。
- **档案被锁时。** 别的程序占着档案的写锁时，归档不等它，因为保护规则和水泵的关泵计时与归档共用一个事件循环。样本留在旧表里，下个 tick 再试；归档步骤不在内存里排队，所以这期间停机或崩溃都不会丢数据。满 60 秒发出警告 `samples_waiting`，第一次写成功后关闭。往档案里写的线程（备份、快照）等锁时，事件循环仍能使用这个连接。
- **时间。** 旧表只有接收时间，所以 `captured_at` 为空，档案按 `received_at` 排序。旧表也没有质量标记，不区分计划采样和主动状态查询，因此归档进来的样本全部是 `ok` 和 `planned`。
- **时钟未同步期间的样本。** 数据源会记下第一次发现时钟未同步的时刻，以及之后第一次发现恢复同步的时刻。这段时间里收到的行标为 `clock_synced = false`。这些行照常归档，但不算可信数据（见下一节）。如果一段未同步期整个发生在进程停机期间，或者落在两次观察之间，就观察不到。
- **保护尚未归档的历史。** 运行时启动之后，`Store.prune` 只删除同时满足两个条件的旧行：早于 `retention_days`，并且已经归档，不论来自哪台设备。这里不凭游标判断：每小时删除之前，从剩下的第一行起到档案里逐行核对，最多 5,000 行（空闲的机器上约 40 毫秒），从第一条缺少的行起一律不删。如果最前面的 5,000 行或更多是在时钟偏快时收到的，要等它们也早于 `retention_days` 才会继续删除；这不会丢数据。所以，排在已归档的行后面、游标发现不了的漏行会留下；前面的行删掉后，它们成为剩下的第一行，档案就会补上。行的归属随行一起删除。时钟未同步时什么都不删，最新的一行永远不删。
- **采集库从头开始时。** 旧表没有使用 `AUTOINCREMENT`。新文件和被清空的表会从 1 重新发放行号，放回的旧副本则从较小的行号接着发。档案按行号加接收时间分辨新行和已归档的行，所以无论文件多短，新读数都在下一个 tick 归档，也不会重复。不需要人做任何事。日志会写一次：采集库与档案的进度对不上。从没有 `(whole file)` 一行的版本升级后第一次启动时不写，因为还没有可比的进度。以后找到原文件再放回时，已归档的行跳过，没归档的行补上。以前的版本遇到这种情况会停下并发出告警 `source_rewound`，直到文件比丢失的那个更长。这一版不再发出它；还开着的旧告警，在没有读数等待时自动关闭。
- **样本 ID 只在一份档案之内唯一。** 档案本身从备份恢复之后，那次备份以后的记录不再占用它们的 ID，新读数可能得到同一个 ID。与恢复之前导出的快照比较时，要把 ID 和接收时间合起来看。

## 动作记录如何进入档案

控制服务有自己的账本（`control.sqlite3`），每个请求一行，存着它现在的记录。每次状态变化都先写账本，再作为新的一行抄进档案，然后才向设备发命令。账本是真相；抄写由 [`control/action_archive.py`](../../../src/growbridge/control/action_archive.py) 完成。

- **抄写从不拖住命令。** 档案被锁时它不等；无论什么原因抄写失败，都只是把这个请求记进待补清单。清单不空时，新记录直接进清单，不再尝试档案，所以保护写入和关泵到达设备的速度与平时一样。
- **由 tick 补齐。** `actions` 步骤把清单里每个请求在账本里的记录，与档案里同一个动作（`request_id` 和 `created_at` 都相同）的最后一行比较，不同就写入账本现在的记录。同一条记录不会写两次，旧状态也不会落在新状态后面。还没抄就被后续状态取代的中间状态，事后不补造。补写过的请求记在控制事件 `actions_archived_late` 里。
- **每次启动核对整个账本**，在后台进行，每个 tick 约 0.1 秒，把崩溃或旧版本漏掉的补上。此前冻结的快照保持原样；需要完整的动作记录时，重新冻结一版。核对只读不写，所以档案写不进时也会继续。档案里的状态比账本更靠后时（从较旧的备份恢复之后），不动档案。随后的启动或新的恢复编号把恢复出来的账本里的动作记为作废或结果未知时也一样：档案保留它已记下的结局。结果未知的动作之后由人、由一次已确认的关泵或通过回读设备了结时，仍然说不出当时发生了什么。这种记录只加在档案里结果未知且还没了结、或还没走完的记录后面，从不加在结局已知（已确认、失败或作废）或已经了结的记录后面。恢复出来的账本可能再次用到档案里已有的请求 ID；这时 `created_at` 不同，算作另一个动作，它的记录照常加入。每个动作只与自己的行比较，第二次恢复又带回前一个动作时也一样。
- **被档案拒收的记录**不挡住其他记录。这个动作有新状态时，以及重启之后，会再试。
- **告警。** 抄写失败时发出 `action_archive`，键为 `waiting`；有记录被拒收时，键为 `refused`。两者都会自动关闭。见[故障处理手册](Troubleshooting-Runbook.md)。

补写的行会排在更晚的动作后面。比较不同请求的先后，要看时间字段（`created_at`、`sent_at`、`confirmed_at`），不要看行的顺序。同一个动作内，行的顺序是对的。`request_id` 相同而 `created_at` 不同的行，属于另一个动作。

## 读数冻结时段

传感器的读数不再变化时，档案把它记在 `frozen_marks` 表里。一个时段是两行只增不改的记录：`opened` 行（传感器、读数值、第一条该读数样本的时间），时段结束时再加一条 `closed` 行（最后一条冻结样本的时间，外加一个 `reason`：传感器的读数又变了是 `value_changed`，安全配置里删掉了它的阈值是 `no_longer_listed`，安全配置里一个传感器都没列是 `nothing_checked`）。只有第一种原因表示探头恢复了；因后两种原因关闭的时段，传感器可能仍然卡着，之后的数据不能当作可信。`frozen_periods()` 把原因作为 `close_reason` 返回（时段还开着时为空，在这一列出现之前写入的行也为空）。这两行都不会被修改，同一个时段重复关闭也不会多出一行。原始样本不受影响。`open_frozen_periods()` 返回还没关闭的时段，`frozen_periods(start, end)` 返回与某个时间窗重叠的时段；还开着的时段与所有结束时间不早于它第一条样本的时间窗都重叠。`sensor_points(since)` 返回某个时间以来所有样本的传感器读数（不分实验），供查找冻结读数的检查使用；`samples` 表上加了时间索引，让这个查询保持够快。

## 数据快照怎样冻结和校验

分析必须跑在不会再变的数据上。[`archive/snapshot.py`](../../../src/growbridge/archive/snapshot.py) 的 `freeze()` 把一次分析的输入写进一个目录，并记下每个文件的指纹。

1. **时钟不可信就拒绝。** 时钟未同步时，`freeze()` 抛出 `Denied("clock_unsynced")`。
2. **时间窗取自阶段。** 研究 Agent 调用 `freeze_dataset` 时，时间窗从阶段启动时刻算起，到阶段实际结束或被停止的时刻为止（执行器在计划结束后的下一个周期才结束阶段）；阶段仍在运行时，到启动时刻加 `duration_seconds`。人工测量在这个结束时刻之后再宽限两小时（清单里的 `measurement_grace_seconds`），所以阶段结束时测的值（例如收获时的鲜重）会被保留；`inspect_stage_data` 会列出落在时间窗外的测量。采样间隔和允许的最大缺口也取自运行单。模型不能自己指定这些值（[`agents/handlers_researcher.py`](../../../src/growbridge/agents/handlers_researcher.py)）。
3. **样本分成两份。** 同时满足 `clock_synced`、质量为 `ok`、来源为 `planned` 的样本是可信样本，写入 `samples.jsonl`。其余样本写入 `samples_untrusted.jsonl`：留着备查，不参与任何计算。
4. **写入其他文件。** `actions.jsonl`、`measurements.jsonl` 和 `interventions.jsonl` 保存时间窗内的相应记录。`frozen_periods.jsonl` 列出与时间窗有重叠的、传感器读数一直不变的时段（还没关闭的时段，`last_at`、`closed_at` 和 `close_reason` 为空）。研究 Agent 用 `freeze_dataset` 冻结时，还会写入 `manual_tasks.jsonl`（运行单在时间窗内计划的人工任务）和 `task_records.jsonl`（操作员对这些任务的记录：已完成或已跳过，只追加，以最新的为准）。每行是一个键已排序的 JSON 对象。
5. **覆盖率按时长算，不按条数算。** 相邻两条可信样本的间隔不超过允许的缺口时，中间这段时间算作已覆盖。间隔更长时，前一条样本只记一个采样间隔，其余部分列为缺口。覆盖率不低于 0.9（`DEFAULT_MIN_COVERAGE`）的快照才标为 `complete`。
6. **写清单。** `manifest.json` 包含 ID、实验、版本、时间窗、`measurement_grace_seconds`、覆盖率、`complete`、缺口、`min_coverage`、`measurements_excluded`、`manual_tasks_judged_at`（快照含人工任务时）、`actions_not_archived`（有才出现：冻结数据时，本实验中最新动作记录还没进档案的请求）、`actions_not_archived_keys`（与上一项一起出现：同样这些动作，各写明 `request_id` 和 `created_at`；控制账本里的记录读不出来时后者为 `null`；较早的快照没有这一项）、`actions_not_fully_compared`（只会是 `true`：档案读不出来，缺少的可能比名单上的多），以及 `files`：每个文件由 `file_digest` 算出的 SHA-256。档案里保存一条 `Snapshot` 记录，带同样的文件列表，另有 `manifest_sha256`，也就是清单文件本身的摘要。

写一个长阶段的数据要很多秒，所以 `freeze_dataset` 分三步做，执行循环照常运行：

- **先补齐动作记录。** 档案还缺的动作记录先写进去。写不进去的不阻止冻结：清单和工具的回答会写明，用这份快照的报告也会加一条局限。档案被锁时，这份名单也是完整的。如果档案读不出来，没能核对每条记录，这三处都会写明，不把不完整的名单当成完整的。
- **准备，在线程里。** 所有记录都通过一个单独的只读连接、在同一个读事务里读出，所以各个文件反映的是档案在同一时刻的状态，也不会让别的操作等待。这一步写好除清单外的所有文件，随后把样本的 ID 分成小批记进档案。
- **登记，在事件循环上。** 先重新检查任务、轮次和留出登记，再用一个事务定下版本号、写清单、保存 `Snapshot` 记录。写文件期间如果有测量被更正，快照一登记就标记为失效。

登记之前，快照不存在。被拒绝、出错或被取消的冻结会删掉自己的目录。进程崩溃可能留下一个目录和一些样本 ID，但没有任何地方会列出或使用它们。

重新冻结不会改动已有的快照，而是新建一个目录，版本号加一。

覆盖率的例子（用 `coverage_of` 核对过）：时间窗一小时，每 60 秒一条样本，允许的缺口 120 秒，第 25 分钟到第 35 分钟之间没有样本。这段空白只记 60 秒，缺口是 540 秒，覆盖率是 3060 / 3600 = 0.85，快照标为不完整。

`verify()` 只有在三件事都成立时才返回真：清单文件的摘要和档案里存的一致；清单里的文件列表和档案里存的一致；每个文件的摘要和清单里列的一致。`run_local_analysis`、`publish_research_report` 和 `export-dataset` 都先校验再使用。`ConfirmatoryRunner` 更严格：还要求快照是 `complete`，目录里多一个文件或少一个文件都拒绝。

登记了留出数据之后，留出批次的结局测量不会写进 `measurements.jsonl`，被排除的条数记在清单的 `measurements_excluded` 里。见[科研方法](Research-Methodology.md)。

## 导出格式

| 内容 | 格式 | 由谁生成 |
| --- | --- | --- |
| 数据快照 | 一个目录，内含若干 JSON Lines 文件和 `manifest.json` | `freeze()` |
| 研究报告 | `research_report_<artifact_id>.json` | `publish_research_report` |
| 训练数据集 | CSV 文件和 `croissant.json` | `growbridge export-dataset`（[`dataset/command.py`](../../../src/growbridge/dataset/command.py)） |
| 结果包 | zip：README、报告、方案、分析运行、数据集表格和表格软件副本 | 工作台的导出按钮，`GET /wb/rounds/{round_id}/export` 和 `GET /wb/projects/{project_id}/export`（[`export/`](../../../src/growbridge/export)） |
| 旧表里的读数 | CSV，最多 168 小时 | [`api.py`](../../../src/growbridge/api.py) 的 `GET /history/export.csv` |

`growbridge export-dataset` 把一个冻结的快照导出为模型训练用的数据集：长格式的 CSV 表，加一份描述它们的 `croissant.json`。记录取自快照自己的文件；现行档案只用来统计冻结之后又被更正的测量。它先校验快照：文件和摘要不再一致的快照会被拒绝。输出里没有操作员的名字，只有假名。它按导出时的留出登记重新过滤，所以冻结之后才登记的留出，结局同样不会进入导出。命令除假名密钥外不向数据目录写任何东西；数据目录的结构比已安装的 growbridge 旧时也拒绝导出，而不是替你升级：先用新版本启动一次守护进程，再导出。表和列、假名以及自由文本的提醒见[训练数据集导出](Training-Dataset-Export.md)；选项和拒绝的情形见 [CLI 参考](CLI-Reference.md#export-dataset)；代码在 [`dataset/command.py`](../../../src/growbridge/dataset/command.py)。

结果包是给人看的：每轮或每个项目一个 zip，操作员点导出按钮时由守护进程生成。它先校验这一轮的快照，对这一轮冻结过的每个阶段都放入和 `export-dataset` 相同的数据集表格，并以同样的方式重新套用留出登记；数据里会包含留出结果的轮次拒绝导出。里面有什么、按钮什么时候是灰的，见[运行一轮研究](Run-a-Research-Round.md#导出结果)。

## 追溯一个报告数字

所有指纹都由 [`archive/ids.py`](../../../src/growbridge/archive/ids.py) 里的两个函数计算。`file_digest` 是文件字节的 SHA-256，用来保护快照文件、清单、报告、分析脚本和备份。`content_digest` 是把对象写成键已排序的 JSON 之后算出的 SHA-256，用来标识研究协议或运行单的内容，所以一次审批对应的就是当时审阅的那一版运行单。

```mermaid
flowchart LR
    A["产物记录<br/>报告文件的 sha256"] --> R["报告文件<br/>snapshot_id、估计值、evidence_chain"]
    R --> S["快照目录<br/>manifest.json"]
    S -->|"files：文件名与 SHA-256"| M["measurements.jsonl"]
    S -->|"files：文件名与 SHA-256"| P["samples.jsonl"]
    M --> MM["ManualMeasurement<br/>id、操作员、植株、方法"]
    P --> SR["SampleRecord<br/>id = device_id:rowid"]
    SR --> L["growbridge.sqlite3 里的旧行"]
    L --> D["AC5 读数"]
```

假设报告里写着效应是 0.85，往回追的步骤是：

1. **报告。** `Artifact` 记录里的 `sha256` 是报告文件的 `file_digest`。文件被改过，摘要就对不上。报告文件里有 `snapshot_id`，`evidence_chain` 里还以 `snapshot:<id>` 的形式列出它用到的每一份快照。
2. **快照。** 打开 `archive/snapshots/<id>/manifest.json`，执行 `verify()`。通过就说明这些文件正是计算报告时用的那一份。
3. **测量。** 效应是用这些快照的 `measurements.jsonl` 算出来的，不是用在线数据库（[`agents/handlers_report.py`](../../../src/growbridge/agents/handlers_report.py)）。每行有测量 ID、操作员、植株、位置、方法和时间。
4. **样本。** `samples.jsonl` 的每行有 ID `<device_id>:<rowid>`、接收时间、时钟标记，以及 `data`，即解码后的设备读数。
5. **设备读数。** `rowid` 就是旧 `samples` 表里的行号。旧行被清理之后（`retention_days`，默认 30 天），档案里的副本就是唯一的一份。
6. **动作。** `actions.jsonl` 的每行有 `request_id`、`created_at`、写入权编号、触发依据、操作员、计划值和确认值，可以拿来对照运行单，看帐篷实际被设成了什么。

## 备份

代码是 [`runtime_backup.py`](../../../src/growbridge/runtime_backup.py) 的 `Backups` 和 [`archive/backup.py`](../../../src/growbridge/archive/backup.py) 的 `backup()`。操作步骤见[通知、日报与备份](Notifications-Reports-and-Backup.md)。

- 只有配置了 `backup_dir` 才会备份。没有配置时，运行时在启动时发出警告级告警 `backup_unconfigured`。
- 每隔 `backup_interval_seconds`（默认 6 小时），把 DiAGRI 的六个数据库各复制到 `<backup_dir>/<name>.sqlite3`。复制用的是 SQLite 在线备份，走一条独立的只读连接，所以得到的是同一时刻的一致状态，也不会阻塞写入。
- 副本通过 `PRAGMA integrity_check` 之后，才替换上一份备份。旁边同时写一个清单 `<name>.sqlite3.manifest.json`，内容是 `sha256`、`size` 和 `created_at`。
- 备份失败时，上一份备份保持不动，发出告警 `backup`，300 秒后重试。最早的那次成功备份如果超过两个备份间隔，运行健康探针 `offsite_backup` 判为失败。

备份**不包括**：

- 快照目录、报告文件和确认性运行目录。恢复出来的数据库仍然记得它们的摘要，能判断文件是否完好，但找不回文件本身。
- `sources/`，文献 Agent 读过的网页、PDF 和论文记录的存档（`<data_dir>/sources/<sha256>`）。数据库留着每个文件的 sha256，所以文件损坏能查出来；文件丢了，数据库找不回来。部署脚本只传代码，不碰数据目录。
- 旧的 `growbridge.sqlite3`，以及还在内存里等着存进它的读数。已经归档的样本在 `archive.sqlite3` 里；文件丢了，还没归档的行和还在等的读数就丢了。恢复其他数据库时，这个文件如果完好，就留在原处：备份之后收到的读数在里面，启动后会补进恢复的档案。
- 图像。代码里根本没有保存图像。
- 配置文件和 `host_id`。
- 跨文件的同一时刻。六个数据库是一个接一个复制的。

从备份恢复之后，先停掉守护进程，再执行 `growbridge recovery bump --reason ...`。恢复编号加一，此前的写入权、审批和会话全部失效。见[控制与安全模型](Control-and-Safety-Model.md)。

## 模型轨迹和运行前副本不是证据

`model_trace` 打开后，每次模型角色运行会在 `<data_dir>/model_traces` 下写一个轨迹；开发工作台带 `--trace` 时，还会在轨迹旁边写一份数据目录的运行前副本。两者都只是调试用的辅助。它们不属于档案，不在快照、报告或训练数据集导出里，也不在备份里。重放和运行前副本都不复制 `sources/`：重放只读原数据目录的 `sources/`，所以用搬走或备份出来的副本重放，或者换一台机器重放，要把 `sources/` 一起带上（见下面手册的链接）。报告和结论不得把它们当作来源引用；重放一个轨迹也证明不了实验本身什么，它只说明当前代码的行为和当时是否一样。研究记录是上面各节讲的那些内容。轨迹里是明文的提示词和网页内容，也从不自动删除，见[模型运行出了问题：看它的轨迹](Troubleshooting-Runbook.md#模型运行出了问题看它的轨迹)。

## 代码与架构文档不一致的地方

- 11.4 节要求备份数据库、原始图像和归档清单。代码只备份六个 SQLite 数据库。
- 11.1 节描述了图像记录。代码里没有。
- 6.2 节的证据卡包含作物、生长期、条件和页码等内容。`EvidenceCard` 有来源类别、引用、论断、数值、单位和两个标记，另有可选的目录变量、至多八个适用范围、作物分类单元、品种、生长期和一条关于条件的自由文字说明，没有页码。
- 11.2 节要求为每个传感器记录单位、位置和校准版本，并区分主动状态查询和计划采样。`SampleRecord` 有来源和质量字段，但从旧表归档时填不上。
- 11.1 节说产物要记录代码哈希和运行环境。`publish_research_report` 没有填 `code_sha256` 和 `environment`。

## 另见

- [科研方法](Research-Methodology.md)
- [设计决策记录](Design-Decisions.md)
- [通知、日报与备份](Notifications-Reports-and-Backup.md)
- [配置参考](Configuration-Reference.md)
- [状态与已知限制](Status-and-Known-Limitations.md)
- [术语表](Glossary.md)
