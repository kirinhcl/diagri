# 状态与已知限制

[English](../en/Status-and-Known-Limitations.md)

这一页写给需要判断这套系统可以信到什么程度的人：用户、操作员和贡献者。它列出哪些东西已经验证过、是怎么验证的，以及哪些没有验证或尚未实现。每一行都写明了去哪里核对。

本页最近一次对照工作区代码核对是在 2026-11-10。

## 三句话概括

- DiAGRI 模式至今只在模拟的 AC5 上运行过（见 [`sim/device.py`](../../../src/growbridge/sim/device.py)）。这个模式下从未向真实设备写入过。
- 单独运行的 GrowBridge（仅桥接模式）在一台 Mac 上读取并控制过一台真实的 AC5。这份记录早于 DiAGRI 其余部分的代码。
- 树莓派、真实的通知服务和 CSC 都没有验证过。

## 已验证

| 内容 | 怎么验证的 | 去哪里核对 |
| --- | --- | --- |
| 测试套件 | 在 macOS 上用 Python 3.14 运行，2274 个代码测试全部通过（最近一次运行是 2026-11-14）。CI 用 Python 3.11 和 3.13 运行同一套测试。这个数字不含 `tests/docs/`，那里检查的是本 Wiki 的链接，页面越多测试越多。 | [`tests/`](../../../tests/)，用 `.venv/bin/pytest -q` 运行 |
| 持续集成 | 在 `ubuntu-latest` 和 `macos-latest` 上用 Python 3.11 和 3.13 通过。CI 执行 `ruff check`、`ruff format --check`、`pytest -q`、`python -m build`，以及对桥接控制台和操作员控制台脚本的语法检查，外加操作员控制台的 142 个 Node 单元测试。macOS 上还会编译 Swift 辅助程序，但不运行它。 | [`ci.yml`](../../../.github/workflows/ci.yml) |
| 覆盖率 | `growbridge` 的语句覆盖率为 96 %（9192 条中有 396 条没有执行），2026-11-13 在 macOS 上用 Python 3.14 跑整套测试测得。CI 不测覆盖率。 | `.venv/bin/pytest -q --cov=growbridge`；仓库里没有记录 |
| 完整的一轮研究 | 在模拟的 AC5 上，从创建项目一直到 `delivered`，中间有一次人工接管和交还。 | [`test_e2e_round.py`](../../../tests/e2e/test_e2e_round.py) |
| 模型角色的端到端流程 | 用脚本化的模型客户端驱动编排、计划和研究三个 Agent，不联网，不需要密钥，从派发任务一直到轮次交付。 | [`test_e2e_agents.py`](../../../tests/e2e/test_e2e_agents.py) |
| 经工作台得出确认性结论 | 在模拟的 AC5 上走四轮，操作员的每一步都是发给 `/wb` 的 HTTP 请求。分析脚本在第一个阶段之前冻结；阶段一旦启动，冻结就被拒绝；冻结的分析没有在每份快照上运行之前，报告被拒绝；之后报告是确认性的，轮次交付。这个测试里的代码沙箱是假的。 | [`test_e2e_confirmatory.py`](../../../tests/e2e/test_e2e_confirmatory.py)、[`test_workbench_analysis.py`](../../../tests/workbench/test_workbench_analysis.py) |
| 操作员控制台 | 2026-11-13 在模拟的 AC5 上（`scripts/dev_workbench.py`）用浏览器手工检查，宽度 1440、1024、768 像素，中英文各走一遍，两个入口都试过：登录、待我处理、项目、新建项目、保存协议、设置调用预算、发起轮次、提交目标、一个阶段从审批到启动、曲线里出现读数、接管、手动写灯光并看到回执、局域网入口上的灌溉（覆盖网络入口上不可用）、交还和停止、轮次选择、告警、录入证据卡、没有计算服务时的计算页，以及修改安全限值并通过重新认证对话框。没有页面出现横向滚动，焦点环和文字对比度都查过。没有试过：登记留出批次、核实模型提出的证据卡、配置了计算服务时的计算页，以及手机大小的屏幕。 | [`web/workbench/`](../../../src/growbridge/web/workbench)、[`tests/web/`](../../../tests/web)、[开发环境、测试与 CI](Development-Setup-Testing-and-CI.md) |
| 经工作台路由走完一轮 | 在模拟的 AC5 上，从登录一直到 `delivered`。操作员的每一步都是发给 `/wb` 的 HTTP 请求，由进程内的客户端发给 `serve` 所构建的那个应用；模型角色用脚本化的客户端。另一个测试停止一个阶段、选择 `redo`、再中止轮次。没有 `serve` 进程参与，也没有真实模型参与。 | [`test_e2e_http_round.py`](../../../tests/e2e/test_e2e_http_round.py)、[`test_workbench_rounds.py`](../../../tests/workbench/test_workbench_rounds.py) |
| 没有模型时阶段照常执行 | 没有模型客户端时，已批准的阶段能跑到结束；每次模型调用都失败时也一样。`tick` 从不调用模型。 | [`test_e2e_runtime.py`](../../../tests/e2e/test_e2e_runtime.py)、[`test_e2e_agents.py`](../../../tests/e2e/test_e2e_agents.py) |
| 重启与恢复 | 重启后，进行中的阶段先进入 `recovery_check`，再到 `paused`，由操作员确认续跑。重启时还在等待审查的阶段会自己回到 `pending_review`。写入应答丢失会让阶段暂停。恢复编号加一后，审批和会话全部失效。关泵未确认的浇水让阶段进入 `recovery_check`；联锁路径回读水泵已关、且边缘设备报告了这次浇水的关泵之后，它自己恢复（`pump_off_cleared`），没有这份报告就等人处理。 | [`test_e2e_runtime.py`](../../../tests/e2e/test_e2e_runtime.py)、[`test_e2e_reviewed.py`](../../../tests/e2e/test_e2e_reviewed.py)、[`test_e2e_auto_resume.py`](../../../tests/e2e/test_e2e_auto_resume.py) |
| 阶段为什么在等待 | 阶段被系统暂停或被送进恢复待核对时，产生告警 `stage_waiting`，写明事件和事件携带的内容；同样的内容也保存在阶段历史里。会自己结束的暂停改为产生 `auto_resume_pending`，直到最长等待时间用完。关泵未确认的恢复只凭水泵回读退到暂停、还在等边缘设备报告的，要在恢复待核对结束后过了一次自动检查（30 秒）阶段仍然暂停，才产生这条告警。阶段离开这个状态时告警解除。墙上时钟跳变只让运行中的阶段暂停一次，操作员续跑被它暂停的阶段后不再计较；启动另一个阶段不会解除。 | [`test_e2e_stage_alerts.py`](../../../tests/e2e/test_e2e_stage_alerts.py)、[`test_runtime_waiting_pump_off.py`](../../../tests/test_runtime_waiting_pump_off.py)、[`test_executor_clock.py`](../../../tests/executor/test_executor_clock.py)、[`test_workflow_events.py`](../../../tests/workflow/test_workflow_events.py) |
| 没有通知渠道时的运行 | 不会有通知入队，`notify_unconfigured` 警告一直挂着，运行健康不受影响。配置了渠道之后，未解除的告警会发出。 | [`test_e2e_notifications.py`](../../../tests/e2e/test_e2e_notifications.py) |
| `growbridge simulate` | 一个已批准的阶段在模拟的 AC5 上跑到 `ended`，三次写入都得到回读确认。 | [教程](Tutorial-Simulated-Round.md)、[`test_e2e_cli.py`](../../../tests/e2e/test_e2e_cli.py) |
| GrowBridge 单独运行（仅桥接模式）连接真实 AC5 | 人工验证，在 macOS 上，对象是一台 AC5（广播名称 SF-GGS-PS5、固件 3.2、明文协议 v1）：扫描、连接、实时遥测、一次经回读确认的调光写入、MCP 客户端、控制台。记录日期是 2026-10-29，早于 DiAGRI 其余部分的加入。此后没有新的真机验证记录。 | [VALIDATION.md](../../../VALIDATION.md) |

## 未验证或未实现

「未验证」指代码已经有了，但从没有在真实条件下运行过。「部署事项」指设计上需要、代码也留了位置，但仓库里没有任何东西把它搭起来。「未实现」指代码还没有写。

| 方面 | 状态 | 说明 | 去哪里核对 |
| --- | --- | --- | --- |
| 多用户（`multi_user`） | 只在测试中验证 | 账号、温室锁定、项目所有者和按人可见，在模拟的 AC5 上和工作台路由上测过，没有真实用户或设备验证。一个进程仍只驱动一台 AC5：其余登记的温室可以锁定，但在多设备接入完成前不能运行阶段。释放后，只有配置了空闲档位时设备才转为空闲档位，否则保持当前设置。共享令牌的桥接路由（`/status`、`/history*`、`/activity`）、命令行 `status`/`dashboard` 和 MCP 读取工具，仍向持有令牌的人显示全部设备数据。协议、运行单、阶段、实验和测量的编号是全局的（控制请求编号也是）：猜中别人的编号能知道它存在（仅此而已）。未关闭的设备告警交给现在持有温室的人，消息里可能出现锁定之前的读数（隐藏它们会藏起正在发生的故障）。释放前几秒收到、释放后才入库的读数不记入任何实验；释放时还没生成的日报不再补发。通知发给配置的接收方，不按人区分。 | [`workflow/access.py`](../../../src/growbridge/workflow/access.py)、[适配说明](../../multi-user-adaptation.md) |
| DiAGRI 模式连接实体 AC5 | 未验证 | 从未运行过。包括阶段执行中途蓝牙中断、主机或 AC5 断电，以及长时间无人值守运行。 | [VALIDATION.md](../../../VALIDATION.md) |
| 水泵插座读回 | 未验证 | 看门狗依赖设备状态里水泵插座的 `on` 读回。这在模拟的 AC5 上测过，没有在真机上核对过：插座读回的格式、更新的时机，以及面板开泵后多久能读到，都没有实测。读不出来时只发警告，看门狗不会动手。 | [`executor/watchdog.py`](../../../src/growbridge/executor/watchdog.py)、[`control/device.py`](../../../src/growbridge/control/device.py) |
| 自动灌溉与边缘关泵 | 未验证 | 系统自己启动计划内灌溉（`auto_irrigation`），以及边缘设备在与服务器会话结束时的关泵（边缘协议 2），只在模拟 AC5 和模拟传输上测试过。边缘设备的关泵不覆盖水泵运行时 Pi 到 AC5 的蓝牙中断，也不覆盖 Pi 崩溃。 | [`auto_irrigation.py`](../../../src/growbridge/auto_irrigation.py)、[`control/pump_guard.py`](../../../src/growbridge/control/pump_guard.py)、[`remote_ble.py`](../../../src/growbridge/remote_ble.py) |
| 树莓派与 Linux 蓝牙 | 未验证 | `BleakTransport`（BlueZ 上的 Bleak）只在测试里对着假客户端跑过。没有在实体树莓派上运行的记录。 | [`transport.py`](../../../src/growbridge/transport.py)、[`tests/transport/`](../../../tests/transport/) |
| 事件通道关闭后 Swift 辅助程序退出 | 未验证 | 在 macOS 上，Python 一侧断开时，辅助程序应当丢弃排队中的写入并退出（`watchChannel`）。CI 只编译这个辅助程序。 | [`BLEHelper.swift`](../../../src/growbridge/native/BLEHelper.swift) |
| 其他控制器、其他固件、加密协议 v2 | 未验证 | 只用过一台明文协议 v1 的 AC5。控制要求协议版本为 1，否则拒绝。 | [`service.py`](../../../src/growbridge/service.py)、[VALIDATION.md](../../../VALIDATION.md) |
| `serve` 的后台任务 | 没有自动化测试 | 每秒一次的 tick 循环（`_tick_forever`）、每 30 秒一次的模型角色轮询（`_agents_forever`），以及为局域网入口开的第二个监听（`_serve_listeners`），都没有测试覆盖。测试是直接调用 `Runtime.tick()` 和 `Runtime.run_agents()` 的。 | [`cli.py`](../../../src/growbridge/cli.py) |
| Telegram 和邮件的真实投递 | 未验证 | `TelegramChannel` 和 `EmailChannel` 只用假的传输层测试过。 | [`observer/channels.py`](../../../src/growbridge/observer/channels.py)、[`test_observer_channels.py`](../../../tests/observer/test_observer_channels.py) |
| 外部心跳 | 已接进 `serve`，未对真实服务验证 | `GROWBRIDGE_HEARTBEAT_HOST_URL` 和 `GROWBRIDGE_HEARTBEAT_RUN_URL` 都设了时，`serve` 每 60 秒发一次信号，运行健康变化时立即再发；只设一个则拒绝启动；都不设则留下常驻警告 `monitor_unconfigured`。只用假 HTTP 客户端测试过：没有任何信号发到过真实的监控服务。 | [`runtime_heartbeat.py`](../../../src/growbridge/runtime_heartbeat.py)、[`test_e2e_heartbeat.py`](../../../tests/e2e/test_e2e_heartbeat.py) |
| 主机时间同步 | 未实现 | 没有任何代码检查主机时钟是否已同步：`SystemClock.synced` 一直是 true。唯一的时钟检查是墙上时钟相对单调时钟跳变超过 5 秒，它会让运行中的阶段暂停，直到操作员续跑。主机休眠后被唤醒，看起来就是这样一次跳变。 | [`archive/clock.py`](../../../src/growbridge/archive/clock.py)、[`executor/outage.py`](../../../src/growbridge/executor/outage.py) |
| 模型角色的 `data` 和 `provider` | 未生效 | 这两个字段加载时会校验，但没有代码读取。`data` 不限制角色能读到什么；角色能接触到什么由它的工具决定。 | [`config.py`](../../../src/growbridge/config.py)、[`agents/tools.py`](../../../src/growbridge/agents/tools.py) |
| 模型单价 | 未验证 | 默认模型的内置单价（`DEFAULT_PRICE`）是代码里的常量，没有和提供方当前的价目表核对过。其他模型的单价都来自配置。 | [`agents/llm.py`](../../../src/growbridge/agents/llm.py)、[配置参考](Configuration-Reference.md) |
| 系统账户隔离 | 部署事项 | 代码是单进程的。它为每个服务各保留一个 SQLite 文件（`control`、`workflow`、`archive`、`observer`、`compute`、`agents`），将来分账户就建立在这个基础上。 | [`runtime.py`](../../../src/growbridge/runtime.py)（`DATABASES`） |
| 覆盖网络 | 部署事项 | 常驻服务监听 `127.0.0.1`，覆盖网络入口要靠架在它前面的代理。仓库里没有代理或网络的配置。 | [`workbench/auth.py`](../../../src/growbridge/workbench/auth.py)（`entry_for`） |
| 通行密钥（passkey） | 未实现 | 操作员用一个至少 12 个字符的密码登录，密码以加盐的 scrypt 哈希保存。 | [`workbench/auth.py`](../../../src/growbridge/workbench/auth.py) |
| 提交研究目标 | 在模拟器上验证到报告交付 | 操作员通过 `/wb` 路由创建项目、研究协议和轮次，设置调用预算，再提出目标，也可以在项目页面的对话里提出。2026-11-14 在模拟的 AC5 上（`scripts/dev_workbench.py --claude-code`，各角色经 Claude Code 命令行使用 `claude-opus-5-5`），目标从编排 Agent 交给计划 Agent，计划 Agent 保存了通过校验的运行单；编排 Agent 被后续任务唤醒，告诉用户去审阅。同一天又用 `--fast-forward` 这样跑完了完整一轮：审批、14 天的阶段、录入测量、研究 Agent 检查数据、冻结并出报告，最后交付。2026-11-15 在 PR 4 最后几处修复之后，又这样跑了一轮，阶段 21 天，带人工任务记录（[示例：模型角色跑完整一轮](Example-Full-Round-With-Claude.md)）；它发现的待解决问题列在那一页。还没有在 `serve`、真实设备或模型 API 密钥下跑过。没有 CLI 命令。 | [`workbench/rounds.py`](../../../src/growbridge/workbench/rounds.py)、[运行一轮研究](Run-a-Research-Round.md) |
| 还缺的工作台路由 | 未实现 | 没有路由能读取已保存研究协议的内容，处理 `needs_review` 的研究任务（`needs_attention` 的任务用 `POST /wb/tasks/{task_id}/end` 和 `/retry` 结束或重试），读取数据快照或报告，撤销审批，或给执行中的阶段切换运行单。项目、轮次、任务、阶段历史和待办由读取路由列出。是哪个操作员创建了项目、协议或轮次，是谁设了预算，都没有记录。 | [`workbench/api.py`](../../../src/growbridge/workbench/api.py)、[`workbench/rounds.py`](../../../src/growbridge/workbench/rounds.py)、[`workflow/service.py`](../../../src/growbridge/workflow/service.py) |
| 操作员控制台 | 只在模拟的 AC5 上检查过 | `/workbench` 的页面已经有了（见上面的「已验证」表）。没有对真实设备、真实通知渠道或 CSC 用过，没有在 Safari 或 Firefox 里试过（只用了开发工具自带的浏览器窗格），也没有在手机上试过。时间按 `report_timezone` 的时区显示。登记留出批次时仍要自己填批次编号。操作员批准时，控制台会带上它展示的运行单摘要，运行单在此之后变过，服务端就拒绝（`expected_digest`）；控制台的安全页在操作员审阅期间已批准的限值变了时会拒绝批准（确认前后各重新读取一次），但服务端对安全配置的批准还没有这样的前置条件，留作后续。 |
| 工作台路由上的角色令牌 | 已知限制 | `multi_user` 关闭时，持有角色令牌的模型角色可以读取任何阶段的运行信息，并向它指名的任何轮次提交运行单草稿。这在控制台出现之前就存在。`multi_user` 开启时，阶段、实验变量、回执和告警这几个读取路由以及运行单草稿路由都拒绝角色令牌（403，`model_role`）。没有操作员的批准什么都不会运行，而批准现在要求带上所审阅运行单的摘要。在单用户模式下给角色令牌限定这些路由的范围，或者关闭它们，留作后续。 | [`workbench/api.py`](../../../src/growbridge/workbench/api.py) | [`web/workbench/`](../../../src/growbridge/web/workbench)、[启用 DiAGRI](Enable-DiAGRI.md) |
| 在 CSC 上跑作业 | 已接入 `serve`，没有对 CSC 验证过 | `compute_templates_dir`、`compute_member` 和七个 `FIRECREST_*` 变量都设了时，`serve` 在 `FirecrestBackend` 上构建计算服务。它依据 CSC 和 pyfirecrest 的文档实现，只对假客户端测试过。接口既不报告 CPU 用量，也不提供计费余额：每个作业按模板的 `max_cpu_hours`（以及 `max_storage_gb`）全额计账，项目余额和各任务的预算由操作员通过工作台录入（`POST /wb/compute/balance`、`POST /wb/compute/tasks/{task_id}/budget`）。`#SBATCH` 行可能用掉的 CPU 小时超过 `max_cpu_hours` 的模板，启动时就被拒绝；GPU 用量、按整节点计费的分区、折算成 CPU 计费的内存不计算在内（见[配置参考](Configuration-Reference.md)）。Slurm 的状态名文档里没有列全：代码不认识的状态一律报错，绝不当作"已完成"。文档也没说作业查询能不能找到已经结束的作业，所以列表里没有的作业绝不当作失败：尝试保持未结，预留的额度和集群上的文件都保留，并列为卡住。见过完成的作业按名字取回和清理，还在不在列表里都行；从没见过结束的作业不会自动取回，操作员要先手工取走结果，再结算这次尝试。tick 每分钟会对没有回应的提交对账、对进行中的作业轮询。取消时查不到作业、或取消后读不到结果的，按全额预留计账。没有人能恢复的尝试可由操作员结算：用量还没计账的按全额预留计账，并删除它在集群上的目录（`POST /wb/compute/attempts/{attempt_id}/settle`；`GET /wb/compute` 列出卡住的）。状态是 `cancelled` 的尝试，它的目录既不会被删除，也不会列出来，要到集群上手工删除。取消之后读不到结果的，尝试改为 `failed`（`cancel_unknown`）：它会列出来，可以和卡住的尝试一样清理。`DEADLINE`、`PREEMPTED`、`BOOT_FAIL`、`REVOKED` 让尝试以失败结束，`REQUEUED` 和 `REQUEUE_HOLD` 让它保持排队，`SUSPENDED` 和 `STOPPED` 让它保持运行；这个对应关系是对 Slurm 手册的理解，不是 CSC 的文档。配置不全时，计算相关的工具回答 `unavailable`。 | [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py)、[`runtime_compute.py`](../../../src/growbridge/runtime_compute.py)、[`workbench/compute.py`](../../../src/growbridge/workbench/compute.py) |
| 文献检索 | 已实现；用假的 HTTP 和预先写好的模型回复测试过，开发期间另做过两次真实检查 | 文献 Agent 检索论文（OpenAlex）和网页（Anthropic 的网页搜索工具），抓取公开网页和 PDF，把读到的每份来源存档在 `<data_dir>/sources/<sha256>` 下，并提议证据卡，卡上的原句必须能在存档文本里找到。操作员核实一张卡之前，其他角色只看到它的结构化字段和核对结果，看不到它的文字。目前的真实检查：安全抓取器抓取了 `https://example.org/` 和 `https://www.fao.org/`，并拒绝了 `http://127.0.0.1`；OpenAlex 对一条测试查询返回了 3 条记录。真实的网页搜索，以及用真实模型完整跑一次文献任务，都还没有做过。`sources/` 不在备份里。计划 Agent 不再有联网工具。 | [`agents/handlers_literature.py`](../../../src/growbridge/agents/handlers_literature.py)、[`literature/`](../../../src/growbridge/literature/)、[Agent 一览](The-Five-Agents.md#文献-agent) |
| 运行模型所写代码的沙箱 | 支持 macOS 和 Linux | macOS 用 `sandbox-exec`，启动时先检查一次 Python 能在里面启动；Linux 用 `/usr/bin/prlimit` 下的 bubblewrap（`/usr/bin/bwrap`，在 0.6.1 上测试过），运行在 `systemd-run --user` 的 scope 里，启动时先自检一次；之后主机的 cgroup 下放设置如果有变化，要等服务重启才会被发现。scope 需要一个正在运行的 systemd 用户管理器（开启 linger 后不登录也会运行），并且它要下放 memory 和 pids 控制器，Ubuntu 默认如此。在其他系统上，或者缺少这些程序、启动检查没通过时，它拒绝运行任何代码，拒绝码是 `sandbox_unavailable`，本地分析和确认性分析都跑不了；这样被拒绝的确认性分析不会用掉那一次机会。bubblewrap 低于 0.8 时，脚本仍能创建嵌套的用户命名空间，但它在里面占用的内存同样计入内存上限。在 Linux 上，scope 的 cgroup 把一次运行的全部内存限制在 4 GiB、不用交换区（共享内存、memfd 和 tmpfs 都算在内），进程加线程数限制在 256。在 macOS 上配置默认全部拒绝：脚本不能启动别的程序或进程，不能联网，不能使用系统服务，也不能读取给定路径之外的东西；父进程在它的物理内存占用超过 4 GiB，或者读不到它的内存占用时，停下这次运行。两个后端都把脚本写的每个文件限制在 64 MiB、打开的文件数限制在 256、CPU 时间限制在超时时间乘以 CPU 个数；被限额停下的运行在 `stopped_by` 里写明是哪个限额。文件个数和 `out_dir` 的总大小仍然不受限制，所以一直写文件的失控脚本只有超时能停下它。 | [`research/sandbox.py`](../../../src/growbridge/research/sandbox.py) |
| 确认性分析 | 只在测试里验证过 | 操作员通过工作台冻结脚本、启动每一次运行；端到端测试用的是假沙箱。每份快照各运行一次，而不是架构文档 6.5 节所说的对系列各轮做一次总的运行。进程在运行途中死掉，这次运行会保持未结束，直到下一次启动把它按失败处理并标为 `interrupted`：这一次机会仍然算用掉，引用这份快照的报告随后以探索性发布。留出数据通过工作台登记，必须早于它的结局数据；它们还不能用来评估模型（见下）。 | [`workbench/analysis.py`](../../../src/growbridge/workbench/analysis.py)、[`research/analysis.py`](../../../src/growbridge/research/analysis.py)、[研究方法](Research-Methodology.md) |
| 用留出数据评估模型 | 未实现 | 留出集可以登记，登记之后留出批次的结局不会进入开发数据。但没有任何流程用它们给模型打分：登记模型和 `evaluate` 只核对哈希、统计读取次数，也没有路由能登记模型。打分需要一个不把留出结局暴露给模型的设计。 | [`research/holdout.py`](../../../src/growbridge/research/holdout.py)、[`workbench/holdouts.py`](../../../src/growbridge/workbench/holdouts.py)、[研究方法](Research-Methodology.md) |
| 告警规则 | 默认为空 | `DEFAULT_ALERT_RULES` 是空的，配置里也没有设置告警规则的字段，所以观察与通知 Agent 不会发出任何阈值告警。 | [`runtime.py`](../../../src/growbridge/runtime.py) |
| 相机采集 | 未实现 | 没有任何相机相关的代码。长势观察靠录入人工测量。 | [`observer/report.py`](../../../src/growbridge/observer/report.py) |
| 备份 | 只备份 SQLite 数据库 | 一次备份复制的是 DiAGRI 的六个数据库，不包括仅桥接模式的历史文件 `growbridge.sqlite3`，也不包括数据目录下 `archive/` 里的文件（例如数据快照）。目前还没有图像采集，所以也没有图像可备份。没有设置 `backup_dir` 时什么都不备份，并且会有一条常驻的警告。 | [`runtime_backup.py`](../../../src/growbridge/runtime_backup.py)、[`archive/backup.py`](../../../src/growbridge/archive/backup.py) |
| 长阶段与事件循环 | 除 `read_round_history` 外已解决 | 每秒一次的执行循环和模型角色共用一个事件循环。冻结数据快照（`freeze_dataset`）、查看阶段数据（`inspect_stage_data`）、发布报告时读取所引用快照的样本，都在线程里逐条进行；核验快照的哈希、沙箱运行和确认性运行前的检查也在线程里。在一台笔记本电脑上用合成数据测过：一个 60 天、每 6 秒一条样本（864,000 条）的阶段，以及引用四个这样的阶段的报告，事件循环最长停顿不到 0.1 秒；以前一次冻结会让它停顿约 18 秒。每日报告和提供给模型角色的历史摘要也在线程里读取最近 7 天的数据；在这样的阶段上，测到的最长停顿约 0.2 秒，通常不到 0.06 秒，以前每次会让循环停顿约一秒。没有在服务器上测过，也没有测过更长的阶段。剩下的一处：模型完整读取某个早先轮次（`read_round_history`）时，如果那一轮持续了 60 天，循环会停顿约 1.3 秒。数据集导出和结果包在线程里运行，但没有对长阶段测过。 | [`archive/snapshot.py`](../../../src/growbridge/archive/snapshot.py)、[`agents/handlers_researcher.py`](../../../src/growbridge/agents/handlers_researcher.py)、[`agents/handlers_report.py`](../../../src/growbridge/agents/handlers_report.py)、[`runtime_report.py`](../../../src/growbridge/runtime_report.py)、[`agents/memory.py`](../../../src/growbridge/agents/memory.py)、[`agents/handlers_memory.py`](../../../src/growbridge/agents/handlers_memory.py) |
| 磁盘写满或控制账本损坏 | 部分解决 | `control.sqlite3` 因为磁盘满、文件只读或损坏、磁盘报错而写不进时，联锁、看门狗和操作员的关泵照样到达设备；保护写入在 `control_late.sqlite3` 还收得下记录时也照样到达。其他一切都被拒绝（`ledger_unwritable`）。还缺的：告警 `ledger_unwritable` 要经过同一块磁盘上的 `observer.sqlite3`，所以磁盘满时，它可能存不下、不显示、也发不出，直到有了空间；这期间只有日志和拒绝的提示会说明。数据库写不进时服务启动不了。这时，记录显示泵可能还开着，就关一次泵，此外什么都不做：保护规则不起作用，也没有告警。下面几种情况连关泵也不发：`control.sqlite3` 损坏到看不出哪台电脑是写入主机；读取需要一份副本，却没有任何地方能放（磁盘已满的 Mac）；仅桥接模式。无线电直接接在服务器上时，这几种情况下没有任何东西会关泵。账本损坏时，保护写入只有在批准的规则、写入权和它要查的动作记录都还读得出时才发送，所以要把保护当作已停。要修复或恢复文件并重启服务后，账本才会再用；该做什么、按什么次序，见[故障处理手册](Troubleshooting-Runbook.md)的 `ledger_unwritable` 一行。在写时复制的文件系统上（btrfs、ZFS），备用文件里预留的 16 MB 可能没有用，这时关泵照发，记录只在内存和日志里。空间不足没有事先的告警。两本账都写不进时操作员按的“关泵”，进程崩溃后只有日志里有；所以还在时间窗内的自动浇水，之后可能照样执行。 | [`control/late_ledger.py`](../../../src/growbridge/control/late_ledger.py)、[`control/late_space.py`](../../../src/growbridge/control/late_space.py) |
| 空闲温室里一直置着的联锁 | 未解决 | 关泵一直得不到确认时（例如控制器没有应答），联锁就一直置着。没有当前阶段时，不会有告警通知任何人，这期间空闲温室的养护（空闲档位）也暂停。崩溃或断电后的启动会置上联锁，所以任何一次崩溃之后都可能这样。 | [`executor/interlock.py`](../../../src/growbridge/executor/interlock.py)、[`workflow/idle.py`](../../../src/growbridge/workflow/idle.py) |
| 数据库被别的程序锁住 | 部分解决 | 别的程序占着 `archive.sqlite3` 的写锁时，复制样本、每次发送设备命令前后抄写动作记录、检查备份时间和线程里的写入不再让事件循环停顿。循环上的其他写入每次仍可能等约 5 秒：自动浇水和边缘关泵的任务记录、抄写干预记录、读数冻结的开始和结束，以及操作员和模型工具录入的内容。对 `compute.sqlite3` 的写入也会等最多 5 秒。没有写入会等 `workflow.sqlite3`。它被锁期间，人的操作立刻失败，以前能等过去的短锁也一样，要再按一次；没有人能登录。满 60 秒发出告警 `database_locked`。水泵看门狗和边缘关泵的干预记录，以及只说一次的暂停，留在内存里；崩溃，或锁着时停止服务，会丢失它们。被锁打断的设备测试，可能让通道停在测试档位直到放锁，也可能把原来的设置再写回一次，盖掉期间有人在面板上改的设置。研究报告和数据冻结在最后几毫秒仍可能被打断。服务启动完成后，没有写入会等 `control.sqlite3`。它被锁期间，关泵和保护写入先记进 `control_late.sqlite3` 再发送，其他设备写入、写入权和现场核对立刻拒绝；以前能等到写成的短锁，现在也会拒绝。前 60 秒没有告警说明被锁，满 60 秒才发出告警 `database_locked`。备用文件也写不进时，关泵照样发送；这时进程崩溃，或在账本仍被锁时停止，就只有日志里有这条记录。启动时账本就被锁，服务等 5 秒后启动失败。备份不包含备用文件。也没有写入会等 `observer.sqlite3`。它被锁期间，新发出、变严重或关闭的告警留在内存里，工作台上照样看得到；文件能写后各存入一次并排队发送，时间是发生时的时间。这期间只有锁住之前排好的通知发得出去；满 600 秒后运行健康检查不通过（`alert_write`），外部心跳也随之报失败。进程崩溃时，或者文件仍被锁着就停止服务时，还在内存里的告警和它们的通知会丢失；停止时日志会写明是哪些。锁着时，把告警标为已读、添加设备备注和保存日报会立刻失败：日报 5 分钟后再试，另外两样要重做一次。服务启动完成后，没有写入会等 `agents.sqlite3`。它被锁期间不会开始新的模型任务，设备控制照常。已付费的回答、费用、工具记录和任务的结束会等待，放锁后各存入一次。这期间服务停止或崩溃，它们会丢失；停止时日志会写明是哪些。设置模型预算、冻结脚本和提交目标会立刻失败，要重做一次。满 60 秒发出警告 `database_locked`（键 `agents`）。`compute.sqlite3` 被锁、又有计算作业在进行时，事件循环仍会停顿。`growbridge.sqlite3` 被锁时，设备的应答照常交给等它的命令，读数在内存里等待（最多 50,000 条），放锁后按次序存入。进程停止时仍存不进的、崩溃时还在等的读数会丢失。这种等待目前没有专门的告警，只写日志。仅桥接模式下，记录一条命令仍会为这个锁等最多 5 秒，记不下的命令不会发送，人要求的关泵也一样。DiAGRI 自己占用这些锁只有几毫秒；长时间的锁来自打开了文件的其他程序。 | [`store.py`](../../../src/growbridge/store.py)、[`archive/db.py`](../../../src/growbridge/archive/db.py)、[`runtime_ingest.py`](../../../src/growbridge/runtime_ingest.py) |
| 监察 Agent | 未验证 | 监察 Agent 只在测试里用预先写好的模型回复跑过，从未用真实模型跑过。它写的说明、提出的发现，以及它如何使用那 8 次调用，都没有在真实模型下看到过。 | [`agents/handlers_auditor.py`](../../../src/growbridge/agents/handlers_auditor.py)、[`runtime_agents.py`](../../../src/growbridge/runtime_agents.py) |
| 冻结读数的门槛 | 未验证 | 默认门槛（temp 120、humi 60、co2 60、tempSoil 240 分钟）来自 64 分钟的闲置数据。在依赖冻结读数触发暂停之前，需要用真实实验数据重新调整。 | [`observer/frozen_watch.py`](../../../src/growbridge/observer/frozen_watch.py) |
| 被跳过的测试 | 是「跳过」，不是「通过」 | 需要 `sandbox-exec` 的测试在没有它的系统上会被跳过，Linux 上的 CI 就是这种情况；需要 bubblewrap 的测试在不能于 systemd 用户 scope 里运行它的机器上会被跳过，macOS 上的 CI 就是这种情况；Linux 上的 CI 会运行它们。需要构建 Anthropic 客户端的测试在没装 `anthropic` 包时会被跳过；CI 只安装 `dev` 这一组可选依赖，所以这些测试在两个 CI 系统上都被跳过。 | [`test_research_sandbox.py`](../../../tests/research/test_research_sandbox.py)、[`test_research_sandbox_linux.py`](../../../tests/research/test_research_sandbox_linux.py)、[`test_e2e_assembly.py`](../../../tests/e2e/test_e2e_assembly.py)、[`test_agents_llm.py`](../../../tests/agents/test_agents_llm.py) |

## 怎样重新核对

```sh
.venv/bin/python -m pip install -c constraints-tested.txt -e '.[dev]'
.venv/bin/pytest -q
.venv/bin/growbridge simulate
```

第一条命令安装测试工具。第二条在模拟的 AC5 上运行整个测试套件；加上 `-rs` 可以列出被跳过的测试和各自的原因。第三条运行一个模拟阶段，详见[教程](Tutorial-Simulated-Round.md)。

真机上的验证结果记在 [VALIDATION.md](../../../VALIDATION.md) 里。某一行的验证在那里有了记录，才移到第一张表。

每次部署之间改了什么，以及哪些已经合并、但还没有在温室里运行，列在 [CHANGELOG.md](../../../CHANGELOG.md) 里（英文）。

## 另见

- [项目概览](Overview.md)
- [开发环境、测试与 CI](Development-Setup-Testing-and-CI.md)
- [故障处理手册](Troubleshooting-Runbook.md)
- [常见问题](FAQ.md)
