# 代码结构与扩展点

[English](../en/Code-Structure-and-Extension-Points.md)

这一页写给准备动手改代码的贡献者。它先给出 `src/growbridge/` 的地图，再说明让各个服务保持独立的那条依赖规则，最后针对几类常见的扩展，逐一指出要改的文件、要满足的协议和要补的测试。

## 两层结构

整个包分两层。**桥接层**（GrowBridge）是最初的守护进程，由顶层的几个模块组成，负责 BLE 连接、样本历史、本机回环 HTTP API、控制台和 MCP 工具。**DiAGRI 的其余部分**是一组子包，一个服务一个包，在 `auto_research` 打开时由 [`runtime.py`](../../../src/growbridge/runtime.py) 装配起来。不打开的话，`growbridge serve` 只运行桥接层。各个服务在运行时分别负责什么，见[架构总览](Architecture.md)；这一页只讲代码在哪里。

## 桥接层：顶层模块

| 模块 | 负责什么 |
| --- | --- |
| [`cli.py`](../../../src/growbridge/cli.py) | `growbridge` 命令和它的子命令。`serve` 要么只启动桥接层，要么启动 DiAGRI 的运行时。 |
| [`config.py`](../../../src/growbridge/config.py) | `Settings` 和 `RoleModel`，也就是私有配置文件。`load` 读取它，`initialize` 创建它。 |
| [`protocol.py`](../../../src/growbridge/protocol.py) | GGS v1 的分帧：`encode`、`Decoder`、`crc16`。 |
| [`transport.py`](../../../src/growbridge/transport.py) | BLE 连接：macOS 上是 `NativeTransport`，Linux 上是 `BleakTransport`，由 `make_transport` 选择。 |
| [`remote_ble.py`](../../../src/growbridge/remote_ble.py) | 经 SSH 通过边缘计算机连接 BLE：服务器一侧是 `SSHTransport`，边缘端运行的是辅助程序（`python -m growbridge.remote_ble`），连同它的关泵保护。 |
| [`native/BLEHelper.swift`](../../../src/growbridge/native/BLEHelper.swift) | macOS 上由 `NativeTransport` 启动、真正操作蓝牙的辅助进程。 |
| [`service.py`](../../../src/growbridge/service.py) | `Bridge`：BLE 连接的唯一持有者。遥测、请求与应答、最初的控制命令和水泵计时都在这里。 |
| [`store.py`](../../../src/growbridge/store.py) | `Store`：最初的 SQLite 历史库，存样本和操作记录。每次写入都是一个事务，出错就回滚。 |
| [`reading_queue.py`](../../../src/growbridge/reading_queue.py) | `ReadingQueue`：在内存里按收到的次序等待的读数，`Store` 提交之后才移除。 |
| [`api.py`](../../../src/growbridge/api.py) | `create_app`：本机回环 HTTP API 和控制台。DiAGRI 模式下，工作台的路由也挂在这里。 |
| [`httperror.py`](../../../src/growbridge/httperror.py) | `CodedHTTPError`：根应用的拒绝，在原来的纯文本 `detail` 旁边带上代码、原因和参数。 |
| [`body_limit.py`](../../../src/growbridge/body_limit.py) | `BodyLimit`：请求体超过 `max_request_body_bytes` 时，在任何路由运行之前以 413 拒绝。 |
| [`dashboard.py`](../../../src/growbridge/dashboard.py)、[`web/`](../../../src/growbridge/web) | 控制台的浏览器会话，以及它的页面、脚本和样式表。`web/tokens.css` 是两个页面共用的设计变量。 |
| [`web/workbench.html`](../../../src/growbridge/web/workbench.html)、[`web/workbench/`](../../../src/growbridge/web/workbench) | DiAGRI 模式下 `/workbench` 提供的操作员控制台：纯 ES 模块，没有构建步骤，也没有 npm 包。`main.js` 负责启动，`router.js` 把 URL 的 hash 对应到页面，`api.js` 调用 `/wb`，`pages/` 里每个页面一个模块，`ui/` 是共用的控件，`i18n/` 放中英文文案，`denials.js` 给每个拒绝码配提示。脚本只从同源加载，写入文字只用 `textContent`。 |
| [`mcp_server.py`](../../../src/growbridge/mcp_server.py)、[`client.py`](../../../src/growbridge/client.py) | 走标准输入输出的 MCP 服务器，以及它访问守护进程所用的 HTTP 客户端。 |
| [`logging_setup.py`](../../../src/growbridge/logging_setup.py) | `configure_logging`：`growbridge serve` 唯一的日志设置，不让 HTTP 库把请求 URL 写进日志。 |

## DiAGRI 的其余部分：一个服务一个包

| 包 | 负责什么 |
| --- | --- |
| [`archive/`](../../../src/growbridge/archive) | 项目档案（`store.py` 里的 `Archive`）：只追加的记录、数据快照、导出、备份、存储空间不足时的降级。`readings.py` 按时间桶读取一个阶段的样本，供控制台画曲线；找数据缺口时只读取样本的时间。所有服务共用的东西也放在这里：`models.py`、`db.py`（`Database`）、`clock.py`（`Clock`）和 `ids.py`。 |
| [`workflow/`](../../../src/growbridge/workflow) | `WorkflowService`：研究轮次和阶段的状态、审批和历史。`tasks.py` 里的 `TaskBoard`：研究任务。`states.py`：各个状态枚举。`listing.py`：给控制台用的只读查询，比如项目摘要和等待选择的轮次。`design_checks.py`：只追加的记录，记下每个保存的方案、提交的运行单和每次批准是用哪个版本的规则手册检查的。`late_interventions.py`：别的程序占用工作流库期间留在内存里的内容，以及 `require_writable`：交回写入权之前先看一次锁。`stage_orders.py`：暂停、停止、接管或中止在等待之前留下的记录，进程被杀掉也不会忘。 |
| [`control/`](../../../src/growbridge/control) | `ControlService`：所有 BLE 写入的唯一关口。写入权在 `rights.py`，动作账本和写入主机登记在 `ledger.py`，通道映射和回读在 `device.py`。`late_ledger.py` 在账本被锁、磁盘满或文件损坏期间，把关泵和保护的记录放进备用账本；`late_facts.py` 规定哪些内容可以迟到，`late_space.py` 为它们预留 16 MB。`pump_off.py`：联锁、看门狗和操作员的关泵，不等任何记录。 |
| [`executor/`](../../../src/growbridge/executor) | `ExecutorEngine`：按已批准的运行单逐拍执行的确定性程序。规则求值在 `rules.py`，时钟是否可信和连接中断的处理在 `outage.py`。 |
| [`observer/`](../../../src/growbridge/observer) | `Observer`：告警规则和告警簿、通知发件箱和通知渠道、每日指标和日报、运行健康检查与心跳。 |
| [`planning/`](../../../src/growbridge/planning) | 各项检查，大多是纯函数：`design.py` 做实验设计检查，`validate.py` 做运行单校验。设计规则手册（`rulebook.toml`，由 `rulebook.lock.json` 固定）由 `rulebook.py` 加载，`rule_links.py` 给检查发现标上背后的规则。并非全都是纯函数：`evidence_validity.py` 还有几个包装函数，从项目档案里读出被引用的证据卡片。 |
| [`research/`](../../../src/growbridge/research) | 分析库：统计方法、确认性分析的关口、`HoldoutRegistry`、报告发布和代码沙箱。 |
| [`agents/`](../../../src/growbridge/agents) | 五个模型角色：提示词在 `roles.py`，工具注册表在 `tools.py`，工具处理函数在 `handlers*.py`，此外还有 Agent 循环、`Dispatcher`、`CallBudget`，以及 `llm.py` 里的模型客户端。 |
| [`compute/`](../../../src/growbridge/compute) | `ComputeService`：额度检查和作业跟踪。`ComputeBackend` 协议。`FirecrestBackend`，没有对 CSC 验证过。 |
| [`workbench/`](../../../src/growbridge/workbench) | 操作员使用的 HTTP 路由，都在 `/wb` 下：会话、阶段控制、人工写入和读取在 `api.py`，发起和掌控一轮研究在 `rounds.py`；控制台的读取路由（待办、项目、读数、测量、历史、安全配置）在 `reads.py`。`auth.py` 里是操作员凭据、会话和入口的判定。`rulebook.py` 只读地提供规则手册，供控制台解释规则。 |
| [`vocab/`](../../../src/growbridge/vocab) | 变量目录：所有变量名共用的一套受控词表。`catalog.py` 加载并检查 `catalog.toml`，`checks.py` 对照目录检查方案和测量，`proposals.py` 和 `desk.py` 是目录提议以及确认提议的目录台。 |
| [`literature/`](../../../src/growbridge/literature) | 文献 Agent 对外检索用的工具和它保存的东西：`openalex.py` 检索论文，`web_search.py` 做网页搜索，`fetch.py` 抓取公开网页，`text.py` 和 `isolated.py` 在子进程里提取文字，`store.py` 是按内容寻址的来源库，`quotes.py` 核对引文。`backends.py` 按设置把它们构造出来。 |
| [`guide/`](../../../src/growbridge/guide) | 引导式方案设置：固定的步骤和各步的检查、可供选择的选项、`store.py` 里只追加的设置记录、模型可以提出的一页草稿（`advisor.py`、`draft_prompt.py`、`draft_tool.py`）、作物表和 NCBI Taxonomy 查询，以及 `compose.py`：它组成方案，并用保存路由的同一套检查审核它。 |
| [`export/`](../../../src/growbridge/export) | 一键导出：把一轮或整个项目冻结的结果打成一个 zip，附中文或英文的 README，表格做成电子表格可以安全打开的形式。 |
| [`dataset/`](../../../src/growbridge/dataset) | 训练数据集导出：从一个冻结快照生成平面 CSV 表格和 Croissant 元数据，操作员用化名，动作触发里操作员写的自由文本备注被去掉。`command.py` 是 `export-dataset` 命令。 |
| [`calibration/`](../../../src/growbridge/calibration) | 量出来的帐篷灯光、排风和水泵：`store.py` 存只增不改的运行、步骤、水泵毫升数、结果和标记；`samples.py` 用自己的只读查询取一步所用的归档样本；`settle.py` 判断一步是否稳定，并算出各部分的测点；`convert.py` 只在相邻测点之间换算；`book.py` 判断结果是否过期，并给出其他代码可读的范围。目前还没有接到任何地方。 |
| [`sim/`](../../../src/growbridge/sim) | 模拟器和测试数据，测试和 `growbridge simulate` 都用它。 |

下面这些顶层模块把服务连在一起，或者放在服务旁边：

| 模块 | 负责什么 |
| --- | --- |
| [`ports.py`](../../../src/growbridge/ports.py) | 服务之间的契约：`ControlPort`、`StagePort`、`WriteTransport`、`SampleSource`、`RecordSink` 这几个协议，以及在它们之间传递的值，例如 `Actor`、`Denied`、`ActionRequest`、`StageEvent`。 |
| [`codes.py`](../../../src/growbridge/codes.py)、[`denial_codes.py`](../../../src/growbridge/denial_codes.py) | 服务器发给控制台的消息代码的登记表，以及拒绝原因和每个原因所带参数的登记表。 |
| [`outlets.py`](../../../src/growbridge/outlets.py) | 从原始样本读出插座的通断，以及受插座控制的灯是否通电。 |
| [`jsonsafe.py`](../../../src/growbridge/jsonsafe.py) | `json_safe`：把回答里的值变成可以安全写成 JSON 的唯一办法。 |
| [`runtime.py`](../../../src/growbridge/runtime.py) | `build_runtime` 为每个所有者建一个 SQLite 文件，并把各个服务装配起来。`Runtime.tick` 是每秒一次的主循环。`simulate_stage` 是模拟运行。 |
| [`start_pump_off.py`](../../../src/growbridge/start_pump_off.py) | `serve` 因数据库不能用而启动不了时发出的那一次关泵：只读控制账本，不改动它，也不构造控制服务。 |
| [`start_notice.py`](../../../src/growbridge/start_notice.py) | `serve` 因数据库或磁盘不能用而启动不了时，给每个渠道发的那一条通知。它在关泵之后运行，每次尝试都记在一个小文件里，因为待发列表的数据库可能正是坏掉的那个。 |
| [`runtime_agents.py`](../../../src/growbridge/runtime_agents.py) | 在运行时的服务之上构造各角色的工具和 `Dispatcher`。这里的代码不会被 `Runtime.tick` 调到。 |
| [`runtime_access.py`](../../../src/growbridge/runtime_access.py) | 多用户规则：温室锁和访问检查，只在 `multi_user` 打开时构造。 |
| [`runtime_alerts.py`](../../../src/growbridge/runtime_alerts.py)、[`runtime_waiting.py`](../../../src/growbridge/runtime_waiting.py) | 运行时针对阶段和研究任务发出的告警：阶段在等人处理，任务超过了期限。 |
| [`runtime_auto.py`](../../../src/growbridge/runtime_auto.py) | 每拍调用的 `auto_step`：`AutoResume` 在稳定一段时间后自行结束暂停，它还驱动自动浇水和边缘端关泵的记录。 |
| [`runtime_background.py`](../../../src/growbridge/runtime_background.py) | `Background`：要等远程服务或长时间读取的每拍步骤作为后台任务运行，同名的任务同一时间最多一个。`hold` 让失败的任务隔一段时间才再启动。 |
| [`runtime_backup.py`](../../../src/growbridge/runtime_backup.py) | `Backups`：按计划对各个数据库做在线备份。 |
| [`runtime_compute.py`](../../../src/growbridge/runtime_compute.py) | 根据设置和环境变量决定 `serve` 是否启动计算服务，以及它的输入检查。 |
| [`runtime_health.py`](../../../src/growbridge/runtime_health.py) | 运行健康检查看什么：每一项的上限和已经过去的时间。 |
| [`runtime_heartbeat.py`](../../../src/growbridge/runtime_heartbeat.py) | 两个外部心跳，要么都有要么都没有，从环境变量构造。 |
| [`runtime_ingest.py`](../../../src/growbridge/runtime_ingest.py) | `SampleIngest`：tick 的归档步骤。把新样本复制进项目档案，设备和阶段照抄收到时存下的；数据库被锁时下个 tick 再试。 |
| [`runtime_locks.py`](../../../src/growbridge/runtime_locks.py) | `LockedAlerts`：告警库写不进期间，告警、通知和发送结果留在内存里；能写后由它存入，并告诉运行健康检查已经等了多久（什么时候试写由 `observer/late_alerts.py` 决定）。`LockedLedger`：每个 tick 把控制账本被锁期间留下的记录写进账本，告诉运行健康检查账本已经多久写不进，锁满 60 秒发出 `database_locked`。账本因其他原因写不进时，它立刻发出 `ledger_unwritable`；备用账本读不出时发出 `spare_ledger`。`LockedRecords`：实验流程记录（严重）、AI 助手的记录或远程计算的记录（都是警告）被锁满 60 秒时发出 `database_locked`，放锁后关闭。 |
| [`runtime_mirror.py`](../../../src/growbridge/runtime_mirror.py) | `InterventionMirror`：把工作流的每次干预复制一份到项目档案。`ActionCopies`：tick 的 `actions` 步骤，补写档案缺少的动作记录，并发出告警 `action_archive`。 |
| [`runtime_refusals.py`](../../../src/growbridge/runtime_refusals.py) | 每拍里的执行步骤，以及一次写入反复被拒时发出的那一条告警。 |
| [`runtime_report.py`](../../../src/growbridge/runtime_report.py) | `daily_report`：作为 tick 的后台任务生成该补的日报，样本在线程里读取，每份日报和它的通知一起保存。 |
| [`irrigation_run.py`](../../../src/growbridge/irrigation_run.py) | `run_planned_irrigation`：一次计划浇水最多开一次水泵，并留下记录。人点"开始浇水"和自动浇水都走这里。 |
| [`auto_irrigation.py`](../../../src/growbridge/auto_irrigation.py) | `AutoIrrigation`：标为自动的计划浇水，在两个开关都打开时按时运行。 |
| [`edge_pump_off.py`](../../../src/growbridge/edge_pump_off.py) | `EdgePumpOffs`：边缘端自己发出的关泵指令会在阶段记录里改动什么。 |
| [`readiness.py`](../../../src/growbridge/readiness.py) | 自动动作需要的、不用读设备就能判断的设备条件，给自动恢复和自动浇水统一命名。 |
| [`replay_runtime.py`](../../../src/growbridge/replay_runtime.py)、[`trace_cli.py`](../../../src/growbridge/trace_cli.py) | 在数据副本上重放一次记录下来的模型运行，以及查看和重放运行记录的 `growbridge trace` 命令。 |

## 依赖规则

规则是：一个服务只导入 `ports.py` 里的协议和 `archive/models.py` 里的模型，不导入另一个服务的类。各个服务在 `runtime.py` 以及从它拆出去的 `runtime_*.py` 模块（例如 `runtime_agents.py`、`runtime_backup.py` 和 `runtime_access.py`）里创建，也由这些模块把协作对象交给每个服务。正因为这样，测试才能给工作流服务一个 `FakeControl`，或者给执行 Agent 一个 `FakeClock`，而不用启动其他任何东西。为什么要这样拆分，见[设计决策记录](Design-Decisions.md)。这条规则针对的是各个包，顶层模块不受它约束。`irrigation_run.py`、`auto_irrigation.py`、`edge_pump_off.py` 和 `readiness.py` 跟 `runtime_auto.py` 一样站在装配这一侧，直接导入它们要操作的那些服务的类。各个包在不少地方偏离了这条规则，每个包的例外下面全部列出。

```mermaid
flowchart TD
    cli["cli.py<br/>growbridge 命令"]
    runtime["runtime.py 与 runtime_*.py<br/>装配与每秒循环"]
    subgraph services["DiAGRI 的各个服务"]
        workflow["workflow/"]
        control["control/"]
        executor["executor/"]
        observer["observer/"]
        agents["agents/"]
        workbench["workbench/"]
        archive["archive/"]
        compute["compute/"]
    end
    libs["planning/ 与 research/<br/>检查与分析"]
    contracts["ports.py 与 archive/models.py<br/>协议与共享模型"]
    bridge["service.py 与 store.py<br/>桥接层"]
    cli --> runtime
    runtime --> services
    runtime --> libs
    services --> contracts
    libs --> contracts
    workflow -.-> control
    workflow -.-> observer
    workflow -.-> libs
    workflow -.-> bridge
    observer -.-> control
    observer -.-> archive
    observer -.-> workflow
    observer -.-> libs
    executor -.-> observer
    control -.-> bridge
    control -.-> libs
    archive -.-> bridge
    archive -.-> agents
    libs -.-> archive
    libs -.-> agents
    agents -.-> workflow
    agents -.-> observer
    agents -.-> archive
    agents -.-> compute
    agents -.-> libs
    workbench -.-> workflow
    workbench -.-> observer
    workbench -.-> archive
    workbench -.-> compute
    workbench -.-> control
    workbench -.-> agents
    workbench -.-> libs
```

实线是规则允许的导入，虚线是下面列出的例外；一条虚线代表从一个包到另一个包的全部例外。指向 `archive/` 的虚线指的是它除契约和公共基础设施以外的模块，例如 `store.py` 和其中的 `Archive`。图里没有画 `sim/` 和 `calibration/`；没有画 `vocab/`、`literature/`、`guide/`、`export/` 和 `dataset/`，它们的例外只在下表里；也没有画 `workbench/` 导入的顶层模块 `irrigation_run.py` 和 `jsonsafe.py`。`research/stats.py` 导入 `planning/treatment.py` 没有单独的虚线，因为这两个包在同一个框里。

除了这两个契约模块，每个包还可以导入公共的基础设施：`archive/clock.py`、`archive/db.py`、`archive/ids.py`、`workflow/states.py`（它不导入包里的任何其他模块）、`config.py`、`outlets.py`（从原始样本读出插座的通断和灯是否通电；它不从 `growbridge` 导入任何东西），以及 `codes.py` 和 `denial_codes.py`（消息代码：`ports.py` 导入 `codes.py`，`codes.py` 又导入 `denial_codes.py`）。导入 `growbridge` 包本身（取它的 `__version__` 或它所在的文件夹）也是允许的。

在上面"DiAGRI 的其余部分"列出的包里，只有 `compute/`、`vocab/` 和 `calibration/` 完全符合规则：`vocab/` 只导入 `ports.py` 以及项目档案的 `models.py`、`ids.py`、`clock.py` 和 `db.py`，`calibration/` 只导入档案的这四个模块和 `outlets.py`。其余的包在下面这些地方有例外。[`tests/docs/test_code_structure_imports.py`](../../../tests/docs/test_code_structure_imports.py) 拿这张表和代码对照：对每个包，它那几行在"导入了什么"一栏里点名的包和顶层模块，必须恰好就是它的导入在规则之外用到的那些，两种语言都查。它也检查上面几张表是否列出了每个包和每个顶层模块。

| 位置 | 导入了什么 | 为什么 |
| --- | --- | --- |
| [`workflow/service.py`](../../../src/growbridge/workflow/service.py) | `planning/` 里的检查（`evidence_validity.py`、`measurement_tasks.py`、`treatment.py`、`validate.py`、`writes.py`），以及 `vocab/` 里的变量目录和 `check_protocol`、`taxon_problems`、`CatalogDesk`、`CatalogProposals` | 运行单提交、批准和启动时，工作流服务都要跑这些规划检查；新方案的变量和作物要对照变量目录核对；这些检查读的目录（连同已确认的提议）也由工作流服务构造。 |
| [`workflow/design_checks.py`](../../../src/growbridge/workflow/design_checks.py) | `planning/design.py` 里的 `check_experimental_design`，`planning/rule_links.py` 里的 `with_rules`，`planning/rulebook.py` 里的 `Rulebook` 和 `packaged_rulebook` | 设计检查的记录会重跑设计检查，把发现连同它所记的规则手册版本里的规则一起存下来。 |
| [`workflow/device_test.py`](../../../src/growbridge/workflow/device_test.py) | `service.py` 里的 `BridgeError`；`control/refusals.py` 里的 `refusals` 和 `control/device.py` 里的 `changed_nothing` | 设备测试给通道拍快照时如果连接断了，桥接层的错误会变成控制包的 `no_live_link` 拒绝，什么也不写。`changed_nothing` 判断测试写入是否肯定没有改动设备。 |
| [`workflow/hand_control.py`](../../../src/growbridge/workflow/hand_control.py) | `control/outlet_roles.py` 里的 `switchable`，`control/rights.py` 里的 `not_switchable` | 手动开关时，哪些插座可以开关由控制包回答，其余的用控制包的拒绝。 |
| [`workflow/access.py`](../../../src/growbridge/workflow/access.py)、[`workflow/naming.py`](../../../src/growbridge/workflow/naming.py) | `observer/alerts.py` 里的 `Alert`；`research/notes.py` 里的 `TEXT_LANGUAGE` | 访问规则决定操作员能看到哪些告警。名称在缺少所需语言时退回纯文本字段所用的语言。 |
| [`observer/service.py`](../../../src/growbridge/observer/service.py) | `control/service.py` 里的 `ControlService`，`archive/store.py` 里的 `Archive` | `build_observer` 接收真实的控制服务和项目档案，把控制服务的读数交给观察者，把它的安全配置、灯所在的插座和项目档案交给观察者的各个监视器。 |
| [`observer/frozen_watch.py`](../../../src/growbridge/observer/frozen_watch.py)、[`observer/light_watch.py`](../../../src/growbridge/observer/light_watch.py)、[`observer/stage_checks.py`](../../../src/growbridge/observer/stage_checks.py) | `archive/store.py` 里的 `Archive`；`stage_checks.py` 还导入 `archive/snapshot.py` 里的 `outside_window`，以及 `planning/` 里的 `manual_tasks` 和 `window.py` | 这些监视器直接操作项目档案：冻结时段和传感器历史、灯光历史、任务记录和测量。阶段检查复用规划包的任务时间表和数据时间窗。 |
| [`observer/episodes.py`](../../../src/growbridge/observer/episodes.py) | `workflow/store.py` 里的 `FINISHED_STATES`；`archive/` 里的 `readings.py` 和 `until_stopped` | 已结束阶段的片段在阶段结束时结束。数据缺口由样本的时间算出，在线程里读取，调用方不在了就停下。 |
| [`observer/report.py`](../../../src/growbridge/observer/report.py) | `control/device.py` 里的 `changed_nothing` | 日报标出没有改变设备的保护写入，用的是控制包自己的判断。 |
| [`executor/watchdog.py`](../../../src/growbridge/executor/watchdog.py) | `observer/alerts.py` 里的 `AlertHook` 和 `Severity` | 意外开泵的看门狗通过运行时设置的钩子发出告警，钩子和严重程度用观察者的类型标注。 |
| [`planning/evidence_validity.py`](../../../src/growbridge/planning/evidence_validity.py) | `archive/store.py` 里的 `Archive`，以及 `archive/evidence_book.py`、`evidence_ledger.py` 和 `evidence_status.py` | 这个模块除了纯函数检查，还有几个包装函数，从项目档案里读出被引用的证据卡片、它们的状态和来源。 |
| `planning/`（`evidence_validity.py`、`measurement_tasks.py`、`requirements.py`、`treatment.py`、`validate.py`） | `vocab/` 里的 `Catalog`，以及 `packaged_catalog` 和 `Variable` | 这些检查要在变量目录里查变量。 |
| [`research/round_cards.py`](../../../src/growbridge/research/round_cards.py) | `agents/memory_rounds.py` 里的 `load_report` 和 `report_snapshots`，`agents/memory_sources.py` 里的 `MemorySources`，`archive/evidence_ledger.py` 里的 `EvidenceOrigin`，以及 `vocab/` 里的 `Catalog` 和 `checked_card` | 把已交付轮次的报告转成证据卡片时，通过 Agent 的轮次记忆函数读出报告和它依据的快照，再对照变量目录检查这张卡片。 |
| [`research/stats.py`](../../../src/growbridge/research/stats.py)、[`research/holdout.py`](../../../src/growbridge/research/holdout.py) | `planning/treatment.py` 里的 `unit_of`（在 `stats.py` 里）；`vocab/` 里的 `Catalog` 和 `packaged_catalog` | 统计用规划包的函数找出一个测量位置属于哪个分配。两个模块都要在变量目录里查变量。 |
| [`control/service.py`](../../../src/growbridge/control/service.py)、[`control/device.py`](../../../src/growbridge/control/device.py)、[`control/pump_guard.py`](../../../src/growbridge/control/pump_guard.py) | `service.py` 里的 `Bridge`、`BridgeError`（`pump_guard.py` 只导入 `Bridge`） | 控制服务包在桥接层外面；水泵守护通过它给边缘端布置关泵指令。 |
| [`control/refusals.py`](../../../src/growbridge/control/refusals.py) | [`planning/validate.py`](../../../src/growbridge/planning/validate.py) 里的 `protection_sensor_findings` | 批准安全配置时，直接复用运行单检查里核对每条保护规则传感器和单位的那一项，不另外保留一份副本。 |
| [`archive/source.py`](../../../src/growbridge/archive/source.py) | `store.py` 里的 `Store` | 这是把桥接层的样本历史读进项目档案的适配器。 |
| [`archive/datacopy.py`](../../../src/growbridge/archive/datacopy.py) | `agents/trace.py` 里的 `TRACE_DIR`，`literature/store.py` 里的 `SOURCES_DIR` | 复制数据目录时不复制模型运行记录（trace）和共用的文献来源库，这两个目录名取自各自所属的包。 |
| [`archive/snapshot.py`](../../../src/growbridge/archive/snapshot.py) | `vocab/` 里的 `Catalog` 和 `packaged_catalog` | 冻结的快照会记下其中各变量在目录里的条目。 |
| `agents/handlers_*.py` | `planning/` 和 `research/` 里的函数与结果类型；`archive/snapshot.py` 和 `archive/evidence_relations.py`；`compute/refusals.py`；`observer/stage_checks.py` 里的两种告警类型，以及 `observer/episodes.py`；`literature/` 和 `vocab/` | 工具处理函数直接调用这些检查、分析库、文献检索和变量目录。监察 Agent 的发现用的是阶段检查的告警类型。 |
| [`agents/context.py`](../../../src/growbridge/agents/context.py)、`agents/memory*.py`、[`agents/evidence_query.py`](../../../src/growbridge/agents/evidence_query.py)、`agents/literature_*.py` | `workflow/` 里的 `TaskBoard`、`listing.py`、`naming.py` 和 `denials.py`；`planning/` 里的 `allocated` 和 `protocol_variables`；`observer/` 里的 `episodes.py`；`archive/` 里的 `Archive` 和各个证据模块；`research/notes.py` 里的 `TEXT_LANGUAGE`；`literature/quotes.py`、`literature/store.py` 和 `vocab/` | 角色的上下文和记忆由任务看板、项目列表、观察者的片段和已结束的轮次拼成。证据查询从项目档案里读出卡片及其状态。文献 Agent 的卡片要对照存档的来源原文和变量目录检查，文献任务结束时的摘要从项目档案生成。 |
| [`agents/dispatch.py`](../../../src/growbridge/agents/dispatch.py) | `workflow/tasks.py` 里的 `TaskBoard`，`archive/store.py` 里的 `Archive`，`archive/datacopy.py` 里的 `copy_data_dir`，`research/notes.py` 里的 `TEXT_LANGUAGE` | 调度器的任务看板参数和项目档案参数用这两个类做类型标注。运行记录的设置要求时，它在模型运行前把数据目录复制到这次运行的记录旁边。 |
| [`workbench/api.py`](../../../src/growbridge/workbench/api.py)、[`workbench/rounds.py`](../../../src/growbridge/workbench/rounds.py)、[`workbench/reads.py`](../../../src/growbridge/workbench/reads.py) 和 `workbench/` 里的大多数其他模块 | `workflow/` 里的 `workflow/service.py`（`WorkflowService`）、`tasks.py`（`TaskBoard`）、`workflow/store.py`、`access.py`、`locks.py`、`device_test.py`、`hand_control.py`、`permissions.py`（`require_operator`）、`listing.py`、`naming.py`、`design_checks.py` 和各个拒绝模块。`archive/` 里的 `archive/store.py`（`Archive`）、`readings.py` 和各个证据模块。`observer/` 里的 `alerts.py`（`AlertBook`）和 `device_notes.py`；`compute/service.py`（`ComputeService`）；`agents/` 里的 `conversation.py` 和 `budget.py`；`control/` 里的 `outlet_roles.py` | 工作台拿到的是真实的服务对象，类型标注里直接写了它们的类。`rounds.py` 用自己定义的协议给调用预算标类型，但导入了这个协议返回的 `BudgetUsage`。 |
| 同样这些 `workbench/` 模块 | `planning/` 里的 `design.py`、`evidence_validity.py`、`manual_tasks.py`、`measurement_tasks.py`、`rule_links.py`。`research/` 里的 `analysis.py`、`holdout.py`、`notes.py`、`preregistration.py`、`round_cards.py`。`guide/`、`export/`、`literature/store.py` 和 `vocab/`。顶层的 `irrigation_run.py` 和 `jsonsafe.py` | 路由直接调用这些检查和库：引导设置的路由用 `guide/`，导出路由和控制台的导出状态用 `export/`，证据和变量目录的路由用 `literature/` 和 `vocab/`。人点"开始浇水"走 `irrigation_run.py`，和自动浇水是同一条路径；`jsonsafe.py` 让回答可以安全地写成 JSON。规则解释和设计检查的结果通过 `rule_links.py` 带上规则。 |
| [`literature/backends.py`](../../../src/growbridge/literature/backends.py)、[`literature/web_search.py`](../../../src/growbridge/literature/web_search.py) | `agents/dispatch.py` 里的 `role_price`，`agents/llm.py` 里的 `TokenPrice` | 网页搜索本身是一次模型调用，和文献 Agent 自己的调用按同样的价格计费。 |
| [`guide/advisor.py`](../../../src/growbridge/guide/advisor.py)、[`guide/services.py`](../../../src/growbridge/guide/services.py) | `agents/budget.py` 里的 `CallBudget` 和 `PatientBudget`，`agents/dispatch.py` 里的 `role_price`，`agents/llm.py` 里的 `ModelClient` | 引导设置唯一的那次模型调用在调度器之外进行，但和各个角色共用同一个调用预算和同一个模型客户端。 |
| [`guide/compose.py`](../../../src/growbridge/guide/compose.py)、[`guide/steps.py`](../../../src/growbridge/guide/steps.py) 和 `guide/` 里的其他模块 | `workbench/rounds.py` 里的 `checked_protocol`（在 `compose.py` 里）；`planning/design.py` 里的 `check_experimental_design`、`randomize_series`、`randomize_tents` 和 `estimate_sample_size`；`vocab/` 里的 `Catalog`、`check_protocol`、`taxon_problems` 和 `proposal_problems` | 设置完成后的方案用保存方案的路由所用的同一套检查审核，所以审核结果和保存时永远一致。各个步骤按变量目录提供和检查变量，草稿用设计函数做随机化。 |
| [`export/bundle.py`](../../../src/growbridge/export/bundle.py)、[`export/readiness.py`](../../../src/growbridge/export/readiness.py)、[`export/service.py`](../../../src/growbridge/export/service.py) | `archive/store.py` 里的 `Archive` 和 `archive/snapshot.py`；`workflow/` 里的 `WorkflowService`、`WorkflowStore`、`project_detail` 和 `denials`；`research/` 里的 `ConfirmatoryRunner` 和 `HoldoutRegistry`；`workbench/rounds.py` 里的 `_report_artifact` 和 `_report_path`；`dataset/` 里的表格、Croissant 元数据和化名 | 一轮的 zip 里有它冻结的快照、分析运行、发布的报告和训练数据集，所以导出到各自的所有者那里去读；报告用轮次路由自己的辅助函数找到，拒绝时用工作流的拒绝。 |
| [`export/readme.py`](../../../src/growbridge/export/readme.py)、[`export/spreadsheet.py`](../../../src/growbridge/export/spreadsheet.py) | `dataset/schema.py` 里的 `TABLES`、`Table` 和 `table` | README 说明每一列，电子表格副本给每一列定格式，依据的都是数据集自己的表结构。 |
| [`dataset/command.py`](../../../src/growbridge/dataset/command.py)、[`dataset/source.py`](../../../src/growbridge/dataset/source.py) 和 `dataset/` 里的其他模块 | `archive/store.py` 里的 `Archive` 和 `archive/snapshot.py`；`workflow/store.py` 里的 `WorkflowStore` 和 `workflow/naming.py` 里的 `stage_place`；`research/holdout.py` 里的 `HoldoutRegistry` 和 `Holdout`；`planning/treatment.py` 里的 `unit_of`；`vocab/` 里的 `Catalog`、`merged_catalog`、`read_confirmed_entries` 和 `context_prefixes` | 命令从数据目录里找出快照、它的各个阶段和留出的结果。各行用规划函数确定每次测量属于哪个分配，用连同已确认提议的变量目录给出每个变量的条目。每个阶段的序号和名字由工作流自己的命名函数给出，所以数据集和控制台对同一阶段的叫法一致。 |
| `sim/`（[`control.py`](../../../src/growbridge/sim/control.py)、[`compute.py`](../../../src/growbridge/sim/compute.py)、[`llm.py`](../../../src/growbridge/sim/llm.py)、[`device.py`](../../../src/growbridge/sim/device.py)） | `control/snapshots.py` 里的 `snapshot_digest`，`compute/backend.py` 里后端的作业类型和错误类型，`agents/llm.py` 里的 `ModelReply` 和 `ToolCall`；`protocol.py` 里的 `encode` 和 `transport.py` 里的 `NoEdgeGuard` | 这些模拟器分别替代控制服务、计算后端、模型客户端和 BLE 连接。它们沿用真实代码的摘要、类型和 GGS 帧格式，所以返回的东西和真实代码的形式一样。 |

在各个包里，只有 `control/` 和 `workflow/device_test.py` 从桥接层的 `service.py` 导入，只有 `archive/source.py` 导入它的 `store.py`，只有 `sim/device.py` 导入 `protocol.py` 和 `transport.py`。

另外，工具处理函数是通过 [`agents/handlers_common.py`](../../../src/growbridge/agents/handlers_common.py) 里的 `Deps` 拿到真实服务的，而 `Deps` 的字段类型都是 `Any`。所以只看导入语句，看不全它们用到了什么。想自己核对某个包，可以这样查：

```sh
grep -rnE '^[[:space:]]*(from|import) +growbridge\.' src/growbridge/executor
```

## 扩展点

每一项都给出要改的文件、要满足的契约和要补的测试。测试要遵守[开发环境、测试与 CI](Development-Setup-Testing-and-CI.md)里“不联网”的规则。

### 新增通知渠道

- **文件。** [`observer/channels.py`](../../../src/growbridge/observer/channels.py)。
- **契约。** `NotifyChannel` 协议：`async def send(self, text: str) -> Outcome`。返回值是 `accepted`、`unknown`（请求可能已经送达）或 `failed`（肯定没有送达）。密钥和服务地址只能来自环境变量。
- **装配。** `runtime.py` 里的 `default_channels` 按名称返回可用的渠道。发件箱把这个名称和每条通知存在一起，没有被接受的通知会重试。
- **测试。** 照 [`tests/observer/test_observer_channels.py`](../../../tests/observer/test_observer_channels.py) 的写法：用 `httpx.MockTransport` 模拟每一种响应和网络错误，并断言各自对应的结果。

目前没有任何渠道对接过真实服务，见[状态与已知限制](Status-and-Known-Limitations.md)。

### 新增计算后端

- **文件。** 契约在 [`compute/backend.py`](../../../src/growbridge/compute/backend.py)。新的适配器放在 [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) 旁边。
- **契约。** `ComputeBackend` 协议：`submit`、`find_by_name`、`status`、`fetch`、`cleanup_by_name`、`cancel` 和 `balance`。`submit` 收到的作业名是 `gb-<attempt_id>`，`find_by_name` 必须能凭这个名字把作业找回来。这样回执丢失时可以对账，而不是重新提交。`fetch` 和 `cleanup_by_name` 收到的也是作业名，不是作业编号：作业不再被列出时它们也必须能用，清理时发现已经没有东西可删也算成功。`status` 收到作业编号；列表读到了、但里面没有这个作业时，必须抛 `JobNotListed`，换成别的错误，这次尝试就会显示为调用失败（`backend_error`），而不是作业不在列表里（`outcome_unknown`）。作业肯定没被接受时抛 `SubmitRejected`，结果不确定时抛 `BackendError`。
- **装配。** `build_runtime` 有 `compute_backend`、`compute_templates` 和 `compute_members` 三个参数。只有计算服务配置齐全时，`serve` 才通过 [`runtime_compute.py`](../../../src/growbridge/runtime_compute.py) 里的 `compute_options` 传入它们，并装上输入检查，对模型指定的每个输入做范围检查。新增后端就在那里选择。
- **测试。** [`tests/compute/`](../../../tests/compute) 用 `FakeBackend` 驱动 `ComputeService`。适配器自身的拒绝逻辑，照 [`tests/compute/test_compute_firecrest.py`](../../../tests/compute/test_compute_firecrest.py) 的方式测。

`FirecrestBackend` 接受可注入的客户端，所以所有测试都不需要 `pyfirecrest`。它不报告用量和余额（接口没有）：服务按预留全额给作业计账，余额由操作员录入。

### 给模型角色新增工具

- **文件。** 把工具名加进 [`agents/tools.py`](../../../src/growbridge/agents/tools.py) 的 `ROLE_TOOLS`，再到该角色的处理函数模块里构造 `Tool`，例如 [`agents/handlers_researcher.py`](../../../src/growbridge/agents/handlers_researcher.py)。两边的清单不一致时，`build_role_tools` 会报错。
- **契约。** 输入模型继承 `ToolInput`。它不接受未知字段，所以 `role`、`approved` 这类字段过不了校验。处理函数以 `actor_for(role)` 的身份行事，绝不从输入里取身份。`writes`、`sandbox`、`reads_web` 要如实填写：Agent 循环在读过网页之后，会把写入类工具和沙箱工具藏起来。
- **规则一：不给控制权。** 工具不能审批、启动、暂停、恢复或停止阶段，也不能写设备。`CONTROL_TOOLS` 里的名字永远到不了模型角色手里，新工具也不能换个名字提供同样的能力。
- **规则二：每个 ID 都要限定范围。** 模型给出的 ID 只是它的说法，不是事实。先取调用方的 `task_id` 并解析出任务，再确认快照、轮次或阶段属于这个任务所在的项目，然后才能读取或创建任何东西。`own_task`、`scoped_snapshot` 和 `require_round` 就是做这件事的，不符合时以 `Denied("scope")` 拒绝。
- **测试。** [`tests/agents/test_agents_tools.py`](../../../tests/agents/test_agents_tools.py) 和 [`tests/dispatch/test_dispatch_toolsets.py`](../../../tests/dispatch/test_dispatch_toolsets.py) 里的注册表测试；该角色的 `tests/dispatch/test_dispatch_*.py` 里补一个行为测试；再照 [`tests/dispatch/test_dispatch_snapshot_scope.py`](../../../tests/dispatch/test_dispatch_snapshot_scope.py) 补范围测试：别的项目的 ID、不存在的 ID、别的角色的任务。

### 新的反馈规则或保护规则形式

- **文件。** 模型 `FeedbackRule`、`ProtectionRule`、`Condition`、`RuleAction` 在 [`archive/models.py`](../../../src/growbridge/archive/models.py)。求值在 [`executor/rules.py`](../../../src/growbridge/executor/rules.py)。送审前的检查在 [`planning/validate.py`](../../../src/growbridge/planning/validate.py)。
- **契约。** `evaluate_feedback` 和 `evaluate_protection` 是纯函数：输入规则、一条读数、上一次的 `RuleState` 和 `now_mono`，输出一个 `Decision`。持续时间只按单调时间戳计算。读数只有通过 `valid_reading` 才能驱动规则；否则规则不产生动作，计时重新开始，而 `on_missing` 为 `pause` 的反馈规则会要求暂停。`validate_run_sheet` 返回若干 `Finding`，其中只要有阻断项，运行单就不能送审。
- **还要检查。** 保护规则的写入权里列的是已批准规则的确切档位，`control/rights.py` 的 `check_scope` 会拒绝其他任何取值。如果 `safety_conflicts` 发现某条保护规则作用的通道在运行单里不是主机控制，工作流服务会以 `safety_conflict` 拒绝启动阶段。新的动作形式要同时过这两关。
- **测试。** 求值放在 [`tests/rules/`](../../../tests/rules)，校验放在 [`tests/planning/test_planning_validate.py`](../../../tests/planning/test_planning_validate.py)，每一拍的行为放在 [`tests/executor/`](../../../tests/executor)。如果新的形式需要样例，扩充 `sim/fixtures.py` 里的 `humidity_rule` 和 `make_safety`。

### 其他平台的沙箱

- **文件。** [`research/sandbox.py`](../../../src/growbridge/research/sandbox.py)，限额和输出捕获在 [`research/sandbox_limits.py`](../../../src/growbridge/research/sandbox_limits.py) 里。
- **契约。** `Sandbox` 协议：`run(script, snapshot_dir, out_dir, timeout) -> SandboxResult`。子进程不能联网，对快照只读，只能写 `out_dir`，环境变量是空的，也没有标准输入。脚本启动之前，`Limits` 在子进程里限定它的 CPU 时间、它写的任何一个文件的大小（64 MiB）和打开的文件数（256），软限和硬限相同，只有 CPU 时间的硬限比软限多一秒。CPU 时间默认是超时时间乘以 CPU 个数，因为数值计算库的线程会同时在每个核上消耗 CPU 时间。子进程留在服务器的进程组里，所以 Ctrl-C 和服务管理器都能管到它。`SandboxResult.stopped_by` 写明是哪个限额停下了这次运行：`timeout`、`memory` 或 `cpu`；脚本自己结束时为空。退出码保持原样，stderr 末尾加一行 `[sandbox] stopped: …` 说明。`ConfirmatoryRunner` 把它记进 `AnalysisRun.stopped_by`。两个后端都通过 `execute_captured` 运行脚本，每个输出流最多保留 1 MiB（开头和结尾），运行结束后再把脚本留在 `out_dir` 里的链接和特殊文件全部删掉，并在 stderr 里注明。`run` 返回时 `out_dir` 已经不会再变：在 macOS 上脚本不能启动其他进程，在 Linux 上 `run` 会等到沙箱的 PID 命名空间结束。如果无法确认这一点，它会删除 `out_dir`，过程中不跟随任何链接（删除失败时，剩下的内容以 `<out_dir>.unsafe` 的名字锁住，权限为 000），并抛出 `UnsafeOutput`，运行器把这次运行记为失败。
- **装配。** 同一文件里的 `make_sandbox` 选择后端；`runtime.py` 里的 `make_runtime_sandbox` 带着运行时的禁读列表调用它。没有可用后端，或者后端的启动检查没通过时，返回 `RefusingSandbox`，也就是什么都不运行：它的 `sandbox_unavailable` 拒绝让 `ConfirmatoryRunner` 把这次机会放回去，而不是记成一次失败的运行。这个兜底要保留。
- **测试。** [`tests/research/test_research_sandbox.py`](../../../tests/research/test_research_sandbox.py) 里的 macOS 测试和 [`tests/research/test_research_sandbox_linux.py`](../../../tests/research/test_research_sandbox_linux.py) 和 [`tests/research/test_research_sandbox_limits_linux.py`](../../../tests/research/test_research_sandbox_limits_linux.py) 里的 Linux 测试，就是新后端必须复现的行为，只是跳过条件要换成它自己的：不能联网、不能写到 `out_dir` 之外、拿不到父进程的凭据、超时后脚本被终止，以及限额停下脚本并在 `stopped_by` 里写明自己。[`tests/research/test_research_analysis.py`](../../../tests/research/test_research_analysis.py) 最后几个测试说明：Python 在里面起不来的后端在启动时就被拒绝，确证分析的那次机会不会被用掉。

现在有两个后端：macOS 上的 `SeatbeltSandbox` 和 Linux 上的 `BubblewrapSandbox`。macOS 的配置默认全部拒绝：脚本只能启动解释器自己的可执行文件，所以不能派生进程、不能联网、不能使用系统服务和共享内存；它只能读取 Python 需要的系统路径、解释器的安装目录、快照、脚本所在目录和 `out_dir`。一个小的引导程序先设好限额，再把自己替换成脚本。这个后端用之前，要有一个探测脚本在同样的配置和引导程序下启动并写入它的输出目录，每个进程对每个解释器和禁读列表做一次；做不到时分析脚本会被拒绝，日志里写明原因。macOS 不对它强制内存上限，所以父进程在它的物理内存占用超过 4 GiB 时，或者读不到仍在运行的脚本的内存占用时，停下这次运行。Linux 后端需要 `/usr/bin/bwrap`、`/usr/bin/prlimit` 和 `/usr/bin/systemd-run`；`prlimit` 在 bwrap 启动之前设好地址空间和上面的限额。每个脚本都在一个临时的用户 scope 里运行，它的 cgroup 限制内存（4 GiB，不用交换区）和进程加线程数（256）；内核在内存上限处杀掉的运行，`stopped_by` 为 `memory`。每个进程先用一个探测脚本证明自己确实隔离，并且 cgroup 正好在两个上限处拦住探测脚本，而不只是在某处拦住它；做不到时分析脚本会被拒绝，日志里写明原因。解释器所在的安装目录以只读方式挂载；通往解释器的路上若有符号链接不在任何挂载里，会在沙箱里照原样重建。例如 uv 虚拟环境的 `.python/cpython-3.12-<platform>` 指向带完整版本号的目录。没有这个链接，虚拟环境的 `python` 在沙箱里根本启动不了，探测也就会拒绝这个后端。

### 新的阶段事件

- **文件。** [`ports.py`](../../../src/growbridge/ports.py) 的 `StageEventKind`，以及 [`workflow/service.py`](../../../src/growbridge/workflow/service.py) 的 `_plan_event`：事件对阶段做什么。
- **契约。** 别的程序占用工作流库期间，`report` 会报错。上报方如果会再次看到原因（执行 Agent 每个 tick 都看），不用另外处理：它会再报。上报方只说一次的事件，必须加进 [`workflow/late_interventions.py`](../../../src/growbridge/workflow/late_interventions.py) 的 `said_once`。这样它会留在内存里等待，`report` 照常返回。不加的话，锁来得不巧，这个事件就永远丢了。
- **交接。** 先交回写入权、再记到工作流库的代码，要在交接的前一刻调用 `require_writable`；交接时等待过、之后还要授权的，授权前再调用一次。操作员的停写命令，保存之前有等待的，还要用 `StageOrders.given`（[`workflow/stage_orders.py`](../../../src/growbridge/workflow/stage_orders.py)）从检查之后一直包到保存：否则进程在等待中被杀掉，命令就丢了，阶段会自己恢复。
- **测试。** [`tests/workflow/test_workflow_locked.py`](../../../tests/workflow/test_workflow_locked.py) 覆盖这两类事件和各处交接。

### 新增控制台页面

- **文件。** 在 [`web/workbench/`](../../../src/growbridge/web/workbench) 下加 `pages/<name>.js`，并在 `router.js` 的 `FLAT` 或 `WITH_ID` 里加一条路由；`main.js` 在页面第一次被访问时才加载它。页面用 `ui/dom.js` 里的函数建元素，文字只用 `textContent` 写入。不要用 `innerHTML`：`tests/web/` 里的测试发现控制台脚本用了它就会失败。
- **文案。** 每条文案都要用中英两种语言加进 `i18n/` 里对应的目录文件，例如阶段页用 `stages.zh.js` 和 `stages.en.js`，管理页用 `admin.zh.js` 和 `admin.en.js`。`zh.js` 和 `en.js` 把这些文件合并起来，并存放没有单独文件的文案；新建的目录文件要在这两个文件里都导入。有测试要求两种语言的键完全一致。新的拒绝码要在 `denials.js` 里写上中英两条提示。
- **写入。** 会写入的页面都走 `api.js`：它带上服务器要求的请求头，并在收到 `reauth_required` 时只请求一次重新输入密码。控制类操作成功后重新读取对象，不要凭猜测更新屏幕。
- **测试。** 能脱离浏览器测试的逻辑单独放进一个模块，在 `tests/web/` 里用 `node --test` 测。

### 新的 BLE 传输

- **文件。** [`transport.py`](../../../src/growbridge/transport.py)。
- **契约。** `ports.py` 里的 `WriteTransport` 协议：属性 `connected`，方法 `connect(callback)`、`send(command)`、`close()` 和 `halt()`。只有确认旧的写入通路再也写不了，`halt` 才返回 `True`。超时或出错都返回 `False`。`halt` 之后，`send` 必须拒绝。
- **装配。** `make_transport` 按平台选择具体的类。`Bridge` 和 `build_runtime` 接受任意的 `transport_factory`，测试就是这样把 `SimulatedTransport` 传进去的。
- **测试。** 照 [`tests/transport/test_transport_bleak_halt.py`](../../../tests/transport/test_transport_bleak_halt.py) 来写：`halt` 无法确认的每一种情况各一个测试，再加一个 `halt` 之后调用 `send` 的测试。

写入权交接时，控制服务依赖 `halt` 的结果。为什么超时不能算确认，见[控制与安全模型](Control-and-Safety-Model.md)。

## 运行中的守护进程还没有接上的部分

下面几块都有代码和测试，但 `growbridge serve` 没有把它们接起来。每一块都是贡献者可以着手的地方。

1. **研究目标的网页或命令。** 入口已经有了，是 [`workbench/rounds.py`](../../../src/growbridge/workbench/rounds.py) 里的工作台路由。它们调用 `WorkflowService` 的 `create_project`、`save_protocol`、`create_round`，调用 `CallBudget.set`，并用 `TaskBoard.create` 建立第一个编排任务。这些路由和只读路由之上是 `/workbench` 的操作员控制台，没有 CLI 命令；还有少数几类读取没有路由，[运行一轮研究](Run-a-Research-Round.md)里列了出来。新路由加在 `rounds.py` 或 `api.py` 里，挂在工作台的 `operator` 或 `fresh` 依赖后面。它在 [`tests/workbench/`](../../../tests/workbench/) 里的测试要证明：角色令牌、没有会话、别处来的 Origin、另一个入口的会话，都会被拒绝。
2. **计算后端。** 见上文：`serve` 没有传 `compute_backend`。
3. **心跳端点。** `build_runtime` 的 `heartbeats` 参数接受一对 `Heartbeat` 对象。`serve` 在 [`runtime_heartbeat.py`](../../../src/growbridge/runtime_heartbeat.py) 里根据 `GROWBRIDGE_HEARTBEAT_HOST_URL` 和 `GROWBRIDGE_HEARTBEAT_RUN_URL` 构造它们：两个都设或者都不设。想换一个监控服务，就在那里构造一对新的 `Heartbeat`。
4. **别的文献来源。** 文献 Agent 的后端在 [`literature/backends.py`](../../../src/growbridge/literature/backends.py) 里构建（`build_backends`：OpenAlex 查论文、Anthropic 的网页搜索工具、抓取器），再由 `runtime_agents.py` 的 `role_tools` 通过 `Deps.literature` 交给工具，同时交给工具的还有来源存档（`Deps.sources`，即 `<data_dir>/sources`）和 `literature_limits`。新增来源，就是在那里加一个后端，再在 `agents/handlers_literature.py` 里加一个工具；这个工具必须列进 `ROLE_TOOLS`，以及文档和工作台各自维护的那几张表。只有 `propose_evidence_card` 和 `report_no_sources` 可以标为 `quarantined_write`。

完整的清单在[状态与已知限制](Status-and-Known-Limitations.md)。

## 另见

- [架构总览](Architecture.md)
- [设计决策记录](Design-Decisions.md)
- [控制与安全模型](Control-and-Safety-Model.md)
- [Agent 一览](The-Five-Agents.md)
- [开发环境、测试与 CI](Development-Setup-Testing-and-CI.md)
- [术语表](Glossary.md)
