# 最近 7 天的样本移出事件循环（设计）

**日期：** 2026-12-22 · **状态：** 团队设计（T-0238） · **分支：** `perf/recent-samples-off-loop`（从 `origin/main` 18ba0a8f 开）

前提：PR #166（冻结快照移出事件循环）先合并。本设计用它的 `Archive.at_one_time()`、`Archive.iter_samples`、`snapshots.in_thread` 和 `snapshots.until_stopped`，不另造一套。

## 1. 为什么

每秒一次的 tick（保护规则、水泵联锁、看门狗）和模型角色共用一个事件循环，水泵的计时和关泵也在上面。每日报告在 tick 里、模型角色的历史摘要在循环上，各自把最近 7 天的全部样本读出来并校验，只为找出数据缺口。这段时间循环停住，正在进行的灌溉会相应拖长。目标沿用 #166：每 6 秒一条样本时，单次阻塞不超过 0.5 秒。

## 2. 实测

合成归档，每 6 秒一条，读数取自 `SimulatedTransport.status()` 加常见传感器；7 天 10 万条，60 天 86 万条。Apple M4，内置 SSD。每项跑一到三次，看量级。服务器没有测。

### 2.1 现在循环上的大量读取（秒）

| 读取 | 3.14 | 3.11 | 3.13 | 多久一次 |
| --- | --- | --- | --- | --- |
| 7 天缺口（`samples` + `coverage_gaps`） | 0.6–0.8 | 1.1–1.4 | 1.1–1.2 | 报告每天一次；历史摘要每次模型运行一次 |
| 报告当天的样本和指标 | 0.11–0.13 | 0.09–0.20 | 0.11–0.14 | 每天一次 |
| 一轮的历史 `read_round_history`，60 天 | 7.4 | 12.7 | 14.4 | 模型调用这个工具时 |
| 阶段页图表，60 天 | 1.6–1.8 | 1.4–1.7 | 1.5–1.7 | 页面开着时约 15 秒一次（缓存也是 15 秒） |
| 阶段页图表，7 天 | 0.18 | 未测 | 未测 | 同上 |
| 环境页，7 天窗口 | 0.17–0.21 | 0.16–0.21 | 0.16–0.23 | 页面开着时约 5 秒一次，没有缓存 |
| 环境页，默认 6 小时 | 0.006 | 0.005 | 0.006 | 同上 |
| 读数不变检查，默认 / 最大窗口 | 0.006 / 0.04 | 0.006 / 0.04 | 0.006 / 0.04 | 5 分钟一次 |
| 灯光检查，30 分钟 / 24 小时 | 0.002 / 0.08 | 0.001 / 0.08 | 0.002 / 0.07 | 5 分钟一次；24 小时只在疑似灯不亮时 |
| 停机后一个 tick 补存 5,000 条 | 0.08 | 未测 | 未测 | 只在补存时 |

- 7 天缺口在 7 天和 60 天的归档上用时相同：查询走 `(experiment_id, at)` 索引，不扫描更早的样本。
- 一份报告合计约 0.7 到 1.5 秒。停机多日后，一个 tick 最多连做 7 份；按单份推算约 5 到 10 秒，没有直接测。
- 失败的报告现在每个 tick 重来一次，也就是每秒重读一遍。

### 2.2 7 天缺口的几种改法（秒）

| 做法 | 总时间 | 循环最长停顿 3.14 / 3.11 / 3.13 |
| --- | --- | --- |
| 整份 `samples` 放进线程 | 0.6–1.3 | 0.07 / 0.28 / 0.27 |
| `iter_samples` 放进线程，存成列表 | 0.7–1.0 | 0.13 / 0.14 / 0.09 |
| 窄查询，仍在循环上 | 0.12–0.13 | 0.13 / 0.12 / 0.12 |
| 窄查询加部分索引，仍在循环上 | 0.03 | 0.03 / 未测 / 未测 |
| **窄查询放进线程** | 0.13–0.17 | **0.013 / 0.007 / 0.025** |

“窄查询”只取计入覆盖率的样本的时间，不取内容，也不建记录对象。它得到的缺口与现在完全相等。报告当天的样本用 `iter_samples` 在线程里读：总共约 0.12 到 0.18 秒，循环最长停顿 0.02 到 0.05 秒。连做 7 份共 1.8 秒，最长停顿 0.03 到 0.04 秒。

**选窄查询加线程。** 窄查询省掉约八成以上的工作，还顺带让 60 天的 `read_round_history` 降到 1.1 秒。只用窄查询在这台机器上也达标，但阻塞随机器变慢而变长，而且当天的样本仍要整条读。部分索引要改表结构，60 天的归档首次启动要多花 1.1 秒建索引；有了线程，它没有必要。

### 2.3 实现后（秒）

真实的报告和历史摘要，60 天归档，82.6 万条（每 15 小时留一个 40 分钟的缺口）。格内是总时间 / 循环最长停顿。

| 操作 | 改前 3.14 | 改前 3.11 | 改后 3.14 | 改后 3.11 |
| --- | --- | --- | --- | --- |
| 一份报告 | 0.7 / 0.7 | 1.4–1.6 / 1.4–1.6 | 0.3–0.4 / 0.02 | 0.3–0.9 / 0.03–0.04，九次中有一次 0.23 |
| 补 7 份报告 | 5.2 / 5.2 | 9.6 / 9.6 | 1.9 / 0.02 | 2.0–2.1 / 0.04–0.05 |
| 一次模型运行（含历史摘要） | 0.5–0.6 / 0.5–0.6 | 1.1–1.2 / 1.1–1.2 | 0.2 / 0.005 | 0.2 / 0.02 |

60 天的 `read_round_history` 现在约 1.3 秒，仍在循环上（第 7 节）。

## 3. 改什么

报告和历史摘要的文字不变。用户能看到的差别：做报告、开始一次模型运行时 tick 照常；报告失败后 5 分钟再试，而不是每秒重试。设备收到的命令不变。

### 3.1 缺口的读取（`archive/readings.py`、`observer/metrics.py`、`observer/episodes.py`）

- `readings.countable_times(db, experiment_id, start, end)`：按时间顺序逐个产出 `[start, end)` 内样本的 `at`，只含计划采样、时钟已同步、质量为 `ok` 的，与 `metrics._counts` 同一条件。正文里缺 `source` 或 `quality` 时按模型默认值算。`at` 列就是采集时间，没有时是接收时间，与 `metrics._stamp` 相同。
- `metrics.coverage_gaps` 改为接收有序的时间，逐个处理，仍走现有的 `_gaps`，这样浮点结果也不变。
- `episodes` 把缺口分成两步。`gap_windows(store, windows, since, now)` 在循环上算出要读的实验、起止和允许间隔；`read_gaps(archive, gap_windows, stop)` 用 `at_one_time()` 和 `until_stopped` 读取，可在任何线程运行，不碰工作流库。真正的读取在 `gaps_in(view, gap_windows, stop)` 里，它接收一个已打开的视图，这样每日报告能让两次读取共用同一个视图。
- `project_episodes`、`recurring_for_report`、`report_recurring` 多一个可选参数 `gaps`；不给就自己读，供 `read_round_history` 和离线重放使用。协程必须先在线程里读好再传入。

### 3.2 每日报告（新文件 `runtime_report.py`，`runtime.py`，`runtime_background.py`）

`runtime.py` 的 `_daily_report` 和 `_report_text` 移到 `runtime_report.py`，`runtime.py` 因此少约 50 行。`report` 加进 `JOB_LIMITS`，上限 300 秒：tick 在原来的位置启动它，不等待，同一时间最多一个。其他步骤的顺序不动。

任务内部：

1. 在循环上取当前阶段、现在的时间和该补的日期，写法与现在相同。整个任务用这一个阶段和这组日期。
2. 对每个日期，由旧到新：
   1. 在循环上算好 `gap_windows`。
   2. 一次 `in_thread`：读当天的样本（从午夜前一个允许间隔开始）并算 `DailyMetrics`，再读 7 天缺口，两者用同一个 `at_one_time()` 视图。缺口读失败只记日志，并省去“Recurring”一节；当天的样本读失败则整份报告失败。两条都与现在相同。
   3. 回到循环上，同步读其余内容（动作、人工干预、读数不变、证据状态）、写成文字、保存、排入通知。这一段没有 `await`。
3. 动作改用 `actions_between(start, end)`，条件相同，不再读整个阶段的动作。

保存和排入通知放进同一个事务（两者都在 `observer` 库）：要么都有，要么都没有。

**会出什么事：**

| 情况 | 结果 |
| --- | --- |
| 读取时服务停止 | 任务取消，线程在 1,000 条内停下，什么也没写。下次启动时这个日期仍该补 |
| 读取时过了午夜 | 日期在开始时已定，时间窗只由日期和时区算出，不变。新的一天由以后的 tick 判断 |
| 读取时阶段结束或换了阶段 | 照样保存。报告写的是过去的日期，开始时那个阶段管着设备；丢掉它，这一天可能再没有报告 |
| 失败，或超过 300 秒 | 与现在一样发 `tick_step` 提醒（键 `report`），已做好的日期保留。5 分钟后从失败的日期再试；期间提醒保持打开，成功后关闭 |
| 同一日期做了两次 | 最多一个任务在运行，而且表的主键是项目加日期，第二份不写，也不再通知 |

“5 分钟后再试”放在 `Background`：`hold(name, seconds)` 之后，`start` 在时限内不启动这个任务，用事件循环的时钟，与 `Backups.retry_at` 相同。不能让任务自己启动后直接返回：那会被当作成功，把提醒关掉。

### 3.3 历史摘要（`agents/memory.py`、`agents/dispatch.py`、`runtime_agents.py`）

把读取放在**认领任务之前**：

1. `run_task` 先只读地看任务能否认领：进行中、角色对、触发事件没有被认领过。不能就返回 `None`，不读样本，所以一个早已认领的任务不会每 30 秒白读一次。例外：已认领但没有截止时间的文献任务，返回前仍要补上截止时间（`_start_deadline`，见 [2026-12-14 的设计](2026-12-14-dependency-wait-design.md)），否则它永远不会过期，依赖它的任务会一直等下去。
2. `await` 新的可选钩子 `prepare(task)`。它取一次 `now`，在循环上算 `gap_windows`，在线程里读缺口，返回这次运行要用的 `context` 函数。
3. 然后是现在的 `_claim`、`message_for`、写跟踪，中间仍没有 `await`。

这样现有的全部条件（任务状态、角色、认领、截止时间）都在等待之后才判断，其余内容（轮次、决定、笔记、对话）也在那时才读，不需要另写重查。等待期间被取消的任务还没有认领，下次启动照常运行。

`build_history` 多一个可选参数，内容是第 2 步的 `now` 和缺口。整个摘要都用这个 `now`，因此缺口与保护、读数不变等记录的截止时间一致。缺口读取失败时记日志，摘要是现有的 `{"error": "history unavailable"}`，任务照常运行。

`message_for(task)` 保持同步，没有 `prepare` 的结果时自己读。重放走这条路：它在单独的进程里、在数据副本上运行，没有 tick。`agents/replay.py` 不改。相同数据和相同 `now` 下，两条路给出的 JSON 逐字节相同。

## 4. 安全

对照[控制与安全模型](../../wiki/zh-CN/Control-and-Safety-Model.md)：不增加任何写设备的路径，也不给模型任何新权限。tick 里等待设备的步骤和顺序不变。报告任务只在循环上写 `observer` 库；线程只读归档，用自己的只读连接，所以不挡样本归档，也不握主连接的锁。因为改了 tick，合并前要做安全审查。

## 5. 要改的文件（开发的认领）

源码：

- `src/growbridge/archive/readings.py`
- `src/growbridge/observer/metrics.py`
- `src/growbridge/observer/episodes.py`
- `src/growbridge/runtime_report.py`（新）
- `src/growbridge/runtime_background.py`
- `src/growbridge/runtime.py`（只删去两个方法和不再用的导入，改一行步骤）
- `src/growbridge/runtime_agents.py`
- `src/growbridge/agents/memory.py`
- `src/growbridge/agents/dispatch.py`

测试：

- `tests/test_runtime_recent_samples.py`（新）
- `tests/dispatch/test_dispatch_prepare.py`（新）
- `tests/archive/test_archive_readings.py`
- `tests/observer/test_episodes.py`、`tests/dispatch/test_dispatch_memory.py`（现在靠替换 `archive.samples` 看读了哪段，改看 `countable_times`）
- `tests/agents/test_memory_history.py`
- `tests/test_runtime_report_midnight.py`、`tests/e2e/test_e2e_memory.py`、`tests/e2e/test_e2e_evidence_validity.py`（改为 `await runtime_report.report_text(...)`）
- `tests/e2e/test_e2e_tick_io.py`（`hold`）

文档，中英文同一次提交：

- `docs/wiki/{en,zh-CN}/Architecture.md`（哪些步骤是后台任务）
- `docs/wiki/{en,zh-CN}/Code-Structure-and-Extension-Points.md`（新文件、`Background` 的说明）
- `docs/wiki/{en,zh-CN}/Notifications-Reports-and-Backup.md`（代码位置、失败后 5 分钟再试）
- `docs/wiki/{en,zh-CN}/Status-and-Known-Limitations.md`（#166 改写的“长阶段与事件循环”一行：去掉已解决的，写上第 7 节剩下的）
- `changelog.d/perf-recent-samples-off-loop.md`（新）

不碰 `archive/{db,store,snapshot,ids}.py`、`agents/handlers_*.py`、`agents/replay.py`、`workflow/`、`control/`、`executor/`。

## 6. 测试

先写测试。慢步骤用 `threading.Event` 挡住，由循环放行，写法同 `tests/test_runtime_snapshot_hash.py`，不用定时等待。被挡的步骤没有在时限内放行，就说明循环被卡住，测试失败。

`tests/test_runtime_recent_samples.py`（真实运行时，模拟设备）：

1. 报告读样本时被挡住：完整的 tick 跑三次，期间样本归档写入成功；放行后报告只有一份，每个渠道只排入一次。当天样本和 7 天缺口两处各测一次。
2. 历史摘要的读取被挡住：同样跑三次 tick；放行后模型收到完整的 `history`。
3. 报告被挡住时，一次水泵运行按时关泵：放行之前模拟传输已收到关泵命令。
4. 报告被挡住时停止运行时：没有保存，线程已结束；重新启动后这个日期的报告写出，且只有一份。
5. 报告被挡住时时钟越过午夜，或阶段结束：原定日期的报告照样保存，数字和时间窗与不等待时相同。
6. 补三天的报告，第二天失败：第一天已保存，提醒打开；等待期内的 tick 不再读取，提醒仍打开；时限过后补上其余两天，提醒关闭。
7. 缺口读取失败：报告仍保存，没有“Recurring”一节。排入通知失败：报告也不保存，下次两者都有。

`tests/dispatch/test_dispatch_prepare.py`：

8. 准备期间任务被结束、过了截止时间，或触发事件被别的运行认领：不调用模型，不写新的认领。
9. 已认领的任务不触发 `prepare`。
10. 准备期间取消：没有认领，下次运行照常。
11. 准备期间新增的决定或对话出现在消息里。

其余：

12. `countable_times` 与 `_counts` 在同一批样本上结果一致，覆盖：时钟未同步、质量不是 `ok`、主动查询、没有采集时间、同一时刻两条、恰在窗口两端、正文缺 `source` 或 `quality`。
13. 新旧缺口算法对同一数据结果完全相等（用 `==`，不用近似），覆盖没有样本、只有一条、间隔恰好等于上限。旧算法的参照用 `compute_daily_metrics` 的 `gaps`。
14. `build_history` 自己读和传入缺口，JSON 逐字节相同；读取失败时是 `history unavailable`。
15. `hold` 期内 `start` 返回 `False`，过后恢复；不影响别的任务。

现有的端到端报告测试经 `settle()` 等后台任务，按阅读代码判断应当原样通过；不通过先当作行为变了来查。

本地是 Python 3.14，CI 跑 3.11 和 3.13。合并前在本地 3.11 环境（按 `ci.yml` 安装）跑 1 到 10。设计不用 `asyncio.wait_for`，300 秒上限用现有的 `within`。

合并前用第 2 节的方法重测真实的报告和历史摘要（60 天归档，3.11 和 3.14），把循环最长停顿写进 PR。时间门槛不写进测试，因为 CI 机器快慢不定。

## 7. 不做，应另立任务

1. **阶段页图表。**（已由 PR #169 完成。）60 天的阶段每次刷新阻塞 1.4 到 1.8 秒，页面开着时约 15 秒一次，是剩下的最大的经常性阻塞。环境页的 7 天窗口（约 0.2 秒，5 秒一次，无缓存）可一起改。在 `workbench/reads.py` 和 `workbench/environment.py`。
2. **`read_round_history`。** 本设计后 60 天从 7 到 14 秒降到约 1.1 秒，仍超标，要用同样的 `gap_windows` 和 `in_thread`。在 `agents/handlers_memory.py`。

读数不变检查、灯光检查和补存样本都在 0.1 秒以内，不改。不改报告的内容、时间和补报天数，不改表结构。

## 8. 决定

1. 循环上找数据缺口只读时间（`countable_times`），不读整条样本；协程里再放进线程。
2. 每日报告是后台任务，tick 不等它；读样本在线程里，其余读取、保存和排入通知在循环上一口气做完。
3. 一次报告任务用开始时的阶段和日期；阶段在读取期间结束，报告照样保存。
4. 报告和它的通知在同一个事务里写入。
5. 报告失败后 5 分钟再试，期间提醒保持打开。
6. 模型运行先读样本、后认领任务；认领到写出第一条消息之间没有 `await`。
7. 历史摘要整份用读取开始时的 `now`；读取失败只让摘要变为不可用，不挡任务。
8. 同步的 `message_for` 保留给重放和测试；在运行中的服务里必须先 `prepare`。
9. 不加索引，不改表结构。
