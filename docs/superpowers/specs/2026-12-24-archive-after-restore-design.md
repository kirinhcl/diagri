# 恢复备份之后，读数立刻继续归档（设计）

**日期：** 2026-12-24 · **状态：** 团队设计（T-0274） · **分支：** `fix/archive-after-restore`（从 `origin/main` fad736e0 开）

## 1. 为什么

采集库 `growbridge.sqlite3` 不在备份里。恢复存档之后如果采集库是新的，行号从 1 重新开始，低于当前设备原来的游标。归档步骤因此每个 tick 都报 `source_rewound` 并停下，直到新文件的行数超过旧游标，按积累的数据量可能要几个月。这期间报告、快照、读数冻结检查和无光检查都看不到新样本（它们只读存档），采集库若再丢一次，这些读数就永远没了。

这道检查来自“只看行号分不清新行和旧行”的时候。PR #197 之后，归档按行号**加接收时间**逐行认，进度先证明属于这个文件才算数。检查已经没有要防的事，只剩下害处。**所以删掉它，不加新机制。**

## 2. 实测

真实运行时加模拟设备、假时钟。先收 61 条并归档，再换文件，每秒一条。“现在”是 `main`，“删掉检查”只去掉那次抛错，其余代码不变。

| 情形 | 现在，20 条之后 | 删掉检查，20 条之后 |
| --- | --- | --- |
| 新的空文件，同一设备 | 20 条在等，告警 | 全部已归档 |
| 新的空文件，换了设备 | 全部已归档（新设备没有旧游标） | 同左 |
| 放回较旧的副本 | 20 条在等，告警 | 新行全部归档，旧行不重复 |
| 运行中表被清空 | 20 条在等，告警 | 全部已归档 |
| 运行中文件被移走 | 服务继续写原来那个已打开的文件，照常归档；重启后得到空文件，20 条在等 | 重启后也全部归档 |
| 存档恢复成较旧的，采集库留在原处 | 备份之后的读数自动补回存档 | 同左 |
| 存档较旧，采集库也是新的 | 在等，告警 | 全部归档；备份之后、丢失之前的读数没有了 |
| 新文件用过之后，把原文件放回 | 接着归档；新文件里等着的行不在其中 | 两个文件的行各归档一次 |

- 行数超过旧游标后，`main` 会全部补上，但告警**从不关闭**。换了设备时，如果新设备以前也用过、有更高的游标，同样会停。
- 随机历史（丢失、复制、放回、换设备、清理）：只有本程序时 120 个种子，每次归档步骤之后都没有等着的行；与 #197 之前的程序交替时 120 个种子，本程序不缺、不重存，也不清理没归档的行。
- 速度（开发机）：平时每步约 0.05 ms。补积压时每个 tick 5,000 行，中位约 0.15–0.26 秒，最长一次 0.82 秒（三次测量中出现一次，另两次最长 0.28 秒）。与存档解锁后补积压是同一条路径，上限不变。
- 采集库每条读数约 315 字节。每 6 秒一条、保留 30 天，约 43 万条、136 MB。

## 3. 改什么

- **`archive/source.py`**：删除 `SourceRewound` 和 `LegacySampleSource.check`。`read_after` 改为直接调用 `observe()`，时钟未同步的时段照旧记录。`FileProgress` 的规则不改，只更新说明文字。
- **`runtime_ingest.py`**：去掉 `source.check(...)` 和 `except SourceRewound`。另加两件小事：
  - **关闭旧告警。** 每个进程里，第一次把等着的行全部归档完（最后一批不足 `BATCH` 行）时，调用一次 `resolve_alert("source_rewound", "legacy_samples")`；没存成就下一步再试。没有打开的告警时它不写库。放在 `finally` 里已有的 `_written` 旁边，每步最多试一次。
  - **记一行日志。** `(whole file)` 一行大于 0，但 `reached` 给出 0，且这一批不为空并已存好时，写一条警告：采集库与存档的进度对不上，已从现存第一行接着归档。这一行随即前移，所以只写一次；存档被锁时不写。
- **告警代码 `source_rewound` 保留**（`codes.py`、中英文名称和正文）：历史里的旧告警还要显示，回滚后旧程序也还会用。只改“怎么办”，因为“先停下”已经不对：
  - 中文：“不用停下。这一版会自动把等着的读数补进存档，补齐后告警自动关闭；几分钟后还开着，就通知管理员。”
  - 英文："You need not stop. This version adds the waiting readings to the archive by itself and then closes the alert. If it is still open after some minutes, tell an administrator."

### 什么时候还要停下来问人

没有。各种情形都能自动判断，停下只会让读数更危险。两种情况程序认不出，停下也认不出：

- **同行号、同接收时间。** 放回旧副本、时钟又被回拨之后，新行若与某条已归档的行行号和接收时间（浮点秒）完全相同，会被当成那一行。PR #197 已写明。
- **别的装置的采集库。** 每行自带设备和阶段，会记在那台设备名下，不会记到本设备。以前行数够多时也不会停。

## 4. 数据会怎样

- **不重、不错归。** 行号撞上旧文件时编号为 `<设备>:<行号>@<接收时间>`。设备和阶段照抄收到时所记，与归档早晚无关。样本和进度在同一个事务里。
- **不误删。** `prune` 仍逐行到存档里核对，与本改动无关。
- **找不回的：** 存档备份之后、采集库丢失之前的读数（两边都没有了），以及丢失时还在内存里等的读数。这段在存档里是空白，不补造。
- **快照和导出。** 已冻结的快照不改、不失效。等待期间冻结的快照缺那段样本；升级补齐后重新冻结就有。以后不再产生这种缺口。每日报告不重做。
- **编号跨恢复不唯一。** 存档恢复成较旧的之后，丢失的记录不再占用编号，新读数可能得到同一个编号。备份之后导出的旧快照文件里若有它，两者靠接收时间区分。`main` 也是这样，文档里写明。
- **原文件后来放回。** 已归档的行跳过，没归档的行补上。10 万条已归档的行要 17 个 tick，每个约 0.09 秒。中间用过的文件里，最后一次归档之后收到的行（正常停机时约一秒）只在那个文件里，所以要留着它；工作台的历史曲线读采集库，不合并两个文件。

## 5. 恢复之后操作员要做什么

程序方面什么都不用做。文档要改的是**别把好的采集库一起移走**：现在排障手册第 2 步写“移走旧的 `*.sqlite3`”，字面上包括它。两种语言写同样的内容（两页各一处，故障处理手册可只留一句并链接过去）：

> 中文：只移走这六个数据库的文件。`growbridge.sqlite3` 和它的 `-wal`、`-shm` 如果完好，就留在原处：备份之后收到的读数还在里面，启动后会自动补进存档。换新机器时，旧机器停掉服务后，把这三个文件一起复制过来。文件丢了或坏了，就把剩下的三个文件一起移走，不用做别的：服务会新建一个，新读数立刻开始归档；备份之后、丢失之前的读数找不回来。以后找到原文件，停掉服务，三个文件一起换回，换下来的也留着；已归档的读数不会重复。

> English: Move away only the files of these six databases. If `growbridge.sqlite3` and its `-wal` and `-shm` files are sound, leave them where they are: they still hold the readings received since the backup, which are added to the archive after the start. For a new machine, stop the service on the old one and copy these three files together. If the file is lost or damaged, move away together what is left of the three and do nothing else: the service makes a new file, and new readings are archived at once. Readings from between the backup and the loss cannot be recovered. If you find the original file later, stop the service, exchange all three files together and keep the ones you take out; no archived reading is added twice.

三个文件必须一起动：主文件配上别的文件的 `-wal`，SQLite 可能读错或判为损坏。

`deploy/SPLIT-DEPLOYMENT.zh-CN.md` 的停机前检查也要改：现在拿“当前设备的游标”和最大行号比。采集库换过文件后，设备的游标会长期高于最大行号，应当改看 `(whole file)` 一行；设备的游标更大只说明换过文件，不妨碍升级。

## 6. 采集库要不要进备份

不进。

- 它和存档在同一时刻备份，几乎每条读数存档里都已有，救不回备份之后的读数。
- 每 6 小时多写一份约 136 MB（开发机上复制 31 MB 约 0.06–0.08 秒，时间不是问题），还要多一个文件参加恢复，多一种新旧搭配。
- 真正能减少损失的是缩短 `backup_interval_seconds`，已经可以配置。

它里面的 `operations` 表（仅桥接模式的操作记录）只在这里有一份，丢了就没有了。那是另一件事，本设计不处理。

## 7. 回滚

不改任何表和数据格式，只换回旧代码即可。

- **回到现在的 `main`**：实测，新文件的行数仍低于旧游标时，重新报警并等待，不删没归档的行。再升级，等着的行全部补上，不缺不重，告警关闭。
- **回到 #197 之前的程序**：新文件行数不够时同样等待；够了以后它从设备的游标往下接，漏掉前面的行，再升级时补上。它的清理只看设备的游标，所以在新文件上连续运行超过 `retention_days`（默认 30 天）才会删掉没归档的行。换过采集库后，不要长期停在这样的旧版本上。

不为旧程序调低设备的游标：#197 之前的程序会因此重用已有的编号。

## 8. 要改的文件（开发的认领）

源码：

- `src/growbridge/archive/source.py`
- `src/growbridge/runtime_ingest.py`
- `src/growbridge/web/workbench/i18n/messages.zh.js`、`src/growbridge/web/workbench/i18n/messages.en.js`（只改 `msg.alert.source_rewound.action`）

测试：

- `tests/archive/test_archive_source.py`
- `tests/test_runtime_restore.py`（新）
- `tests/e2e/test_e2e_reviewed.py`（换掉 `test_a_rewound_sample_source_raises_an_alert_and_the_tick_goes_on`）

文档，中英文同一次提交：

- `docs/wiki/{en,zh-CN}/Data-Archive-and-Traceability.md`（`SourceRewound` 一条改为“采集库从头开始时”，说明编号跨恢复不唯一；备份一节）
- `docs/wiki/{en,zh-CN}/Notifications-Reports-and-Backup.md`（恢复步骤 3）
- `docs/wiki/{en,zh-CN}/Troubleshooting-Runbook.md`（恢复步骤 2）
- `deploy/SPLIT-DEPLOYMENT.zh-CN.md`（停机前检查）
- `changelog.d/fix-archive-after-restore.md`（已存在：之前一个同名分支的说明还没并入 `CHANGELOG.md`，所以在它后面加几条，不覆盖）
- `changelog.d/feat-received-row-owner.md`（“once it is longer than the lost one was”那一条已不成立，改掉；若那时已并入 `CHANGELOG.md`，就不动）

不改 `runtime.py`、`codes.py`、`store.py`、`archive/store.py`、`ports.py` 和备份代码。

## 9. 先写的测试

`tests/archive/test_archive_source.py`（前三条在 `main` 上应当失败）：

1. 丢失文件后同一设备：`test_a_lost_file_stops_its_own_device_as_before_and_then_loses_nothing` 改为第一步就归档全部 30 条，编号带时间；再收 30 条，行号越过旧游标，不缺不重；清理只删已归档的行。
2. 放回较旧的副本，行数低于游标：旧行不重存，新行立刻归档。
3. 随机历史：`now_step` 去掉检查，`History.step` 只在旧程序那一支接住抛错；`finish` 不再先把文件加长到超过所有游标。另加一组只有本程序的历史，每次步骤（批数不限）之后文件里没有等着的行。
4. 两个文件来回换（A、B、A、B），每次换之前留下没归档的行：每条恰好一次。
5. 表被清空（行号从 1 重来）：之后的行立刻归档。
6. 测试里模拟旧程序的 `before` 改抛测试自己的异常；删掉只测 `SourceRewound` 的三条。时钟未同步的两条测试不改、仍通过，证明 `observe()` 还在。

`tests/test_runtime_restore.py`（真实运行时、模拟设备、假时钟）：

7. 第 2 节表里的八种情形：每种之后 20 个 tick 内没有等着的行，每条一次，设备和阶段等于收到时的，没有 `source_rewound`。比较时用行号加时间，不能只用时间：假时钟下重启前后的两条读数时间可以相同。
8. 恢复较旧的存档、保留采集库：备份之后的读数补回，阶段正确。
9. 上一个版本留下的 `source_rewound`：积压超过一个 tick 时先不关，补齐那一步关闭；关闭没存成时下一步再试；补齐之后不再每步去试。
10. 对不上的文件只记一行日志；空文件不记；存档被锁时不记，放锁后记一次。
11. 回滚再升级：新版在新文件上归档，换成带检查的步骤运行一段（测试里模拟），再换回：不缺不重，告警关闭。

`tests/e2e/test_e2e_reviewed.py`：

12. 原来的一条改为：源读取出错时算 `archive` 步骤失败（`tick_step`），执行器照常运行。

不新增 `await`、超时或取消，3.11 与 3.14 行为相同。`tests/docs/` 和 `tests/web/` 的现有检查照跑；告警代码不变，夹具不用重新生成。

## 10. 安全

对照[控制与安全模型](../../wiki/zh-CN/Control-and-Safety-Model.md)：没有新的写设备路径，模型没有新权限，tick 的步骤和次序不变，归档出错仍只算本步骤失败。恢复之后，读数冻结和无光检查立刻又有数据可看，比现在安全。恢复编号的规则（`recovery bump`）不变。

升级时若有几个月的积压，会以每个 tick 5,000 行补完：每天 14,400 条、90 天约 130 万条，约 260 个 tick。服务器的磁盘没有测，部署后看一眼 `tick` 是否变慢。

## 11. 不做

- 不改备份范围，不写恢复命令。
- 不合并两个采集库的历史曲线。
- 不给编号加上文件标识；存档已有的编号不能改。
- 不处理仅桥接模式 `operations` 表的丢失。
- 不重做等待期间的报告和快照。

## 12. 决定

1. 删除“表的末尾低于游标就停”的检查。采集库无论是新的、较旧的还是被清空的，都立刻从它自己的进度继续归档，不需要人。
2. 归档不再发 `source_rewound`。代码和文字保留给历史和回滚；旧告警在等着的行全部归档后自动关闭。
3. 对不上的文件只写一行警告日志，不发告警：没有需要人做的事。
4. 恢复存档时，完好的采集库留在原处；`growbridge.sqlite3`、`-wal`、`-shm` 三个文件总是一起移动。
5. 采集库不进备份。
6. 不改数据格式，不调低设备的游标；回滚只换代码。
7. 样本编号只在一份存档之内唯一；跨恢复比较时加上接收时间。
8. 只部署服务器，不动树莓派。
