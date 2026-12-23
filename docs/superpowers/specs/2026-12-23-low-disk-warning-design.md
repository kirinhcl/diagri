# 磁盘空间不足：提前告警，太少时不开泵、不开始阶段（设计）

**日期：** 2026-12-23 · **状态：** 团队设计（T-0285） · **分支：** `feat/low-disk-warning`（从 `origin/main` 10a18c9c 开）

## 1. 为什么

磁盘写满会连累所有数据库，现在却没有任何提前告警。已有的 `StorageGuard` 只管一件事：剩余低于 512 MiB 时，拦下运行中阶段的设备写入。这恰好是最不该停的：灯停在原来的档位，阶段也结束不了；而开泵和开始新阶段反而不受限制。分支 `fix/full-disk-pump-off` 上的设计（下称“满盘设计”）处理真的写不进以后怎么办，本设计处理之前的一段。

## 2. 现在的行为

### 2.1 实测

草稿脚本，真实运行时加模拟设备，Python 3.14，开发用的电脑。剩余空间由注入的假函数给出，没有占用真的磁盘。服务器和真实设备没有测。

| 情况 | 结果 |
| --- | --- |
| 剩余 400 MiB，开始阶段 | 允许 |
| 随后 20 分钟（阶段应在第 10 分钟结束） | 设备写入 0 次。**阶段一直是“运行中”，结束动作发不出去。** 有严重告警 `write_refused`，灯和排风各一条 |
| 同样条件，去掉这道拦截 | 写入 4 次，阶段按时结束；存档里共 12 条动作记录，合计不到 7 KB |
| 剩余 400 MiB，温度超过保护线 | 保护写入照发 |
| **读剩余空间时报错** | 执行步骤每个 tick 失败，**保护写入一次也没有发** |
| 读一次剩余空间（本地磁盘） | 约 1 微秒 |

倒数第二行是现有的安全缺陷：`allows()` 先读磁盘，再看是哪类写入，所以“永远允许”的保护和养护也会被读取错误挡住。

### 2.2 按代码读到的

- 低于 2 GiB 这条线**现在没有任何作用**。它要拦的三类写入（研究缓存、批量传输、计划外图像）没有一处来问。
- 开泵、开始阶段和设备测试都不看剩余空间。
- `/api/health` 和运行健康检查都不包含磁盘空间。
- Wiki 只把 `storage_guard` 列为 `write_refused` 的一个原因，没有说界线。架构文档 11.5 节的要求是“关键记录**仍无法落盘**时”才暂停新的实验动作，现在的 512 MiB 拦截比它早得多。

## 3. 界线，以及能提前多久

### 3.1 数据目录长得多快

每条样本让几个数据库合计增长多少（3,000 条样本，写前日志不计，它不会一直变大）：

| 传感器 | 采集库 | 存档库 | 合计 | 每天（每 6 秒一条，14,400 条） |
| --- | --- | --- | --- | --- |
| 3 个 | 396 字节 | 827 字节 | 1.2 KB | 约 18 MB |
| 23 个 | 974 字节 | 1,258 字节 | 2.2 KB | 约 32 MB |

采集库默认只留 30 天，之后只有存档继续长，每天约 12 到 18 MB。每 6 秒一条是假设；若每秒一条，按比例是每天约 105 到 190 MB。

一次性的占用（推算，没有测）：冻结一个 60 天阶段的快照约 0.35 到 0.6 GB。备份若放在同一块磁盘，每次还要暂时多占一份数据库。

### 3.2 两条线

| | 开始 | 解除 | 级别 |
| --- | --- | --- | --- |
| **偏低** | 低于 2 GiB，连续 60 秒 | 回到 3 GiB | 警告 |
| **严重不足** | 低于 512 MiB，读到就算 | 回到 1 GiB（降为偏低） | 严重 |

| 谁在占用空间 | 从偏低到严重不足（1.5 GiB） | 从严重不足到写满（512 MiB） |
| --- | --- | --- |
| 只有 DiAGRI，每天 32 MB | 约 50 天 | 约 17 天 |
| 只有 DiAGRI，每秒一条样本，每天 190 MB | 约 8 天 | 约 3 天 |
| 别的程序每小时写 1 GB | 约 1.6 小时 | 约 32 分钟 |
| 别的程序每秒写 100 MB | 约 16 秒 | 约 5 秒 |

所以平时有几天到几周处理。突然的大量写入，任何界线都来不及预警，由满盘设计兜底。512 MiB 的作用是：开泵以后，默认最长 5 秒的一次浇水能在写满之前记完关泵。

### 3.3 和导出的关系

导出（分支 `fix/export-stop-and-space`）必须留 2 GiB，与“偏低”线是**同一个常数**。它途中一发现低于 2 GiB 就停下，并删掉临时文件，预计只越线一两秒，所以 60 秒的等待使导出**自己不会触发**这条告警。偏低期间，导出会被拒绝。

开始和解除之间留出 1 GiB 和 0.5 GiB 的间隔，剩余空间在线附近来回时告警不会反复开关。

## 4. 规则

| 操作 | 偏低 | 严重不足 | 读不出剩余空间 |
| --- | --- | --- | --- |
| 关泵、保护写入、养护和空闲档位 | 照常 | **照常** | **照常** |
| 正在进行的浇水，到时间关泵 | 照常 | **照常** | **照常** |
| 运行中阶段的灯、排风、风扇，以及结束动作 | 照常 | **照常（改变）** | **照常（改变）** |
| 暂停、恢复、自动恢复、中止、接管、交还 | 照常 | 照常 | 照常 |
| 存样本、记录、告警 | 照常 | 照常 | 照常 |
| 手动设灯、排风、风扇，以及它们的设备测试 | 照常 | 照常 | 照常 |
| **开泵**：手动、计划、自动、水泵测试 | 照常 | **拒绝** | **拒绝** |
| **开始阶段** | 照常 | **拒绝** | **拒绝** |

### 4.1 运行中的阶段不再被拦

这改变现在的行为，理由是：

- 拦下它几乎不省空间。一次写入约几 KB，而样本照样在存，每天几十 MB。
- 代价很大：灯可能整夜亮着，光周期被破坏，阶段不能结束。按 3.2 的表，这会比真正写满早约 3 到 17 天发生。
- 去掉它不会产生没有记录的写入：意图写不进控制账本，命令就不发，今天就是如此。

只改这一处，不给任何命令新的权限。

### 4.2 读不出时

- 一次读取失败不算什么，60 秒内沿用上一次的结果。连续 60 秒没有成功读数，才算“读不出”；刚启动、第一次就读失败时立刻算。
- 读不出**不当作够用**，所以拒绝开泵和开始阶段，并发严重告警。
- 它也不停下运行中的阶段。但自动浇水会被拒绝，这一点告警里写明。
- 读到一次就恢复，级别按读到的数重新判断。

### 4.3 在哪里检查

- **开泵**只有一个检查点：`RequestChecks._authorize` 里 `starts_pump` 为真的分支，手动、计划、自动和水泵测试都经过它。它在受理时查一次，在真正开泵之前的 `_recheck` 里再查一次。放在现有各项检查之后，所以联锁等更重要的理由先报。开泵以后不再检查。
- **开始阶段**在 `_check_startable`，只有 `start_stage` 用它，恢复和交还不经过。
- 两处都调用 `control.check_storage()`，只看内存里的级别，不读磁盘。没有接上 `StorageGuard` 的控制服务（单元测试）一律放行。

## 5. 怎样读，不拖住 tick

- `StorageGuard` 保存最近一次读数和当前级别。`read()` 读磁盘并算出新状态，一次赋值替换整个不可变的状态对象；`level()` 只看内存。
- 新的 tick 步骤 `storage` 排在 `backup` 之后、`health` 之前。每 10 秒起一个**守护线程**去 `read()`，不等它；tick 只按 `level()` 开关告警。
- 上一次还没读完就不再起新的。文件系统卡住时最多占着一个线程，满 60 秒按“读不出”处理。不用公用线程池，否则停服务时可能要等这个线程。
- 第一次读在 `build_runtime` 里同步做，那时还没有 tick，同一目录的数据库也正在那里打开。
- 时间用真实的单调时钟，可以注入。不用实验时钟，因为系统时间跳变与磁盘无关。

若数据目录所在的文件系统整个卡住，数据库写入本身也会停住循环，这一点本设计不改变。

## 6. 用户看到什么

### 6.1 告警

一个新种类 `storage_space`，键 `data_dir`，同时最多一条，内容随级别更新。现有种类都不合适：`write_refused` 是按阶段和通道的，`run_health` 会让外部心跳报失败，而此时实验运行正常。从警告变成严重时会再通知一次，这是现有的规则。只在级别变化时写告警库；没存成就在下个 tick 再试。

| 代码 | 中文 | 英文 |
| --- | --- | --- |
| `storage_low`（警告） | 服务器的空闲磁盘空间不到 2 GB。实验和浇水照常，导出会被拒绝。 | The server has less than 2 GB of free disk space. Experiments and watering go on; exports are refused. |
| 处理办法 | 请管理服务器的人清理磁盘，空出 3 GB 后告警自动关闭。不要删除 DiAGRI 的数据文件。如果降到 0.5 GB 以下，就不能开始浇水，也不能开始阶段。 | Ask whoever manages the server to free disk space; the alert closes at 3 GB. Do not delete DiAGRI's data files. Below 0.5 GB, no watering and no stage can start. |
| `storage_critical`（严重） | 服务器磁盘快满了：现在不能开始浇水（包括自动浇水），也不能开始阶段。正在运行的阶段、保护动作和关泵照常。 | The server's disk is almost full: no watering, automatic watering included, and no stage can start. Running stages, protection and pump-offs go on. |
| 处理办法 | 请管理服务器的人尽快清理磁盘，空出 1 GB 后可以重新浇水。这之前请人工给植物浇水并记录。不要删除 DiAGRI 的数据文件。 | Ask whoever manages the server to free disk space soon; watering works again at 1 GB. Until then, water the plants by hand and record it. Do not delete DiAGRI's data files. |
| `storage_unreadable`（严重） | 读不到服务器还剩多少磁盘空间。为安全起见，现在不能开始浇水（包括自动浇水），也不能开始阶段。正在运行的阶段、保护动作和关泵照常。 | The server's free disk space cannot be read. To be safe, no watering, automatic watering included, and no stage can start. Running stages, protection and pump-offs go on. |
| 处理办法 | 请管理服务器的人检查存放数据的磁盘。能读到后会自动恢复。这之前请人工给植物浇水并记录。 | Ask whoever manages the server to check the disk that holds the data. This ends by itself once it can be read. Until then, water the plants by hand and record it. |

种类名称：“服务器磁盘空间” / “Server disk space”。步骤名称 `tickStep.storage`：“磁盘空间检查” / “disk space check”。告警不带参数，文字里的数字由测试与常数核对。

### 6.2 拒绝

两个新理由，都归在现有的 `state` 之下，没有参数：

| 理由 | 中文 / 下一步 | 英文 / 下一步 |
| --- | --- | --- |
| `storage_critical` | 服务器磁盘快满了，现在不能开始浇水或开始阶段。/ 请管理服务器的人至少空出 1 GB 再试。急需浇水时请人工浇水并记录。关泵仍然有效。 | The server's disk is almost full, so no watering or stage can start now. / Ask whoever manages the server to free at least 1 GB, then try again. If the plants need water now, water them by hand and record it. Switching the pump off still works. |
| `storage_unreadable` | 读不到服务器还剩多少磁盘空间，所以现在不能开始浇水或开始阶段。/ 请管理服务器的人检查磁盘，恢复后再试。急需浇水时请人工浇水并记录。关泵仍然有效。 | The server's free disk space cannot be read, so no watering or stage can start now. / Ask whoever manages the server to check the disk, then try again. If the plants need water now, water them by hand and record it. Switching the pump off still works. |

自动浇水被拒绝时，在两小时的准时窗口里照旧反复尝试；错过了就记 `not_run`，并发已有的严重告警 `auto_irrigation_missed`。`not_run_reason` 新增同名的两个值：“服务器磁盘快满了。” / “The server's disk was almost full.”；“读不到服务器剩余的磁盘空间。” / “The server's free disk space could not be read.”

## 7. 要改的文件（开发的认领）

- `src/growbridge/archive/storage.py`：状态、两条线和解除线、`read()`、`level()`；`STORAGE_CRITICAL_BYTES` 也移到这里。删去 `allows()` 和各类写入的名单，因为再没有人用。
- `src/growbridge/runtime_storage.py`（新）：tick 步骤、守护线程、告警。`src/growbridge/runtime.py`：接线。
- `src/growbridge/control/service_checks.py`（`check_storage`、`_authorize`）、`src/growbridge/control/refusals.py`、`src/growbridge/ports.py`、`src/growbridge/sim/control.py`、`src/growbridge/workflow/service_start.py`。`control/service.py` 已有 781 行，不动它。
- `src/growbridge/executor/engine.py`、`src/growbridge/executor/writes.py`：删去 `allow` 和 `storage_guard` 拦截。
- `src/growbridge/runtime_refusals.py`：只加注释。`storage_guard` 仍留在 `PERSISTENT_CODES` 和文字目录里，因为旧告警还要能显示；升级时还开着的旧告警，在该通道写成功或阶段结束后照常关闭。
- `src/growbridge/auto_irrigation.py`（`CONDITIONS`、`_BY_REASON`）、`src/growbridge/codes.py`、`src/growbridge/denial_codes.py`
- `src/growbridge/web/workbench/i18n/` 的 `codes.*.js`、`messages.*.js`、`denials.*.js`、`stages.*.js`（各中英文）
- 测试：`tests/archive/test_archive_storage_backup.py`、`tests/archive/test_archive_storage_guard.py`（新）、`tests/control/test_control_storage.py`（新）、`tests/control/test_control_denial_reasons.py`、`tests/control/test_fake_control_port.py`、`tests/workflow/test_workflow_start_storage.py`（新）、`tests/executor/conftest.py`、`tests/executor/executor_helpers.py`、`tests/executor/test_executor_schedule.py`、`tests/test_runtime_storage.py`（新）、`tests/test_auto_irrigation.py`、`tests/workbench/test_message_codes.py`
- `tests/web/fixtures/known-codes.json`（手写）、`tests/web/fixtures/message-codes.json`（用 `scripts/export_message_codes.py` 重新生成）
- `docs/wiki/{en,zh-CN}/`：`Control-and-Safety-Model.md`（第 4 节的表）、`Denial-Codes-and-Events.md`、`API-Reference.md`、`Architecture.md`（tick 步骤）、`Data-Archive-and-Traceability.md`、`Manual-Takeover-and-Irrigation.md`、`Troubleshooting-Runbook.md`、`Code-Structure-and-Extension-Points.md`、`Status-and-Known-Limitations.md`
- `changelog.d/feat-low-disk-warning.md`（新）

## 8. 次序

- **在 T-0266 之后。** 它把 `STORAGE_LOW_BYTES` 移到 `archive/storage.py`，本 PR 接着用；“导出会被拒绝”这句话也要它合并后才成立。
- **与 T-0256、T-0275、T-0277 互不依赖**，谁先合并都安全。会碰到同样的行：`runtime.py` 的接线、`codes.py`、文字目录，以及 `service_checks.py` 的 `_authorize`（T-0275）。后合并的一方变基，重新生成 `message-codes.json`。不要让本 PR 拖住 T-0275，那是更急的安全问题。
- 满盘设计合并后，真的写不进时由它的 `ledger_unwritable` 拒绝；两条告警可以同时开着，说的是不同的事。

## 9. 测试

先写测试，看到失败再实现。剩余空间和时钟都注入，不占用真的磁盘。

1. **级别：** 两条线和两条解除线，各测刚好等于和少一字节；低于 2 GiB 满 59 秒不算、60 秒算，中途回升就重新计时；严重不足立刻算；严重不足→偏低→正常。
2. **不反复：** 剩余空间在 2 GiB 和 512 MiB 上下来回 100 次，告警只开一条，变严重只通知一次。
3. **读不出：** 一次失败沿用旧级别；满 60 秒变成读不出；第一次就失败立刻算；读到后恢复。
4. **保护不受影响（先写这一条，现在会失败）：** 真实运行时，读磁盘一直报错，保护写入、养护写入、联锁关泵、看门狗关泵和操作员关泵都到达设备，执行步骤不失败。严重不足时同样。
5. **阶段照常（现在会失败）：** 严重不足和读不出时，灯按时开关，结束动作发出，阶段按时结束；暂停、恢复、自动恢复、接管、交还、中止都能做。
6. **开泵被拒：** 手动会话、接管后的手动、计划、自动、水泵测试各一例，两种理由各一遍；设备没有收到开泵，边缘没有预存关泵，账本里没有动作。水泵测试不留记录，空闲档位照常恢复。
7. **排队时变少：** 受理后、开泵前级别变成严重不足，这次浇水作废，设备没有收到开泵，预存的关泵已撤掉。
8. **浇水途中变少或读不出：** 不提前结束，按时关泵并确认。
9. **开始阶段被拒：** 两种理由；没有发出写入权，养护权和空闲档位不变；有空间后再点即可开始。
10. **自动浇水：** 严重不足时不开泵，窗口内恢复就浇一次；错过时 `not_run_reason` 正确，且不占用尝试次数。
11. **告警：** 打开、变严重、降级、关闭；重启时遗留的告警在第一次读数后按实际情况更新或关闭；告警库写不进时下个 tick 再试；级别不变时不写告警库。
12. **慢的文件系统：** `usage` 卡在一个 `threading.Event` 上，连续 100 个 tick 各少于 1 秒，只有一个读取线程；满 60 秒变成读不出；停服务不等它；放开后恢复。
13. **和导出一起：** 导出把剩余空间压到线下后停止并清理，偏低告警没有打开。
14. **文字：** 目录里的 2、3、0.5、1 GB 与常数一致。

不依赖 asyncio 的取消或超时；线程只用 `threading`。CI 在 3.11 和 3.13 上跑同样的测试。

### 安全审查重点

- 关泵、保护、养护和空闲档位的路径上，再没有一处读取磁盘或查看级别。
- `check_storage` 只在 `starts_pump` 为真时和开始阶段时调用；操作员关泵和 `submit` 都不经过它。
- 去掉执行器的拦截以后，意图写不进账本时仍然不发送。
- 四种开泵都经过同一个检查点，`_recheck` 拒绝时边缘的预存关泵会撤掉。
- 读取线程只写自己的状态，不碰数据库、控制服务或设备。
- 对照[控制与安全模型](../../wiki/zh-CN/Control-and-Safety-Model.md)：没有新的设备写入路径，写设备的步骤和次序不变，模型没有新权限，也不能改界线。

## 10. 不做

- 仅桥接模式（没有开启 Auto Research）：它用另一条开泵路径，也没有告警库。要做就另开任务。
- 不监视备份目录或系统临时目录所在的其他磁盘。备份失败已有自己的告警。
- 不自动删除文件，不预测哪天会满，不加设置项，不在 `/api/health` 里加字段。
- 重启会忘掉解除线的间隔：剩余在 512 MiB 和 1 GiB 之间时重启，会变成偏低，可以开泵。
- 开始阶段时不估算整个阶段要多少空间；60 天约 1 到 2 GB，由偏低告警提醒。

## 11. 决定

1. 两条线沿用 2 GiB 和 512 MiB；解除线是 3 GiB 和 1 GiB。偏低要连续 60 秒，严重不足立刻算。
2. 偏低只告警；严重不足拒绝开泵和开始阶段。
3. **运行中阶段的写入和结束动作不再因空间不足被拦**，这改变现在的行为；真的记不进账本时才不发。
4. 关泵、保护、养护和空闲档位从不看磁盘。现在读取报错会挡住保护写入，一并修好。
5. 手动设灯、排风、风扇和它们的测试不拒绝；只有水泵测试算开泵。
6. 60 秒读不出就不当作够用：拒绝开泵和开始阶段，发严重告警，但不停下运行中的阶段。
7. 开泵只在 `_authorize` 一处检查，受理时和开泵前各一次；开泵以后不再检查。
8. 每 10 秒由一个守护线程读取，tick 和各项检查只看内存；同时最多一个线程。
9. 一个新告警种类 `storage_space`，三个代码，同时最多一条；不进运行健康，所以外部心跳不受影响。
10. 拒绝理由 `storage_critical` 和 `storage_unreadable` 归在 `state` 之下；自动浇水的 `not_run_reason` 用同样的名字。
11. 删去没有人用的写入分类；`storage_guard` 只为显示旧告警而保留。
12. 在 T-0266 之后合并；与 T-0256、T-0275、T-0277 互不等待。
