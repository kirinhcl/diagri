# 存档库被锁时，人和模型工具的写入不停住循环（设计）

**日期：** 2026-12-28 · **状态：** 团队设计（T-0254） · **分支：** `fix/archive-lock-operator-writes`（从 `origin/main` 5e46509b 开）

## 1. 为什么

别的程序占着 `archive.sqlite3` 的写锁时，人录入一次测量，或模型工具存一条记录，整个事件循环就停约 5.4 秒。保护规则、关泵和正在浇水的关泵计时都在这个循环上。[样本归档的设计](2026-12-23-sample-archive-lock-design.md)第 7 节把这些写入留了下来；`observer`、`control`、`workflow`、`agents`、`compute` 五个库之后都已改成不等锁，只剩存档库。实测还发现一件更糟的事：人启动的浇水已经浇完，页面却说“没能存下来”，而且这条记录以后也不会补上。

## 2. 实测

草稿脚本，真实运行时加模拟设备，请求走真实的 HTTP 路由，工具走真实的工具集，Python 3.14，开发用的电脑。服务器没有测。另一个连接执行 `BEGIN IMMEDIATE` 后不放手。“停顿”是循环上另一个任务最长没有运行的时间；没有锁时约 0.01 秒。

| 写入 | 停顿 | 调用者现在得到什么 | 存下了吗 |
| --- | --- | --- | --- |
| 录入测量 | 5.4 秒 | 503 `database_locked` | 没有 |
| 录入证据卡、核实证据卡 | 5.4 秒 | 503 | 没有 |
| 记录、审核、撤销证据关系 | 5.4 秒 | 503 | 没有 |
| 把一轮的结论转成证据卡 | 5.4 秒 | 503 | 没有 |
| 把人工任务记为完成或跳过 | 5.4 秒 | 503 | 没有 |
| **启动计划内浇水（2 秒）** | 5.4 秒，在浇完之后 | **503，可是水已经浇了** | **没有，以后也不补** |
| 接管（按代码，接受差异的交回、续批也一样） | 5.4 秒 | 200，阶段照常改变 | **干预记录丢失**，发一条告警 |
| 暂停、停止 | 不停 | 200 | 不写存档 |
| 工具：提议证据关系、提议证据卡、报告没有来源 | 5.4 秒 | `… failed (OperationalError)` | 没有 |
| 工具：搜索论文、抓取网页 | 5.4 秒 | 同上，外部请求白做，抓取次数也用掉了 | 没有 |
| 工具：冻结快照，锁在登记样本编号之前到来 | 不停（在线程里等 5 秒） | 同上，整个冻结作废 | 没有 |
| 工具：冻结快照，锁在最后登记时到来 | 5.4 秒 | 同上，整个冻结作废 | 没有 |

计划开 2 秒的泵，浇到第 1 秒时另一个人录入测量：泵实际开了 **6.4 秒**。

**已经解决的：** 样本归档、动作记录的抄写、备份检查、快照的样本编号（线程）。发布研究报告在读留出集之前先查三个库的锁，锁着就拒绝，没有停顿；这一条按代码和已有测试确认，没有重新量。

**只把存档库改成不等锁是不够的**（也量过）：停顿全部降到 0.02 秒以下，但浇水和干预记录照样丢，冻结照样作废，而且以前能等过去的几秒短锁也会造成丢失。

## 3. 做法

存档库在 `Runtime.start()` 结束时也调用 `never_wait`，这样没有一条写入会被漏掉。每次写入归入下面三类之一。

### 3.1 立刻失败，人再按一次

录入测量、证据卡、核实、证据关系的三种操作、轮次结论转证据卡、人工任务记为完成或跳过。

- 每一项都只有一个存档事务，所以失败就是什么都没存下。路由不用改，已有的外层把锁变成 503 和 `unavailable`/`database_locked`，页面显示已有的文字：“另一个程序占用了记录，这次操作没能存下来。请先看页面现在的状态，稍后再试；一直这样就通知管理员。”**不需要新的拒绝码。**
- 以前 5 秒以内的锁能等过去，现在也会失败。这与工作流库的做法相同。

### 3.2 已经发生的事：留在内存，放锁后存入

水已经浇了，阶段已经被接管了，不能因为记不下就当作没有发生，也不能让人等。

新文件 `archive/late_records.py`，类 `LateRecords`，挂在 `Archive.late` 上：

| 方法 | 作用 |
| --- | --- |
| `store(write, what, record=None) -> bool` | 先存等着的，再在 `transaction(wait=False)` 里执行 `write`。锁着就排队并返回 False；其他错误照抛。排在前面的那条出错只记日志，不影响这一条 |
| `flush()` | 按次序逐条存，各自一个事务。锁着就停下。磁盘满等 `cannot_write` 的错误：留着，继续试后面的，最后抛出第一个错误。程序错误（`cannot_write` 为 None）：写日志说明丢了什么，移出队列，同样抛出 |
| `task_records(experiment_id, start, end)` | 等着的任务记录，时间窗与 `Archive.task_records` 相同 |
| `close()` | 停机时不等锁地最后试一次，丢了什么写进日志；不抛错 |

`what` 只含编号和种类，不含人写的内容。只在事件循环上使用，`write` 必须同步，只写存档库。

两处使用它：

- **干预记录的抄写**（`InterventionMirror`）。锁着时不再发 `intervention_mirror` 告警，因为没有丢。其他错误照旧告警。时间仍是发生的时间；已有的内容摘要保证只存一次。
- **系统或人启动的浇水的任务记录**（`add_record` 加参数 `keep`）。`record_run` 和自动浇水的“没有执行”用 `keep=True`；人把任务记为完成或跳过用 `keep=False`，但先 `flush()`，否则等着的旧记录会排到新记录之后，变成“以最新的为准”的那一条。

读的一侧：阶段页的任务列表、“这次是否已经浇过”的检查，以及 `AutoIrrigation._latest`，都要把 `late.task_records` 接在已存的记录后面。**漏掉自动浇水这一处，它会凭回执再补一条以系统为操作者的记录，盖住人的那一条。** 报告、数据集和快照只读已存的。

放锁后由 tick 的 `recovery` 步骤存入，紧接在 `workflow.catch_up()` 之后，它的错误同样只算这一步失败，不挡住后面的阶段恢复。它在 `auto` 步骤之前，所以自动浇水看到的已是存好的记录。tick 的步骤和次序不变。

停机：`stop()` 关闭存档库之前调用 `late.close()`，排在 `workflow.close_late()` 之后，因为后者还会交来干预记录。

### 3.3 模型工具：等，但不占着循环

- **调用之前：** 派发器的 `tool_databases` 加上存档库。锁着时工具还没有开始，也不多花一次模型调用，放锁后接着做。
- **调用途中才来的锁：** 存来源（搜索、抓取）、没有来源的报告、证据卡、证据关系，都用已有的 `when_free` 存。`what` 用 None：取消时放弃也不丢付费的东西。证据卡和证据关系的次数上限在 `write` 里面再查一次，因为等待期间别的协程会运行。工具本身不重做，只重试这一次写入。
- **冻结快照：** 已写好的文件不作废。
  - 登记样本编号：线程等满 5 秒仍锁着，就再试这一批；重复写入不会多一条。
  - 最后登记：循环执行 `await until_free(db)`、`admit`、`missing`、`compared`、登记；登记遇到锁就回到开头。**从 `admit` 到登记之间仍然没有 await，每次重试都重新 `admit`。** 等待期间条件变了，就照现在的规则拒绝，删掉文件。
  - 开始之前：`_freeze` 先 `until_free(archive.db)`，紧接着 `late.flush()`，再做原有的第二次 `_may_freeze`。否则快照会无声地缺少还在内存里的干预和浇水记录。
- **发布报告：** 保持现在的“锁着就拒绝，什么都没读、没存”。再补一处：存档的写事务在读留出集之前就打开，到报告登记后才提交，这样唯一一次确认性读取不会因为恰好此时来的锁而白费。次序是先存档、后 `agents`；推进轮次仍在提交之后。

### 3.4 tick 里的其他存档写入

`never_wait` 对整个连接生效，所以它们也不再停住循环。逐个看过：

| 写入 | 锁着时 |
| --- | --- |
| 读数冻结的开始和结束 | 要改：遇到锁就清掉“上次检查的时间”，下个 tick 再查，不算步骤失败。不改的话要等 5 分钟，还会误报 `tick_step` |
| 边缘关泵的更正 | 不改：现在就会记日志，10 秒后再试 |
| 自动浇水的记录 | 由 3.2 解决。按代码，现在是每个 tick 再试一次，每次停约 5 秒 |

## 4. 用户和设备看到什么

- 存档库被锁时，保护规则、关泵和浇水时长不再受人和模型的操作影响。发给设备的命令不变。
- **浇水：** 照常浇。`POST …/manual-tasks/irrigate` 答 200，多一个字段 `record_waits`；为 true 时 `task` 里是还在等的那条记录。任务列表的每一行也有 `record_waits`。再按一次得到已有的拒绝 `irrigation_already_ran`，不会浇第二次。

| 新文字 | 中文 | 英文 |
| --- | --- | --- |
| `tasks.irrigatedWaits`（完整浇完时的提示） | 已浇水：{name}。别的程序占用了存档，记录稍后自动存入；不要再浇一次。 | Watered: {name}. Another program holds the archive, so the record will be stored later by itself. Do not water again. |
| `tasks.recordWaits`（列表里那一行，部分完成时也显示） | 这条记录还没存入存档，放开后自动补上。 | This record is not in the archive yet; it is added once the archive is free. |

- **接管、交回：** 照常成功，记录稍后存入，不用做什么。
- **锁满 60 秒：** 不加新告警，改写已有的 `samples_waiting`（键 `archive`），让人知道录入会失败。代码和处理办法不变：
  - 中文：“别的程序占用存档数据库已超过 1 分钟。新的采样数据没有丢，恢复后自动补上。在那之前，录入测量和证据会失败，AI 助手的工具调用暂停。”
  - 英文：“Another program has held the archive database for over a minute. No reading is lost; they are added once it is free. Until then measurements and evidence cannot be entered, and the AI roles' tool calls are paused.”
- **模型：** 锁着时工具调用等着，放锁后得到正常结果。上表的工具不再因为锁答 `failed (OperationalError)`。

对照[控制与安全模型](../../wiki/zh-CN/Control-and-Safety-Model.md)：没有给模型任何新权限，没有新的设备写入路径，关泵和保护不等任何新的东西。

## 5. 原型

在草稿副本里做了 `never_wait`、3.2 的核心和冻结的重试，用同一个脚本再量，锁 8 秒：

- 所有路径的停顿不超过 0.02 秒；计划 2 秒的泵开 2.0 秒。
- 浇水答 200，放锁后有一条任务记录；接管后有一条干预记录，没有告警。
- 三种时刻到来的锁，冻结都在放锁后完成，快照各一份。
- 相关目录的 5,178 个已有测试通过。唯一失败的是 `test_which_databases_never_wait_after_the_start`，它断言存档库仍会等，应当改。

没有做进原型的：文献工具、发布报告的改动、读数冻结的改动、列表合并和页面。

## 6. 要改的文件（开发的认领）

一个 PR。拆开不安全：先做 `never_wait` 会让短锁也丢记录，先做别的又没有解决停顿。建议的提交次序：`late_records` 和它的使用者，冻结和工具，`never_wait`，页面和文档。**排在 PR #242 之后**（用它的公共夹具）。

源码：

- `src/growbridge/archive/late_records.py`（新）、`archive/store.py`（只加 `late`，现有 770 行）、`archive/snapshot.py`
- `src/growbridge/runtime.py`（现有 765 行，上限 800）、`runtime_mirror.py`、`runtime_ingest.py`（告警文字）、`runtime_agents.py`
- `src/growbridge/irrigation_run.py`、`auto_irrigation.py`、`workbench/manual_tasks.py`、`observer/frozen_watch.py`
- `src/growbridge/agents/` 的 `handlers_literature.py`、`literature_cards.py`、`handlers_evidence.py`、`handlers_researcher.py`、`handlers_report.py`（现有 791 行，所以把持有事务的一段抽到新文件 `agents/report_store.py`）
- `src/growbridge/web/workbench/pages/stage-tasks.js`、`i18n/` 的 `stages.en.js`、`stages.zh.js`、`messages.en.js`、`messages.zh.js`

测试：

- 新：`tests/archive/test_archive_late_records.py`、`tests/test_runtime_locked_archive.py`、`tests/workbench/test_workbench_locked_archive.py`、`tests/dispatch/test_dispatch_locked_archive.py`
- 改：`tests/archive/test_archive_snapshot_prepare.py`、`tests/dispatch/test_dispatch_report_locked.py`、`tests/test_auto_irrigation.py`、`tests/test_runtime_locked_observer.py`、`tests/observer/test_frozen_watch.py`、`tests/web/stage-tasks.test.mjs`

文档，中英文同一次提交：

- `docs/wiki/{en,zh-CN}/` 的 `API-Reference.md`（`record_waits`）、`Data-Archive-and-Traceability.md`、`Troubleshooting-Runbook.md`（`samples_waiting`）、`Code-Structure-and-Extension-Points.md`（新文件）、`Status-and-Known-Limitations.md`
- `changelog.d/fix-archive-lock-operator-writes.md`（新）

`runtime.py`、`stages.*.js`、`messages.*.js` 和几个 wiki 页也在别的待做任务的认领里，要依次合并。

## 7. 测试

先写测试，全部用模拟设备。锁由第二个连接用 `BEGIN IMMEDIATE` 握住。**“没有等锁”按语句被允许等多久判断**，用公共夹具 `database_waits.assert_none_waited()`，不按真实用时。

`LateRecords`：

1. 锁着时排队，放锁后按次序各存一次；没有锁时立刻存。
2. 磁盘满（用 `max_page_count`）时留着，后面的照试。程序错误只丢那一条，并写日志；日志不含人写的备注。
3. `close()`：没有锁就存下，有锁就写日志，都不抛错。

真实运行时：

4. 参数化第 2 节的每个人的操作：没有一条语句等锁；答 503 的什么都没存，放锁后同一请求成功且只有一条。
5. 浇水途中录入测量：语句不等锁，关泵已发出，运行记录的时长是计划值。
6. 锁着时浇水：200、`record_waits` 为真、泵开关各一次。再按：拒绝，泵没有再开。放锁后的下个 tick：一条记录，操作者和备注是人的；开着自动浇水时也只有一条。
7. 锁着时自动浇水：步骤不失败，下一次到期的浇水不受影响，放锁后各一条记录。“没有执行”同样。
8. 放锁后、tick 之前，人把同一次任务记为完成：人的记录在后，以它为准。
9. 锁着时接管：阶段改变，没有告警，放锁后一条干预，时间是接管的时间。锁着时停机：阶段状态已存，日志写明丢了哪条。
10. 锁着时读数冻结：没有失败的步骤，放锁后的下个 tick 就有记录和告警，不等 5 分钟。
11. 保护规则在锁期间触发：命令发出。

模型工具：

12. 锁在三个时刻到来（开始前、登记编号前、最后登记时）：冻结在放锁后完成，一份快照；等待期间 tick 照走。
13. 等待登记期间，轮次离开了数据核验，或录入了留出批次的数据：放锁后拒绝，没有快照，没有留下目录。
14. 锁期间接管，放锁后立刻冻结：快照里有这条干预。
15. 等待中取消冻结：没有快照，没有留下目录。
16. 搜索、抓取、证据卡、没有来源、证据关系：途中来锁，放锁后各存一次，外部请求只发一次；次数上限仍有效。
17. 派发器：调用之前存档被锁，工具不开始，放锁后只执行一次。
18. 发布报告：读留出集之前被锁，拒绝且没有读取记录；读取时存档的写锁已在手里（此时第二个连接拿不到锁）。

网页：完整、部分完成和 `record_waits` 的提示各一；列表里有等待说明。

第 12 到 17 条涉及等待和取消。新代码只用已有的 `when_free` 和 `until_free`（内部是 `asyncio.sleep`），不用 `wait_for`；测试用事件定次序，由 CI 在 3.11 和 3.13 上跑。

合并前要做安全审查：改了 tick 的一步和浇水的记录。

## 8. 不做

- 内存里的记录在崩溃时丢失。浇水本身仍在控制账本里：截止时间之前再按一次，会取回那次运行并补上记录，不会再浇。干预记录仍在工作流库里；重启后与存档比较并补齐，留给另一个任务。
- 干预记录因磁盘满等原因存不进：照旧告警，不重试，归同一个任务。
- 锁期间新出现的读数冻结不会暂停阶段，因为要先记下这段时间。锁得久时以前也是这样。
- 发布报告时，提交之后、推进轮次之前才来的工作流锁：报告已存，轮次没有推进，和现在一样。
- 不查是谁占着锁，也不强行解锁。

## 9. 决定

1. 存档库启动后也不等锁，对整个连接生效，不逐条加参数。
2. 人录入的内容锁着就立刻失败，用已有的 503 和 `database_locked`，不加新代码。
3. 已经发生的事（浇水的结果、干预）留在内存，放锁后存一次；请求照实回答，浇水的回答标明记录还在等。
4. 存档被锁不拒绝浇水：浇水不依赖研究记录。
5. 判断“是否浇过”和“以哪条为准”时，等着的记录与已存的同样算数。
6. 模型工具在开始前等锁；途中的写入等到写成；工具不重做。
7. 冻结遇到锁时保留已写好的文件，每次登记前重新核对，核对与登记之间没有 await。
8. 冻结之前先存完等着的记录。
9. 发布报告时先拿到存档的写锁，再读留出集。
10. 不加新告警，改写 `samples_waiting` 的文字。
11. 读数冻结的检查遇到锁，下个 tick 再查，不算步骤失败。
12. 一个 PR，排在 PR #242 之后。
