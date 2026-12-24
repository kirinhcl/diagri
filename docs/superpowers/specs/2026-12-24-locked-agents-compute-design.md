# 模型库或计算库被锁时不停住循环，也不丢已付费的结果（设计）

**日期：** 2026-12-24 · **状态：** 团队设计（T-0278） · **分支：** `fix/locked-agents-compute`（从 `origin/main` 5b71d0fb 开）

## 1. 为什么

[锁设计](2026-12-23-locked-databases-design.md)第 11 节留下了 `agents`（模型的预算、对话、任务认领、分析记录）和 `compute`（远程计算）两个库。实测它们被锁时，只要有模型任务或计算作业在进行，循环同样会停，关泵和保护写入跟着晚。量的时候还发现另一件事：锁碰巧落在付费回答或作业提交之后，main 现在就会**丢掉费用和回答，或把同一个作业提交两次**。只改成“不等锁”会让这种丢失更容易发生，所以两件事一起解决。

## 2. 实测

草稿脚本，真实运行时加模拟设备，假模型和假计算后端，Python 3.14，开发用的电脑。服务器没有测。另一个连接执行 `BEGIN IMMEDIATE` 后不放手。

| 被锁的库 | 当时在做什么 | 循环最长停顿 | 计划开 2 秒的泵，何时关 | 保护写入（没有锁时 2.1 秒） |
| --- | --- | --- | --- | --- |
| 没有 | 模型任务 | 0.03 秒 | 2.0 秒 | 2.1 秒 |
| `agents` 或 `compute` | 什么都没有 | 不停 | 2.0 秒 | 不受影响 |
| `agents` | 模型任务开始 | **5.4 秒** | **5.5 秒** | **5.5 秒** |
| `agents` | 模型正在回答时被锁 | **10.8 秒** | **11.0 秒** | 10.8 秒停顿内没有发出，之后没有继续量 |
| `compute` | 查询已提交的作业 | **10.9 秒** | **11.0 秒** | 没有测到 |
| `compute` | 提交作业 | **5.5 秒** | **5.6 秒** | **5.5 秒** |

- tick 本身不慢（0.02 秒）：停住循环的是与它并行的模型任务和计算任务。每次写入等约 5.4 秒。
- 改成不等锁后（量的时候 `workflow` 也一并改了），`agents` 的两种情况和查询作业时，循环最多停 0.04 秒，关泵 2.0 秒，保护写入 2.1 秒。

锁在关键时刻到来，然后放开，等锁和不等锁的结果**相同**：

| 锁何时来 | 结果 |
| --- | --- |
| 模型刚回答，`agents` 被锁 | 费用记为 0，回答不在对话里，任务转为需要人处理 |
| 模型刚回答，`workflow` 被锁 | 费用和回答都在，但任务停在“进行中”：触发已被认领，不会再跑；没有期限的任务也不会过期 |
| 计算后端刚接受作业，`compute` 被锁 | 调用者得到错误；再提交一次同样的作业，远程就有**两个作业**，占两份配额 |

## 3. 做法

两个库在 `Runtime.start()` 结束时调用 `never_wait`。每次写入归入下面三类之一。

**一、花钱或远程动作之前：立刻失败，什么都没发生，以后再做。**

**二、之后：一直重试到写成，两次之间让出循环。** 新的小函数，放在 `archive/db.py`：

```python
async def when_free(db: Database, write: Callable[[], T], what: str | None) -> T
```

- 每次在 `transaction(wait=False)` 里执行整个 `write`；`is_busy` 就 `asyncio.sleep(0.25)` 后再来，其他错误照抛。`write` 是同步的，只写这一个库，所以要么全写成，要么什么都没写，重试不会记两次。
- 没有时限。等着的只是这一次模型运行或这一个作业。有时限就等于到时丢掉已付费的结果。
- 被取消时再试一次，仍不行就在日志里写明丢了什么（`what`：任务、项目或作业编号和金额，不含回答原文），然后照常取消。不拖长停机。`what` 为 None 表示放弃也不丢什么（预留一次调用），取消时不再试。
- 同一文件里还有 `write_once`（取消时的最后一次，不等、不抛错）、`is_free` 和 `until_free`（探锁）。
- 原型已试：锁 7 秒，循环最多停 0.03 秒；放锁后费用一次、作业一个。

**三、人的操作：立刻失败，请再按一次。** T-0276 合并后显示 503 和 `database_locked`。

没选的做法：

| 做法 | 为什么不选 |
| --- | --- |
| 只用 `never_wait` | 第 2 节后一张表：丢费用、丢回答、重复提交 |
| 写线程 | 共用一个连接，等待时要小心不握着 `Database.lock`；而这里本来就能让出循环 |
| 像告警那样留在内存以后补写 | 后面的步骤要读到前面的结果（剩余预算、作业状态），两处读写容易不一致 |

## 4. `agents` 库

| 写入 | 类别 | 说明 |
| --- | --- | --- |
| 认领任务 | 一 | `run_agents` 开始时和认领之前先探一次 `agents` 和 `workflow`；锁着就不开始，不算任务失败，不发 `agent_task` 告警，下一轮（30 秒）再看。认领时先拿到两个库的写锁再写任何一个，所以探测之后才来的锁也不会留下认领或期限。先提交 `workflow`：两次提交之间崩溃只会留下较早的期限 |
| 预留一次调用 `reserve` | 二 | 失败会让整个运行结束，前面付费的几轮白费。取消时不再试：还没有花钱 |
| 记费用 `charge`，包括网页搜索费和设置助手的调用 | 二 | 钱已经花了 |
| 每轮的回答和工具记录、任务结束的记录 | 二 | 顺序不变。一轮的记录在一个事务里。运行在回答之后、记录之前被取消时，回答和已做完的工具记录再试一次 |
| 任务结束的状态和后续任务（在 `workflow` 库） | 二 | 见第 6 节。两者在同一个事务里：停机不会只留下其中一个 |
| 验证性分析的认领 | 一 | 任何错误都删掉刚建的运行目录，不只是 `Denied` |
| 验证性分析的结果，或沙箱拒绝后的释放 | 二 | 一个快照只能分析一次；记不下就会在重启时被当作失败 |
| 读取留出集的登记 `evaluate`、冻结脚本、登记留出集、设预算 | 三 | 单个事务，失败时没有返回任何标签 |
| 操作员提交目标 | 三 | 先拿到 `agents` 和 `workflow` 的写锁，任务和那句话一起写。现在任务建好后对话写不进，再按一次也补不上那句话 |

- `CallBudget` 本身不变，加一个薄包装 `PatientBudget`（`reserve`、`charge` 都是 `async`，内部用 `when_free`），交给模型循环、文献工具和设置助手。`run_agent` 已经支持异步的预算和观察函数。设置助手的 `reserve` 用原来的：还没花钱，有人在等，立刻失败。
- **工具调用之前**，等到 `agents`、`workflow`、`compute` 都没有锁再执行，这样模型不会因为一次锁白花一轮。文献任务的时间上限在等待之后判断。工具执行途中才来的锁照旧作为工具错误交给模型，**不自动重做**，因为工具可能已做了一部分。
- 从认领到第一条消息之间照旧不 `await`。例外只有一处：认领刚写成，锁恰好在第一次 `reserve` 之前到来，这时会让出循环。消息可能因此旧一些；会写入的工具仍各自重新检查状态。
- `dispatch_claims` 表改在启动时建好：现在由 tick 里的期限检查顺手建，被锁时会失败。

## 5. `compute` 库

| 写入 | 类别 | 说明 |
| --- | --- | --- |
| 预留配额并登记作业 `_reserve` | 一 | 没登记就不提交，和现在一样 |
| 提交之后的一切：作业编号、被拒、回执丢失、迟到的作业 | 二 | 等待期间留在 `_inflight`，后台核对不会碰它，模型也得不到错误，所以不会再提交 |
| 后台核对 `tick` | 一 | 先探一次，锁着就不联系远程，下个 tick 再探；途中遇到锁就停下。都不算步骤失败。只读远程状态，以后再查即可 |
| 模型查询作业 | 一 | 同上，模型可以再问 |
| 取回结果：开始的登记 | 一 | 还没有下载 |
| 取回结果：下载后的登记 | 二 | **登记成功后才删远程文件**，顺序不变 |
| 取消：远程取消之后的结算 | 二 | |
| 操作员结算：第一笔 | 三 | 写成之后才动远程，不变 |
| 操作员结算、清理：最后一笔 | 写不进就算了 | 记录已写着“清理未确认”，仍列在待处理里，可以再按一次。返回这份记录，不报错 |
| 预算、余额 | 三 | |

进程在等待中停止或崩溃：作业已登记为 `prepared`，重启后照现有规则按名字找到，不会丢，也不会重复。取回的结果没登记，远程文件就还在，可以再取。

后台核对有 300 秒上限，它里面没有第二类写入，所以不会因锁而超时。

## 6. 与 T-0275、T-0276 的配合

**T-0276 之前要先合并本设计的 PR 1。** T-0276 会让 `workflow` 库也不等锁。现在 5 秒以内的锁，任务结束还能写成；之后再短的锁碰上也会让任务停在“进行中”。PR 1 先把任务结束改为重试。`when_free` 自己用 `wait=False`，所以在 `workflow` 改成不等锁之前也不会停住循环。

| 顺序 | 内容 |
| --- | --- |
| T-0275 | `control` 库，带来告警 `database_locked` |
| **PR 1** | `when_free`、`agents` 库、任务结束、`database_locked`（`agents`） |
| T-0276 | `workflow` 库、503。它改 `runtime_locks.py` 时把 `agents` 一并留在探锁的名单里 |
| **PR 2** | `compute` 库、`database_locked`（`compute`）。只依赖 PR 1，可以在 T-0276 前后 |

`runtime.py` 和 `runtime_locks.py` 是共用的文件，所以依次做，不并行。

## 7. 用户和设备看到什么

- 这两个库被锁时，保护规则、关泵计时不再停顿。发给设备的命令不变。
- 模型任务和计算作业停在原处，放锁后接着做：费用记一次，回答不丢，作业不重复。
- 锁满 60 秒出现 `database_locked`，键为库名，级别**警告**，因为设备不受影响；放锁后自动关闭：

| | 中文 | 英文 |
| --- | --- | --- |
| `agents` | 另一个程序占用 AI 助手的记录已超过 1 分钟。设备控制照常，AI 助手的工作暂停，放开后自动继续。 | Another program has held the AI roles' records for over a minute. Device control still works; the AI roles' work is paused and continues by itself afterwards. |
| `compute` | 另一个程序占用远程计算的记录已超过 1 分钟。设备控制照常，计算作业的提交和取回暂停，放开后自动继续。 | Another program has held the compute records for over a minute. Device control still works; submitting and fetching compute jobs is paused and continues by itself afterwards. |
| 处理办法 | 如果有人在服务器上用其他软件打开了这个文件，请关掉。这期间不要重启服务：刚完成的 AI 回答的记录可能丢失。 | If someone has this file open in another program on the server, close it. Do not restart the service meanwhile: the record of an AI answer that has just come in could be lost. |

## 8. 要改的文件（开发的认领）

**PR 1**

- `src/growbridge/archive/db.py`、`src/growbridge/runtime.py`、`src/growbridge/runtime_agents.py`、`src/growbridge/runtime_locks.py`
- `src/growbridge/agents/` 的 `budget.py`、`dispatch.py`、`tools.py`、`handlers_literature.py`；`src/growbridge/guide/advisor.py`、`src/growbridge/research/analysis.py`、`src/growbridge/workbench/rounds.py`
- 第 7 节的告警文字需要消息码 `database_locked_agents`：`src/growbridge/codes.py`、`src/growbridge/web/workbench/i18n/` 的 `messages.en.js`、`messages.zh.js`、`tests/web/fixtures/message-codes.json`，以及 `docs/wiki/{en,zh-CN}/Denial-Codes-and-Events.md`。写设计时漏了后面几个文件，所以还没有加；在那之前告警没有登记的消息码，控制台显示“未知”，种类和英文说明在技术详情里
- `tests/archive/test_archive_when_free.py`（新）、`tests/dispatch/test_dispatch_locked.py`（新）、`tests/guide/test_guide_advisor.py`、`tests/research/test_analysis_locked.py`（新）、`tests/workbench/test_goal_locked.py`（新）、`tests/test_runtime_locked_agents.py`（新）、`tests/test_runtime_locked_observer.py`（哪些库不等锁的断言）
- `docs/wiki/{en,zh-CN}/` 的 `Status-and-Known-Limitations.md`、`Troubleshooting-Runbook.md`、`Code-Structure-and-Extension-Points.md`
- `changelog.d/fix-locked-agents-database.md`（新）

**PR 2**

- `src/growbridge/compute/service.py`、`src/growbridge/compute/settlement.py`、`src/growbridge/runtime.py`、`src/growbridge/runtime_locks.py`、`src/growbridge/codes.py`、同样两个 `i18n` 文件
- `tests/compute/test_compute_locked.py`（新）、`tests/test_runtime_locked_compute.py`（新）、`tests/test_runtime_locked_observer.py`、`tests/web/fixtures/known-codes.json`
- 同样三个 wiki 页的两种语言、`changelog.d/fix-locked-compute-database.md`（新）

## 9. 测试

先写测试，用模拟设备、假模型和假计算后端。锁由第二个连接用 `BEGIN IMMEDIATE` 握住。“没有停住”的判断是另一个任务在锁期间继续跑，且没有一条语句以大于 0 的等待时间遇到锁（沿用 `test_runtime_locked_observer.py` 的办法）。

**PR 1**

1. `when_free`：锁着时让出循环，放锁后写一次；其他错误立刻抛出；`write` 中途出错不留下一半；等待中被取消时再试一次，写不成就记日志并取消；库已关闭时不再循环。
2. 真实运行时，模型任务在开始时、回答途中遇到锁：泵按时关，保护写入照发，没有失败的步骤。
3. 回答之后 `agents` 被锁再放开：费用一次，回答和工具记录各一条、次序正确，任务正常结束，模型没有被多调用。
4. 回答之后 `workflow` 被锁再放开：任务结束一次，后续任务一个。
5. 开始之前任一库被锁：模型没有被调用，没有认领、期限和告警；放锁后下一轮照常运行。
6. 工具调用前有锁：等到放锁才执行，工具只执行一次；工具途中的锁作为错误交给模型，不重做。
7. 网页搜索费和设置助手的费用在锁后各记一次。
8. 验证性分析结束时被锁：放锁后记为成功；认领时被锁：没有记录也没有留下目录，可以再跑。
9. 提交目标时被锁：没有建任务；放锁后同一请求编号成功，对话里有那句话。
10. 锁 59 秒没有告警，60 秒一条警告，放锁后关闭。

**PR 2**

11. 假后端接受作业后 `compute` 被锁再放开：一个远程作业，一份配额，状态为已排队。被拒和回执丢失同样各测一次。
12. 等待登记时进程停止，重启后按名字找回同一个作业。
13. `_reserve` 时被锁：后端没有收到提交，配额不变。
14. 有到期作业时被锁：后台核对不联系后端，步骤不失败；放锁后照常核对。
15. 下载后被锁：登记之前远程文件没有删；放锁后登记并清理。
16. 取消和操作员结算在每一笔写入处遇到锁：不多收费，仍需清理的一直列着。
17. 真实运行时，查询和提交作业时被锁：泵按时关，保护写入照发。

3.11 的取消与 3.14 不同，所以 `when_free` 只用 `asyncio.sleep`，不用 `wait_for`；第 1、12 条在 CI 的 3.11 和 3.13 上跑，用事件而不是短的真实等待来定次序。

## 10. 不做

- **存档库的其余写入**：干预记录的抄写、自动浇水的任务记录、读数不变的标记、操作员和模型工具写的证据与快照，按代码仍会各停约 5 秒。[存档锁设计](2026-12-23-sample-archive-lock-design.md)第 7 节已列出，另有任务（T-0244、T-0254）。
- 除此以外，按代码没有找到循环上别的、没有设计覆盖的数据库。模型运行记录、文献原文和分析目录是普通文件，不会遇到数据库锁；慢磁盘没有测。
- 磁盘满时的费用和作业登记：照旧报错。
- 模型运行途中进程崩溃：那一轮的费用和回答照旧丢失。
- 已经停在“进行中”的旧任务不自动修复。

对照[控制与安全模型](../../wiki/zh-CN/Control-and-Safety-Model.md)：没有给模型任何新的权限，没有设备步骤移动，tick 的次序不变。

## 11. 决定

1. 两个库在启动完成后不等锁；花钱或远程动作之后的写入用 `when_free` 重试到写成，没有时限，不用线程，也不在内存里另存一份。
2. 花钱或远程动作之前的写入立刻失败；锁着时不开始模型运行，也不联系计算后端。
3. 模型任务的结束（在 `workflow` 库）同样重试，并且必须在 T-0276 之前合并。
4. 工具调用前等锁放开；已经开始的工具不自动重做。
5. 等待提交登记的作业留在 `_inflight`；远程文件仍在登记成功之后才删。
6. 停机时只再试一次，丢了什么写进日志，不拖长停机。
7. `database_locked` 对 `agents` 和 `compute` 是警告，不是严重。
8. 两个 PR，顺序：T-0275、PR 1、T-0276；PR 2 在 PR 1 之后。
