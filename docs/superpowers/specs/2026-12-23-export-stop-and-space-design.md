# 停服务时结束导出，磁盘空间不够时先拒绝（设计）

**日期：** 2026-12-23 · **状态：** 团队设计（T-0266） · **分支：** `fix/export-stop-and-space`（从 `origin/main` b429a0df 开）

## 1. 为什么

结果包在线程里生成，60 天的阶段要 2 到 3 分钟。线程不能取消：停服务时，请求先占满监听收尾的 5 秒，运行时停好以后，`asyncio.run` 还要等线程做完，服务可能因此被系统强杀。生成期间要几 GB 临时空间，开始前没有人检查；写满磁盘会连累系统自己的数据库。命令行 `export-dataset` 遇到临时排序文件写满时，还会误报“SQLite 读不了数据目录”。

## 2. 量到的数

草稿脚本，2 万条合成样本，Python 3.14，笔记本电脑；服务器没有测。“倍”是对快照样本文件（`samples.jsonl`）的大小。

| 项 | 结果 |
| --- | --- |
| 模拟设备的样本：两张样本表 / 再加最大一张表的副本 / 压缩包 | 4.7 倍 / 8.3 倍 / 0.4 倍 |
| 推算到 60 天、每 6 秒一条（864,000 条） | 约 3.7 GB（以前由另一组样本推算为 2.7 GB） |
| 故意造的极端样本，80 个很短的键 | 表加副本 21 倍 |
| 排序用的临时文件 | 每条样本约 55 字节，排序时估计再要一份 |
| 查一次剩余空间 | 约 1 微秒 |
| 864,000 条的排序 / 计算哈希 | 0.13 秒 / 每秒约 2 GB |

所以倍数随设备的传感器数量变化，开始前只能粗估；真正保住余量的是生成期间反复检查。

## 3. 用户看到什么

- **停服务时正在导出：** 导出预计在一两秒内结束，按钮旁显示“服务正在停止，导出没有完成”，下一步是“等服务恢复后再导出”。排队等待的导出和停止期间新来的导出得到同样的回答。如果连接先断了，显示现有的网络错误。
- **空间不够：** 开始前就拒绝，说明服务器大约要有多少 GB 空闲。生成途中空间降到余量以下，或者磁盘真的写满，给出同一个拒绝；不会给出缺了数据的压缩包。
- 导出结束、被停止或失败后都不留临时文件。进程被强杀时留下的，下次服务启动或下次导出时清掉。
- 设备侧没有变化。收到停止信号时，仍然先结束浇水，再通知导出。

## 4. 改什么

### 4.1 一个检查函数，管停止和空间

`dataset` 和 `export` 的长循环接收一个无参数的 `check`，默认什么也不做。它抛出什么，导出就以什么结束。服务里的 `check` 依次做两件事：

1. 停止标志已设：抛出 `export_stopped`。
2. 临时文件夹所在磁盘的剩余空间低于余量：抛出 `export_no_space`。

调用的位置：

| 位置 | 多久一次 |
| --- | --- |
| `SampleFile.in_order` 的两遍读取 | 每 1,000 条样本 |
| `spreadsheet_copy` | 每 1,000 行 |
| 写入压缩包 | 每 1 MB |
| 拿到“一次只做一个”的锁之后；每一轮、每份快照、每次分析运行之前；`croissant.json` 之前 | 每次 |

写入压缩包改为用 `ZipInfo.from_file` 加 `zip.open(info, "w")` 分块复制，压缩方式照抄 `zip.compression`。已在 Python 3.14 上核对：结果与 `zip.write` 逐字节相同，写到一半抛错后仍能正常关闭。

两次检查之间最长的一步是给一份快照或一组表算哈希，按上面的速度约一秒，不再拆。

### 4.2 谁设停止标志，什么时候

- `Runtime` 新增一个 `threading.Event` 和方法 `close_for_stop()`：先调用 `control.close_for_stop()`，再在 `finally` 里设标志。两步都不等待。
- `cli.py` 把停止信号的回调从 `runtime.control.close_for_stop` 换成 `runtime.close_for_stop`。
- `Runtime.stop()` 开头也设标志，覆盖没有信号的停止。
- 标志经 `Runtime.workbench()`、`create_workbench`、`Workbench` 传到 `ExportService`；不传时没有停止标志。

导出与监听收尾同时结束，停止预算（27 秒，上限 30 秒）里没有新增步骤，停止顺序也不变。不为“请求被取消”另设标志：uvicorn 停止时只在收尾超时后取消请求，那时标志早已设好。

### 4.3 空间

新文件 `dataset/space.py`，服务和命令行共用：

- **余量** 2 GiB，就是现有存储保护的“偏低”线。常数 `STORAGE_LOW_BYTES` 从 `runtime.py` 移到 `archive/storage.py`，`runtime.py` 改为导入它。
- **估算：** 要导出的各轮各阶段的快照中，最大的一份样本文件（`samples.jsonl` 加 `samples_untrusted.jsonl`）乘以系数。结果包乘 10，命令行只写表，乘 5。只查表和文件大小，不读内容。多份快照的临时表不同时存在，已写进压缩包的部分由途中检查管。
- **开始条件：** 剩余空间不少于估算加余量。先清掉遗留的临时文件，再检查。
- 还不能导出的轮不参与估算，由原来的检查给出原来的拒绝。

服务启动、建立工作台路由时也清一次遗留文件；`serve` 那时已持有数据目录的锁，不会删到别的服务进程的文件。压缩包和 SQLite 的临时文件在创建时就已从目录里除名，进程一死系统就收回。

### 4.4 错误分清楚

- `in_order` 第二遍读样本，和第一遍一样，把读取、解析和校验错误包成 `ExportRefused`。
- 排序文件的 `sqlite3.Error` 包成新的 `SortFileFailed`，它**不是** `ExportRefused` 的子类：结果包遇到 `ExportRefused` 会跳过这份数据，只在 README 里记一笔，而磁盘故障不是数据的问题，整个导出必须失败。
- `disk_full(error)`：`ENOSPC`、`EDQUOT` 或 `SQLITE_FULL`，连同 `__cause__` 一起看。`ExportService._write` 先丢弃半成品，再把这类错误换成 `export_no_space`，并在日志里记下原始错误（排序文件可能在另一块磁盘上）。其他错误照旧抛出。

命令行 `export-dataset` 的新拒绝，都先删掉未完成的目录，退出码 1：

| 情况 | 消息 |
| --- | --- |
| 开始前或途中空间不够，或写表时磁盘满 | `There is not enough free disk space for <OUT>: about <n> GB must be free.` |
| 排序文件失败 | `The temporary sort file failed: <error>. SQLite keeps it in SQLITE_TMPDIR, TMPDIR or the system's temporary folder.` |

`--out` 与数据目录在同一块磁盘（`st_dev` 相同）时才加 2 GiB 余量，否则余量为 0。“SQLite 读不了数据目录”只留给数据目录自己的数据库。

### 4.5 两个新的拒绝理由

都归在现有的 `state` 之下：

| 理由 | 参数 | 中文 / 下一步 |
| --- | --- | --- |
| `export_stopped` | 无 | 服务正在停止，导出没有完成。/ 请等服务恢复后再导出。 |
| `export_no_space` | `min_free_gb`（估算加余量，向上取整） | 服务器的空闲磁盘空间不够，导出没有完成；大约需要 {min_free_gb} GB 空闲。/ 请让管理服务器的人腾出空间后再导出。 |

不借用 `export_too_large`（那是压缩包上限，下一步不同）或 `serve_stopping`（文字说的是浇水）。`min_` 开头的参数，控制台已会按整数显示。

## 5. 预计改动的文件

- `src/growbridge/dataset/`：`space.py`（新）、`source.py`、`build.py`、`command.py`
- `src/growbridge/export/`：`service.py`、`bundle.py`、`spreadsheet.py`
- `src/growbridge/`：`archive/storage.py`、`runtime.py`、`cli.py`、`workbench/api.py`、`workflow/denials.py`、`denial_codes.py`
- `src/growbridge/web/workbench/i18n/denials.en.js`、`denials.zh.js`；`tests/web/fixtures/message-codes.json`（用脚本重新生成）
- 测试：`tests/dataset/`、`tests/export/`、`tests/workbench/test_workbench_export.py`、`tests/workbench/test_workbench_export_off_loop.py`、`tests/test_runtime_close_for_stop.py`（新）、`tests/test_serve_signals.py`、`tests/serve_signal_child.py`、`tests/test_cli_stop_auto.py`（后两个的假运行时要有 `close_for_stop`）
- Wiki 中英文各一份：`Status-and-Known-Limitations`、`Run-a-Research-Round`、`Training-Dataset-Export`、`CLI-Reference`、`API-Reference`、`Denial-Codes-and-Events`
- `changelog.d/fix-export-stop-and-space.md`

Status 页“长阶段与事件循环”一行的最后一句（没有对长阶段测过）已经过时，改为：结果包在线程里逐条生成，60 天的阶段用了 2 到 3 分钟，循环最长停顿约 0.1 秒；临时空间约 3 到 4 GB，传感器多时更多，由较短的样本推算；空间不够时拒绝，停服务时结束导出。`export-dataset` 是单独的命令。CLI 页“磁盘写满以 traceback 结束”的说法也要改。

改动包含 `workflow/` 下的文件和停止信号的回调，合并前需要安全审查。

## 6. 测试计划

先写测试，看到它失败，再实现。剩余空间都用注入的假函数，不真的写满磁盘。

1. **停止，逐处：** 在读样本第一遍、第二遍、表格副本、写压缩包时设标志，最多再处理一个检查间隔就以 `export_stopped` 结束；临时文件夹为空。
2. **停止，排队：** 第二个导出在等锁时设标志，两个都结束，第二个没有开始写。
3. **停止，接线：** `Runtime.close_for_stop()` 先结束浇水、后设标志；前者抛错时标志仍然设好。用真实运行时加模拟设备：导出进行中调用它，正在浇水的泵收到关泵命令，导出请求得到 `export_stopped`。
4. **进程退出：** 在现有的信号测试子进程里加一个进行中的合成导出，发 `SIGTERM` 后在服务停止时限内退出，临时文件夹为空。
5. **空间，开始前：** 刚好够时通过，少一字节时拒绝，且没有写任何文件；遗留文件先被清掉；不能导出的轮仍得到原来的理由。
6. **空间，途中：** 剩余空间降到余量以下，结果是 `export_no_space`，临时文件夹为空；项目导出整个拒绝，不把这一轮记成“跳过”。
7. **磁盘真的写满：** 写表时抛 `ENOSPC`、排序文件抛 `SQLITE_FULL`（可用 `PRAGMA max_page_count` 造出），服务和命令行各测一遍；不再出现“SQLite 读不了数据目录”。数据目录的数据库出错时，消息不变。
8. **第二遍读取：** 两遍之间文件被改坏或删掉，得到 `ExportRefused`。
9. **不变：** 黄金文件和压缩包内每个文件的内容不变；内存测试照旧通过。
10. **启动清理：** 建立工作台时删掉遗留的 `tables-*`，不动 `pseudonym.key`。

停止只靠 `threading.Event`，不依赖 asyncio 的取消时序；第 3、4 项仍由 CI 在 3.11 和 3.13 上跑，断言只看事件顺序和宽松的总时限。

## 7. 不做的

- 不加设置项，不加取消按钮，不显示进度；浏览器关掉页面后，导出仍会做完。
- 不监视 SQLite 临时目录所在的磁盘；它写满时按 4.4 报错。
- 命令行被强杀时，`--out` 旁边会留下 `.<名字>.partial-*`，由人删除；wiki 写明。
- 不缩小临时空间本身，也不改压缩包上限。

## 8. 决定

1. 停止和空间共用一个注入的检查函数；`dataset` 层不认识服务，也不认识拒绝代码。
2. 停止标志在收到停止信号时设，排在结束浇水之后；`Runtime.stop()` 再设一次兜底。停止顺序和预算不变。
3. 余量 2 GiB，与存储保护的“偏低”线是同一个常数，所以导出不会自己把磁盘用到明显低于这条线。代价是磁盘已经偏低时，很小的导出也会被拒绝。
4. 开始前按最大一份样本文件的 10 倍（命令行 5 倍）粗估，生成期间反复检查剩余空间；余量由后者保证。
5. 磁盘和排序文件的故障使整个导出失败，绝不写成“这份数据缺失”。
6. 新增 `export_stopped` 和 `export_no_space` 两个理由，不借用意思相近的旧理由。
7. 遗留的临时表在服务启动和下次导出时清理。
