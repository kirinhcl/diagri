# 尽早发现控制账本损坏（设计）

**日期：** 2026-12-24 · **状态：** 团队设计（T-0318） · **分支：** `fix/ledger-check-at-start`（从 `origin/main` f4901f0f 开）

## 1. 为什么

控制账本 `control.sqlite3` 坏了一部分时，人往往要等某次读写碰到坏页才知道，那时设备控制已经停了。如果早些知道，服务还在正常工作，人就有时间备好备份、确认水泵已关，再停下来修。

**结论：** 值得做，但要小。服务启动后的第一个 tick 在后台检查一次账本，以后每小时一次。发现损坏只发告警，不停任何设备动作。同时改正 `ledger_unwritable` 在文件损坏时的文字。其他五个数据库不加检查，已有的备份检查够用。

## 2. 实测

草稿脚本，Python 3.14，SQLite 3.53，macOS 笔记本的固态硬盘，人造账本。**没有在 Linux 服务器上测，也没有测系统文件缓存为空时的读取。** 真实账本有多大不知道；下面把 20,000 条动作当作平常大小。

### 2.1 现在能发现什么

完整的运行时加模拟设备，1,500 条动作和 1,500 条事件，共 410 页。每次把一页改成乱码，每张表或每个索引最多抽 6 页，看 5 个 tick 内有没有 `ledger_unwritable`。

| 弄坏的地方 | 占多少页 | 重启后 | 服务运行中弄坏 |
| --- | --- | --- | --- |
| 动作表 | 302 | **6 页都发现** | 都没发现 |
| 事件表 | 76 | 6 页发现 4 页 | 都没发现 |
| 动作表的两个索引 | 21 | 12 页中 11 页**没发现**，1 页起不来 | 都没发现 |
| 主机、写入权、安全规则、键值表和它们的索引 | 各 1 | 起不来 | 都没发现 |

- 这改正了 `2026-12-24-protection-unreadable-ledger-design.md` 第 2 节的一句话：“只弄坏动作表的根页，服务照常启动，没有发现损坏”。那次测的是执行器和控制服务，不是完整的运行时。完整的运行时启动后会把整张动作表与存档核对一遍，所以会读到坏页。20,000 条动作时，这次核对共 0.19 秒，分两步，每个 tick 一步。
- 真正的缺口有两个：**索引坏了，重启后也不知道；服务运行中坏了，什么都不知道。** 第二个更要紧，因为只有这时人还来得及先准备。
- 唯一在运行中会碰到它的是备份：默认每 6 小时一次，副本要先通过 `integrity_check`。实测它确实失败并发 `backup` 告警，但文字让人去查磁盘空间和备份目录，没有说文件坏了。没有配置备份目录时，这一道也没有。

### 2.2 检查要多久

另开只读连接。每个大小跑 3 次，取最长（最大的只跑 1 次）：

| 动作数（事件同样多） | 文件 | `quick_check` | `integrity_check` |
| --- | --- | --- | --- |
| 2,000 | 1.9 MB | 0.01 秒 | 0.003 秒 |
| 20,000 | 19 MB | 0.01 秒 | 0.02 秒 |
| 200,000 | 187 MB | 0.09 秒 | 0.33 秒 |
| 1,000,000 | 933 MB | 0.5 秒 | 2.0 秒 |

第一行 `quick_check` 较长，是因为它最先跑；它最短的一次是 0.002 秒。

检查 187 MB 的账本时，另一个线程同时每 20 毫秒提交一条记录：

| | 写入最长 | 写入失败 | 一个 1 毫秒循环的最长间隔 |
| --- | --- | --- | --- |
| 不检查 | 6.2 毫秒 | 0 | 1.5 毫秒 |
| `quick_check` | 0.3 毫秒 | 0 | 2.8 毫秒 |
| `integrity_check` | 0.5 毫秒 | 0 | 6.5 毫秒 |

所以检查不挡写入。它可能让事件循环多等几毫秒，目标是不超过 10 毫秒。

取消：用 `connection.interrupt()`，Python 3.14 和 3.11.15（SQLite 3.50）上都在 1 毫秒内停下。

### 2.3 检查能发现什么

468 页的账本，每次只弄坏一页：

| 弄坏的办法 | `quick_check` | `integrity_check` |
| --- | --- | --- |
| 整页乱码，或整页清零 | 468 页都发现 | 468 页都发现 |
| 只翻转一个二进制位 | 13 | 55 |

账本里没有校验和，内容里翻转一位时，两种检查多半都看不出。**检查通过不等于内容都对。**

## 3. 怎样检查

- **什么时候：** 新的后台任务 `ledger_check`，由 tick 启动，沿用 `runtime_background.Background`。第一次在启动完成后的第一个 tick，以后每 3,600 秒一次（`Background.hold`）。启动从不等它，所以关泵、联锁和恢复都不会晚。
- **怎样读：** 在工作线程里另开一个 `mode=ro` 的连接，跑 `PRAGMA integrity_check(1)`，与备份用的检查相同。不用服务自己的连接，不拿它的锁，不经过 `Database`，所以不会置上 `Database.damaged`。文件的打开也在线程里，磁盘慢时不挡循环。
- **确认：** 结果不好时，换一个新连接再查一次，两次都不好才算损坏。结果不好是指：返回的不是 `ok`，或报 `CORRUPT`、`NOTADB`。
- **不知道的情况：** 被别的程序锁住时只写日志，300 秒后再试。其他错误（例如读写错误）和超时照旧抛出，由 `tick_step` 报出，也是 300 秒后再试。这些情况都不发也不关“损坏”告警。
- **时限：** `JOB_LIMITS` 里 300 秒，与其他后台任务相同。取消或停服务时调用 `interrupt()`。
- **已经知道损坏时**（`Database.damaged` 已置上）不再检查，见第 4 节。

## 4. 发现以后

**只发告警，不把账本当作损坏。** 新的严重告警 `ledger_damaged`（键 `control`，代码同名，没有参数）。阶段、浇水、照护、保护和关泵都照常，照常写主账本。理由：

1. 大多数坏页是旧记录，服务用不到。当作损坏就会立刻停掉整个阶段，而且要恢复并重启才能继续。早知道的好处正是可以自己挑时间修。
2. 真的读到或写到坏页时，已有的规则马上接手：本次运行不再写主账本，关泵照发，保护在还能留下记录时照发，其他拒绝。
3. 万一误报，好的账本不会因此停写；下一次检查通过，告警自己关闭。

这不改变“主账本一旦发现损坏就不再写”的规则：那里的“发现”仍然只指服务自己的连接报错。代价是坏文件会多写一段时间，可能坏得更多；但恢复时本来就要换回备份。

- **两条告警不同时开：** 服务自己的连接一旦报损坏，就关掉 `ledger_damaged`，只留 `ledger_unwritable`，因为两条告诉人的话不同。
- 上一个进程留下的 `ledger_damaged` 只在检查通过，或上一条的情形下关闭，不在启动时先关。
- 重启后若坏在动作表或事件表，多半会被读到，于是直接是 `ledger_unwritable`，设备控制停下。这是现有行为，不改；它也是“先不要重启”的又一个理由。

## 5. 用户看到什么

### 5.1 新告警 `ledger_damaged`

| | 中文 | English |
| --- | --- | --- |
| 名称 | 控制记录的文件有损坏 | Control records file damaged |
| 内容 | 自动检查发现，控制记录的文件有一部分坏了。目前还没有影响设备控制，但设备控制和保护动作随时可能停下。 | An automatic check found that part of the control records file is damaged. Device control is not affected yet, but it and protection may stop at any time. |
| 处理 | 请先去看帐篷，确认温度、灯、排风和水泵都正常。先不要重启或停止服务器：重启后可能起不来，也就关不了水泵。请管理员尽快准备好备份，再按处理手册恢复。 | Look at the tent first: check the temperature, light, exhaust and pump. Do not restart or stop the server yet: it may not start again, and then it cannot switch the pump off. Ask an administrator to get a backup ready soon and then restore it as the runbook says. |

### 5.2 `ledger_unwritable` 在原因是 `damaged` 时

用新代码 `ledger_unwritable_damaged`（参数仍是 `cause`），告警种类和键不变。其他原因的文字不变。

| | 中文 | English |
| --- | --- | --- |
| 内容 | 控制记录的文件坏了，写不进去。保护动作可能已经停了。关泵仍然有效，其他设备操作都暂停。 | The control records file is damaged and cannot be written. Protection may have stopped. Pump-offs still work; every other device action is on hold. |
| 处理 | 请马上去看帐篷的温度、灯和排风，需要时在控制器上直接调。先不要重启服务器：它现在还能关泵，重启后可能什么都发不出。请管理员准备好备份，再按处理手册恢复。 | Look at the tent's temperature, light and exhaust now, and set them on the controller itself if needed. Do not restart the server first: it can still switch the pump off, and after a restart it may send nothing at all. Ask an administrator to get a backup ready and then restore it as the runbook says. |

原因从别的（例如磁盘满）变成损坏时，要做的事正好相反，所以先关掉旧告警，同一步里再开新的，让通知再发一次。旧的关不掉时，下个 tick 再试，不先开新的。

### 5.3 备份

- 备份已经先检查副本，通过才替换上一份，所以**备份目录里的每一份在存下时都通过了检查**，源文件坏了也不会盖掉好的那份。不加新的检查。
- `backup` 告警的消息加上是哪个数据库；处理办法加一句：“如果一直失败，可能是数据库文件坏了：请管理员看日志，先不要重启服务器。” / “If it keeps failing, a database file may be damaged: ask an administrator to read the log, and do not restart the server yet.”
- 备份存好之后，备份盘自己也可能坏。处理手册让人在停服务之前，用清单里的 `sha256` 核对六个文件。

### 5.4 处理手册

新的一行 `ledger_damaged`，次序是：

1. 去看帐篷。不重启，不开始新的阶段。
2. 在备份目录里核对六个备份文件的 `sha256`，看 `created_at` 是什么时候。这个时间以后的记录恢复时会丢，所以不要拖。没有备份时，让服务继续运行，先找人帮忙。
3. 挑没有浇水的时候，在现场确认水泵已关，再停服务。
4. 接着照 `ledger_unwritable` 那一行的第 4、5 步做。

`ledger_unwritable` 一行的第 2 步也加上核对 `sha256`。“从备份恢复”的第 1 步加上 `ledger_damaged`。

## 6. 其他五个数据库

不做定时检查。它们都不决定能不能关泵；存档库会很大，每小时整个读一遍不值得。配置了备份时，默认每 6 小时已经查一次，5.3 改好文字就够。备用账本 `control_late.sqlite3` 也不查：启动时会读它，读不出已有 `spare_ledger` 告警。

## 7. 要改的文件（开发的认领）

- `src/growbridge/runtime_ledger_check.py`（新：检查、确认、告警，约 100 行）
- `src/growbridge/runtime.py`（只接线。现在 786 行，上限 800）
- `src/growbridge/runtime_background.py`（`JOB_LIMITS` 加一项）
- `src/growbridge/runtime_locks.py`（5.2；`_Told` 可以换代码和消息）
- `src/growbridge/runtime_backup.py`（消息里写明哪个数据库）
- `src/growbridge/codes.py`，`src/growbridge/web/workbench/i18n/` 的 `codes.*.js`、`messages.*.js`
- `tests/test_runtime_ledger_check.py`（新）、`tests/control/test_control_ledger_lock_alert.py`、`tests/test_runtime_full_disk.py`、已有的备份测试、`tests/workbench/test_message_codes.py`、`tests/web/fixtures/` 的 `known-codes.json` 和 `message-codes.json`
- `docs/wiki/{en,zh-CN}/` 的 `Control-and-Safety-Model.md`、`Denial-Codes-and-Events.md`、`Troubleshooting-Runbook.md`、`Notifications-Reports-and-Backup.md`、`Architecture.md`、`Code-Structure-and-Extension-Points.md`、`Status-and-Known-Limitations.md`
- `changelog.d/fix-ledger-check-at-start.md`（新）

`control/`、`executor/`、`workflow/`、`archive/` 和边缘程序都不改，树莓派不用重新部署。分支 `fix/full-disk-alerts` 也要改 `runtime_locks.py`、`runtime.py` 和 i18n，后合并的一方变基。

## 8. 测试

先写测试，用完整的运行时和模拟设备。沿用 `tests/full_disk_support.py`；弄坏一个索引或一张表用它的根页，参照 `tests/executor/test_executor_unwritable_ledger.py`。

1. **启动前弄坏动作表**：几个 tick 内有严重告警。它是 `ledger_unwritable`、代码 `ledger_unwritable_damaged`，并且没有同时开着 `ledger_damaged`。现在就会有告警，新的是文字和“只有一条”。
2. **启动前弄坏动作表的编号索引的一页**，选一页启动用不到的：第一个 tick 的后台任务结束后有 `ledger_damaged`。`Database.damaged` 仍是空，阶段仍是 `running`，操作员的关泵到达设备。
3. **运行中弄坏**：到下一次检查才有告警，告警之后的阶段写入照常到达设备。
4. 好的账本：没有告警；上次留下的 `ledger_damaged` 关闭。
5. 误报：第一次坏、第二次好，不发告警。两次都坏，后来一次好，告警关闭。
6. 检查时被锁：不发、不关，300 秒后再试。读写错误：`tick_step`，下次成功后关闭。
7. 检查卡在线程里时（用事件挡住，不靠计时）：tick 照常走完，看门狗的关泵到达设备。`runtime.stop()` 会调用 `interrupt()` 并结束。
8. 检查时服务同时写账本：写入成功，检查结果是 `ok`。
9. 先磁盘满，后损坏：旧告警关闭，新告警是新事件，通知渠道再收到一次。关闭存不下时，下个 tick 再试，不会把损坏告警关掉。
10. 控制账本坏了时备份失败：上一份备份和清单不变，消息里有 `control`。

**3.11：** 取消 `to_thread` 时协程马上结束，线程还在跑，所以要靠 `interrupt()`。取消若正好在语句开始之前，`interrupt()` 不起作用，所以线程在开始查之前再看一次停止标记。不用 `wait_for`。由 CI 在 3.11 和 3.13 上跑，测试 7 是重点。

## 9. 安全审查重点

- 检查不写账本，不碰服务自己的连接和它的锁，不改 `damaged`、联锁或写入权。没有新的设备写入路径，模型角色没有新的权限。见[控制与安全模型](../../wiki/zh-CN/Control-and-Safety-Model.md)。
- 检查失败、卡住或超时，都不挡启动、tick、关泵或停止。
- “只告警”是否合适（第 4 节）：真的碰到坏页时，`ledger_unwritable` 的规则一条没变。
- 两条告警切换时不会两条都没有而无人再试；存不下时下个 tick 再试。
- 文字和手册没有让人先重启，也没有让人在水泵状态不明时停服务。

## 10. 不做

- 不在启动完成之前检查，不因检查结果拒绝启动。小表坏了时服务照旧起不来。
- 不修复账本，不自动恢复，不自动换备份。
- 发现不了内容里的零星错误（2.3）。要发现得给每条记录加校验和，现在不值得。
- 不发现只存在于磁盘、而系统文件缓存里还是好的损坏。
- 最多晚约一小时才知道；服务自己碰到坏页时仍然当场知道。
- 索引坏了时，某个请求编号可能查不到。这是现有的情形，本任务只让人早些知道。

## 11. 决定

1. 控制账本在启动后的第一个 tick 检查一次，以后每小时一次，在后台线程里，用自己的只读连接。启动不等它。
2. 用 `integrity_check`，不用 `quick_check`：平常大小只差 0.01 秒，发现的更多，与备份一致。
3. 检查的结果只发严重告警 `ledger_damaged`，不置 `Database.damaged`，不停任何写入。
4. 换新连接再查一次，两次都坏才告警；以后查到好就关闭。锁和读写错误不算损坏。
5. `ledger_damaged` 和 `ledger_unwritable` 不同时开，后者优先。
6. `ledger_unwritable` 的原因是 `damaged` 时用单独的代码和文字：保护可能已停，先看现场，先不要重启。原因变成损坏时算新事件，重新通知。
7. 备份不加新检查；告警写明哪个数据库，手册让人在停服务前核对清单。
8. 其他五个数据库和备用账本不做定时检查。
