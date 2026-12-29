# 配置参考

[English](../en/Configuration-Reference.md)

这一页写给安装和运维 DiAGRI 的人。它列出配置文件的每个字段、加载时做的检查，以及哪些值只从环境变量读取、从不写进文件。

字段定义在 [`config.py`](../../../src/growbridge/config.py) 的 `Settings` 和 `RoleModel` 里。本页说的"仅桥接模式"指 `auto_research = false`，也就是默认值。

## 配置文件

| 项目 | 值 |
| --- | --- |
| 格式 | TOML |
| 默认路径 | `~/.config/spiderfarmer-growbridge/config.toml`，由 `default_config()` 给出 |
| 指定其他路径 | `growbridge --config /absolute/path/to/config.toml <command>` |
| 谁会读它 | 除 `init`、`scan`、`simulate` 以外的所有命令（见 [CLI 参考](CLI-Reference.md)） |
| 未知的键 | 拒绝加载：`Settings` 和 `RoleModel` 都设置了 `extra="forbid"` |

## `Settings` 字段

共 46 个字段。"必填"表示没有默认值。最后一列说明该字段是否只在 DiAGRI 模式下起作用。

| 字段 | 类型 | 默认值 | 允许的取值 | 作用 | 仅 DiAGRI |
| --- | --- | --- | --- | --- | --- |
| `device` | 字符串 | `""`（未配置 `devices` 和 `chambers` 时必填） | 任意字符串；配置了 `devices` 或 `chambers` 时必须为其中某项的 `id` | AC5 的地址或 UUID，取 `growbridge scan` 在本机打印的值。配置了 `devices` 或 `chambers` 时默认取第一项。 | 否 |
| `token` | 字符串 | 必填 | 至少 24 个字符 | 桥接 HTTP API 的 Bearer 令牌。CLI 和 MCP 服务从这个文件读取它。在 DiAGRI 模式下它只能读、不能写。 | 否 |
| `data_dir` | 路径 | 必填 | 任意路径；`~` 会展开 | 存放数据库、`daemon.lock` 和 `host_id` 的目录。 | 否 |
| `port` | 整数 | `8766` | 1024 到 65535 | `127.0.0.1` 上监听的端口。在 DiAGRI 模式下，只有从这个端口进来的请求才可能属于覆盖网络入口。 | 否 |
| `controls_enabled` | 布尔 | `false` | `true`、`false` | 是否允许写设备。为 `false` 时，桥接 API 返回 409，控制服务以 `controls_disabled` 拒绝。运行单要写设备时，`start_stage`、`resume_stage` 和 `handback` 也以 `controls_disabled` 拒绝（交还会让阶段留在 `manual`），被拒绝的阶段会持续产生严重告警 `write_refused`，本来会自动结束的暂停也保持暂停。 | 否 |
| `auto_irrigation` | 布尔 | `false` | `true`、`false` | 与 `controls_enabled` 一起，允许运行单里标为 `automatic` 的浇水任务到点自动启动水泵。为 `false` 时，带这种任务的运行单在 `start_stage`、`resume_stage` 和 `handback` 时以 `auto_irrigation_disabled` 拒绝。 | 否 |
| `stale_seconds` | 数值 | `20` | 5 到 120 | 最新样本超过多少秒算过期（`health.stale`）。普通写入要求数据新鲜。 | 否 |
| `max_pump_seconds` | 数值 | `5` | 大于 0，不超过 60 | 水泵单次运行的最长秒数。仅桥接模式下约束 `POST /pump`，DiAGRI 模式下约束 `POST /wb/irrigation`。它也约束计划内浇水：运行单检查把比它长的浇水列为阻断问题（`irrigation_too_long`）。改动它会改变设备能力：之前批准的 stage 要由操作员确认续批才能继续（`capabilities_changed`、`renewable`），而运行单仍计划更长的浇水时续批会被拒绝。 | 否 |
| `pump_cooldown_seconds` | 数值 | `60` | 不小于 0 | 两次开泵之间的最短间隔，单位秒。 | 否 |
| `pump_outlet` | 整数 | `4` | 1 到 5 | 水泵接在哪个插座。 | 否 |
| `light_outlet` | 整数 | `1` | 1 到 5 | 灯接在哪个插座。 | 否 |
| `switch_light_outlet` | 布尔 | `false` | `true` 或 `false` | 灯的市电插头插在 `light_outlet` 上，DiAGRI 随灯光开关这个插座：灯设到大于 0 时打开，设到 0 时关掉。这个插座关着时，读数把灯算作 0。打开或关闭它会改变设备能力，之前批准的 stage 要在恢复或交还时由操作员确认续批，才能按原运行单继续（`capabilities_changed`、`renewable`）。只有确认灯插在这个插座上、而且这个插座上没有别的东西时才打开。 | 否 |
| `exhaust_outlet` | 整数 | `2` | 1 到 5 | 排风扇接在哪个插座。 | 否 |
| `exhaust_min_level` | 整数 | `0` | 0 到 100 | 控制器让排风运行的最低档位；`0` 表示没有下限。从 1 到它以下的档位永远不会被计划或发出：运行单检查把它列为阻断问题（`level_below_minimum`），控制层在发出任何内容之前拒绝，规划者、表单和设备面板都会被告知，空闲档位里的 `exhaust` 也必须是 0 或不低于它。0（关）始终允许。SF-GGS-PS5 写 20 时排风实际以 25 运行，所以那里设 `25`。改动它会改变设备能力：之前批准的 stage 要由操作员确认续批才能继续（`capabilities_changed`、`renewable`），而运行单仍把排风设在下限以下时续批会被拒绝。 | 是 |
| `max_request_body_bytes` | 整数 | `1048576` | 65536 到 16777216 | 任何路由接受的 HTTP 请求体最多多少字节。超过时在路由运行之前以 413 拒绝，原因是 `body_too_large`。 | 否 |
| `fan_outlet` | 整数 | `3` | 1 到 5 | 循环风扇接在哪个插座。 | 否 |
| `retention_days` | 整数 | `30` | 1 到 365 | 守护进程的样本库保留多少天的样本。在 DiAGRI 模式下，只删除已经复制到项目档案的样本。 | 否 |
| `export_max_run_output_bytes` | 整数 | `200000000` | 大于 0 | 结果导出时，一次分析运行的输出文件加起来最多多少字节。超过的不放进压缩包，并在压缩包的 README 里说明。 | 是 |
| `export_max_bytes` | 整数 | `1000000000` | 大于 0 | 一个结果导出压缩包最多多少字节。超过时拒绝导出，原因是 `export_too_large`。 | 是 |
| `ble_ssh_host` | 字符串 | `""` | 空，或由字母、数字和 `_.@:-` 组成的 `[用户@]主机` | 设置后，守护进程不用本机蓝牙，而是经 SSH 通过一台 Linux 边缘设备（例如树莓派）连接 AC5；边缘设备运行 `python -m growbridge.remote_ble`。留空则使用本机无线。 | 否 |
| `ble_ssh_python` | 字符串 | `""` | 边缘设备上的绝对路径；设置了 `ble_ssh_host` 时必须设置 | 边缘设备上装有 GrowBridge 的 Python 解释器。 | 否 |
| `ble_ssh_identity` | 路径或不设置 | 不设置 | 任意路径；`~` 会展开 | 连接边缘设备用的 SSH 私钥。需单独配置（分体安装程序会配置）；守护进程从不自行生成。 | 否 |
| `ble_ssh_known_hosts` | 路径或不设置 | 不设置 | 任意路径；`~` 会展开 | 固定边缘设备主机密钥的 known_hosts 文件。连接始终使用严格的主机密钥检查。 | 否 |
| `auto_research` | 布尔 | `false` | `true`、`false` | 把守护进程切换到 DiAGRI 模式：启动运行时和工作台路由，三个桥接写入路由返回 403，MCP 服务只提供读取工具。 | 它就是开关 |
| `multi_user` | 布尔 | `false` | `true`、`false` | 与 `auto_research` 一起打开工作台的多用户：带角色的账号、温室锁定、项目所有者、每人只看自己的（见[多用户](#多用户)）。关闭时工作台与以前一样。 | 是 |
| `autonomy_enabled` | 布尔 | `false` | `true`、`false`；为 `true` 时必须有 `multi_user = true` | 给每个项目的所有者显示一个开关，用途是让模型角色在 1 到 30 天内自己补上研究设计里的缺口。**这个开关现在还没有任何作用：没有模型工具会用到它。** 关闭时没有这个开关，也没有它的路由。建议：等有版本加入它所允许的改动之后再打开。关掉再打开这个设置，还没到截止时间的项目开关会恢复。退回旧版本之前，要先从文件里删掉这个键：旧版本拒绝未知的键，无法启动。见[项目的自主开关](The-Five-Agents.md#项目的自主开关)。 | 是 |
| `greenhouses` | 表的列表 | `[]` | 每项 `{id, name, device_id}`，可选 `idle`；`id` 形如 `[a-z0-9][a-z0-9-]{0,31}`；编号与设备各不重复；`device` 必须在其中 | 操作员可以锁定的温室。为空时只有一个温室 `gh-01`，对应 `device`。 | 是 |
| `devices` | `DeviceConfig` 表的列表 | `[]` | 每项 `{id, kind="ac5", profile="full-climate", without=[], name?, greenhouse_id?, idle?, ...}`；不能与 `chambers` 同时设置；`id` 在大小写不敏感存储路径规范化后必须唯一 | 单进程多设备运行时配置。为空时保持单设备（N=1）布局；多于一项时，每台设备拥有独立的 `DeviceCell` 与 `data_dir/devices/<id>/` 目录。 | 是 |
| `chambers` | `DeviceConfig` 表的列表 | `[]` | 字段与 `devices` 相同，但 `kind` 默认为 `"simulated"`；不能与 `devices` 同时设置 | 多模拟箱配置的简写形式。未显式指定 `kind` 的条目默认使用模拟箱传输，并享有独立的单箱存储与运行时隔离。 | 是 |
| `idle` | 表 | 无 | `light` 0–100、`exhaust` 0 或 `exhaust_min_level` 到 100、`fan` 0–10；不能写 `pump` | `greenhouses` 为空时那个隐式温室的空闲档位（登记了温室时，在每个温室上写 `idle`）。见[多用户](#多用户)。 | 是 |
| `lan_hosts` | 字符串列表 | `[]` | 主机名或地址；端口部分会被忽略 | 局域网入口的地址。它们会加入受信任主机和允许的浏览器来源。 | 是 |
| `overlay_hosts` | 字符串列表 | `[]` | 主机名或地址；端口部分会被忽略 | 覆盖网络入口的地址。它们会加入受信任主机和允许的浏览器来源（按 `https://`）。 | 是 |
| `lan_bind` | 字符串 | `""` | 本机的一个地址 | 局域网监听绑定的地址。只有 `lan_bind` 和 `lan_port` 都设置了，这个监听才会启动。 | 是 |
| `lan_port` | 整数或不设置 | 不设置 | 1024 到 65535 | 局域网监听的端口。请求必须从这个端口进来，并且 `Host` 在 `lan_hosts` 里，才属于局域网入口。不设置就没有局域网入口。 | 是 |
| `report_time` | 字符串 | `"08:00"` | 24 小时制 `HH:MM`，`00:00` 到 `23:59` | 每天从这个本地时间起生成前一天的日报。只有存在活动阶段时才生成日报。 | 是 |
| `report_timezone` | 字符串 | `"UTC"` | 主机认识的 IANA 时区名 | `report_time` 和日报日期所用的时区。操作员控制台显示和录入时间也用这个时区（由 `GET /wb/me` 的 `timezone` 给出）。未知的时区名在加载时被拒绝。 | 是 |
| `roles` | `RoleModel` 表 | `{}` | 键是角色名 | 每个模型角色的模型配置。为空时，`serve` 不创建模型客户端，模型角色都不运行。 | 是 |
| `ncbi_lookup` | 布尔值 | `true` | `true`、`false` | 让设置引导用 NCBI Taxonomy 核对物种名。只发送学名，不发送项目文字。`false` 关闭这个查询。 | 是 |
| `ncbi_email` | 字符串或不设置 | 不设置 | 一个电子邮件地址 | 只在设置后才作为查询的 `email` 参数发给 NCBI，并作为文献 Agent 检索论文时的 `mailto` 参数发给 OpenAlex，便于对方在部署行为异常时联系运维。不设置就没有邮箱离开本机。 | 是 |
| `literature_search` | 布尔值 | `true` | `true` 或 `false` | 让文献 Agent 在 OpenAlex 检索论文、做网页搜索（Anthropic 的网页搜索工具，每次搜索计入项目的费用预算），并抓取公开的网页和 PDF。离开本机的只有检索词和网址。`false` 关闭这些工具：它们会回答服务没有配置。 | 是 |
| `literature_limits` | `LiteratureLimits` 表 | 见下方默认值 | 见 [`LiteratureLimits` 字段](#literaturelimits-字段) | 文献 Agent 网页工具每次运行的上限，写成 `[literature_limits]` 表。 | 是 |
| `model_trace` | 布尔值 | `false` | `true` 或 `false` | 把每次模型角色运行的完整 JSONL 追踪写到 `<data_dir>/model_traces` 下（目录权限 0700，文件权限 0600）。关闭时不写追踪，运行也不受任何影响。 | 是 |
| `backup_dir` | 路径或不设置 | 不设置 | 任意路径；`~` 会展开 | SQLite 在线备份的目录。不设置就没有备份，运行时启动时会发出一条 `backup_unconfigured` 警告级告警。 | 是 |
| `backup_interval_seconds` | 数值 | `21600` | 不小于 60 | 两次备份之间的秒数。 | 是 |
| `compute_templates_dir` | 路径或未设置 | 未设置 | 一个存放 `*.json` 文件的目录；`~` 会被展开 | 每个 JSON 文件是一个审核过的作业模板（`JobTemplate`）。与 `compute_member` 和七个 `FIRECREST_*` 变量一起启用计算服务。启动时逐个校验；有坏文件时 `serve` 启动失败，错误信息指出文件名。 | 是 |
| `compute_member` | 字符串或未设置 | 未设置 | 至少 1 个字符 | 研究 Agent 的作业以哪个 CSC 账户名提交。 | 是 |

**`model_trace` 里是明文。** 轨迹里有系统提示词、用户的消息、研究员读到的网页内容、模型的思考，以及每个工具的完整结果。文件第一行还记下这次运行的非机密设置，即本表中除 `token` 以外的全部设置（包括主机地址列表、温室 id 和各角色的配置），`trace replay` 按这些设置运行。默认关闭。轨迹不在备份里（备份只复制 SQLite 数据库），也不在训练数据集导出里。DiAGRI 从不自动删除轨迹：找到要找的东西之后把 `model_trace` 关掉，旧轨迹自己手动删。轨迹写不进去时，运行不会因此改变或停止。文件名和用法见[模型运行出了问题：看它的轨迹](Troubleshooting-Runbook.md#模型运行出了问题看它的轨迹)。

`report_time` 的准确模式是：

```text
^([01]\d|2[0-3]):[0-5]\d$
```

同时出现在 `lan_hosts` 和 `overlay_hosts` 里的主机，不属于任何入口（见 [`workbench/auth.py`](../../../src/growbridge/workbench/auth.py) 的 `entry_for`）。

## `RoleModel` 字段

共 10 个字段。`roles` 的每个键对应一个 `RoleModel`，写成 `[roles.<role>]` 表。这些字段都只在 DiAGRI 模式下起作用。

| 字段 | 类型 | 默认值 | 允许的取值 | 作用 |
| --- | --- | --- | --- | --- |
| `provider` | 字符串 | `"anthropic"` | `"anthropic"` | 模型提供方。代码里只有 `AnthropicClient` 这一个客户端。 |
| `model` | 字符串 | `"claude-opus-5-5"` | 任意字符串 | 该角色每次请求使用的模型名。只有默认模型有内置单价（[`agents/llm.py`](../../../src/growbridge/agents/llm.py) 的 `DEFAULT_PRICE`）；换成其他模型时必须同时设置 `input_per_mtok` 和 `output_per_mtok`，否则加载时被拒绝。 |
| `effort` | 字符串 | `"medium"` | `low`、`medium`、`high`、`xhigh`、`max` | 每次请求以 `output_config.effort` 发送。 |
| `max_tokens` | 整数 | `16000` | 256 到 64000 | 每次请求的 `max_tokens`。 |
| `max_calls` | 整数 | `20` | 不小于 1 | 该角色一次运行最多调用模型的次数（[`agents/loop.py`](../../../src/growbridge/agents/loop.py) 里 `run_agent` 的 `max_turns`）。达到上限时运行以 `max_turns` 结束，任务转为 `needs_attention`。项目调用预算（[`agents/budget.py`](../../../src/growbridge/agents/budget.py)）同时生效。 |
| `max_seconds` | 数字或不设置 | 不设置 | 大于 0，不超过 3600 | 该角色一次运行的墙钟秒数上限。到点后，当前这一轮剩下的工具调用以 `time_limit` 拒绝、不再执行（正在执行的那一个会做完；角色在本机完成的交付，比如文献卡片或计划草稿，仍然执行），不再发起模型调用，运行以 `time_limit` 结束，任务转为 `needs_attention`（但需要交付物的角色如果已经交付，则视为完成）；不设置表示不限。回放不读时钟，而是在录制的运行结束的那次模型调用处结束；记录里因 `time_limit` 被拒的工具调用，回放时同样拒绝、不会执行。 |
| `tools` | 字符串列表 | `[]` | 该角色的工具名（见[接口参考](API-Reference.md#模型角色的工具)） | 收窄该角色可用的工具。为空表示角色允许的全部工具。写入控制类工具或其他角色的工具，角色运行时会以 `model_role` 被拒绝，任务转为 `needs_attention`。 |
| `data` | 字符串列表 | `[]` | 任意字符串 | 加载时会校验，但没有代码读取它：它不限制角色能读到什么。 |
| `input_per_mtok` | 数字或不设置 | 不设置 | 不小于 0 | `model` 每百万输入 token 的价格（美元），用于费用预算。要和 `output_per_mtok` 一起设置。`model` 不是默认模型时必填。 |
| `output_per_mtok` | 数字或不设置 | 不设置 | 不小于 0 | `model` 每百万输出 token 的价格（美元）。要和 `input_per_mtok` 一起设置。 |

设置引导会读取 `[roles.guide]` 条目；没有它时引导用 `low` 推理强度和 8192 的 `max_tokens`。引导的每次模型调用最长 90 秒，不重试。引导不是调度器的角色，永远不会作为任务运行。

调度器读取的角色名是 `orchestrator`、`planner`、`researcher`、`auditor` 和 `literature`（[`agents/tools.py`](../../../src/growbridge/agents/tools.py) 的 `ROLE_TOOLS`）。其他键能通过校验，但会被忽略。只要 `roles` 里有一个键，没有列出的角色就按上表的默认值运行，监察 Agent 除外：它的默认值是默认模型，每次监察最多 8 次模型调用（`AUDIT_MAX_CALLS`）；`[roles.auditor]` 只覆盖它写出的字段，没写 `max_calls` 的条目仍保留 8 次。文献 Agent 的默认值是默认模型，每次运行最多 40 次模型调用、600 秒（`LITERATURE_MAX_CALLS`、`LITERATURE_MAX_SECONDS`）；`[roles.literature]` 同样只覆盖它写出的字段（空条目，或只写 `effort` 的条目，仍保留 40 次调用和 600 秒）（[`runtime_agents.py`](../../../src/growbridge/runtime_agents.py) 的 `make_dispatcher` 和 `literature_role`）。

迁移：如果 `[roles.planner]` 的 `tools` 列表里写了已被移除的工具（`lookup_crop_conditions`、`search_and_verify_sources`、`propose_evidence_card`、`propose_evidence_relation`），规划 Agent 的每次运行都会以 `tool_not_allowed` 失败；请把这些名字从列表里删掉。

## `LiteratureLimits` 字段

共 6 个字段。`literature_limits` 里是一个 `LiteratureLimits`；值超出范围或有未列出的键，加载时会被拒绝。每个上限都按文献 Agent 的一次运行计算；超过上限的调用会以 `literature_run_limit` 被拒绝，运行继续。

| 字段 | 类型 | 默认值 | 允许的取值 | 作用 |
| --- | --- | --- | --- | --- |
| `web_searches_per_run` | 整数 | `5` | 1 到 20 | 一次运行最多做几次网页搜索（`search_web`）。失败的搜索也计数。 |
| `fetches_per_run` | 整数 | `15` | 1 到 50 | 一次运行最多抓取几次网页（`fetch_source`）。被拒绝的抓取也计数。 |
| `max_source_bytes` | 整数 | `20000000` | 100000 到 100000000 | 抓取的网页或 PDF 最大多少字节。更大的会以 `source_too_large` 被拒绝，什么也不存。 |
| `max_text_chars` | 整数 | `2000000` | 10000 到 10000000 | 一份来源最多保留多少字符的文本；更长的文本会被截断并标为 `truncated`。 |
| `page_chars` | 整数 | `8000` | 1000 到 20000 | `read_source` 每页的字符数，也是 `fetch_source` 返回的第一页的字符数。 |
| `fetch_timeout_seconds` | 数字 | `30` | 大于 0，最多 120 | 一次抓取最多用多少秒，跳转也算在内。 |

## 作业模板文件

`compute_templates_dir` 里的每个 `*.json` 文件是一个 `JobTemplate`（[`compute/backend.py`](../../../src/growbridge/compute/backend.py)）。`serve` 启动时逐个校验，第一个有错的文件会让它停下，并指出文件名。规则如下：

| 字段 | 规则 |
| --- | --- |
| `id`、`version` | 这一对在所有文件里必须唯一。同一个 `id` 的最新版本是实际运行的版本；被重试的尝试所用的版本已被取代时，重试会被拒绝。 |
| `script` | Slurm 批处理脚本。必须以 `#!` 开头，必须设置运行时限（`#SBATCH --time=...` 或 `-t`），让作业有界，且不能自己设置作业名（服务会加上 `gb-<尝试编号>`）。参数只以 `DIAGRI_PARAM_<NAME>` 传入，输入以 `DIAGRI_INPUT_<NAME>` 传入；结果写进 `DIAGRI_OUTPUT_DIR`。 |
| `parameters` | 名字必须能用作环境变量名。`kind` 是 `int`、`float`、`str` 或 `bool`。数值可以有 `minimum` 和 `maximum`，浮点数必须是有限的。`str` 必须列出 `choices`，或者声明 `pattern`：整个取值都要匹配的正则表达式。`max_length` 可以进一步限制长度；任何文本都不超过 1000 个字符，含控制字符的值一律被拒绝。`default` 本身也要通过这些规则。没有 `default` 的参数是必填的。 |
| `max_cpu_hours`、`max_storage_gb` | 有限的数，0 或更大。这是一次尝试预留的量；接口不报告用量时，也按它计账。`max_storage_gb`（十进制 GB）同时是一次取回产物的上限：一个作业的产物合计最多这么多字节、最多 1000 个文件，否则在下载任何东西之前就拒绝取回；每次下载都被看着，文件一超过剩余额度就取消传输，已下载的文件会被删除（磁盘上可能短暂地多出一点，最多是链路在 0.25 秒内传送的量）。每个产物在 FirecREST 的列表里都必须带有大小，否则拒绝取回。 |
| `result_changing` | 参数名的列表，每个都必须存在。重试时改了其中之一，就开始新的分析版本。 |
| `max_retries` | 默认 2。 |

### Slurm 请求不能超过 `max_cpu_hours`

一次尝试按 `max_cpu_hours` 计账，所以作业可能用得更多的模板，在 `serve` 启动时就被拒绝，提交时还会再查一次（[`compute/slurm_request.py`](../../../src/growbridge/compute/slurm_request.py)）。检查的办法是把运行时限乘以 `#SBATCH` 行最多能要到的 CPU 数：

- `#SBATCH` 行只有写在第一条命令之前、并且 `#` 前面什么都没有时才算；其他的 `#SBATCH` 行 `sbatch` 会跳过。同一个选项写了多次，以最后一次为准。
- `sbatch` 还会从以 `#PBS` 或 `#BSUB` 开头的行读取选项，写在第一条命令之后也会读，并且会覆盖 `#SBATCH` 行。脚本里任何位置有这样的行，都会被拒绝。第一条命令之前有 `#SLURM` 行的脚本也会被拒绝，因为 `sbatch` 把它当作 `#SBATCH` 来读。如果注释要以这几个词开头，请在 `#` 后面加一个空格。
- 脚本必须写 `--time`。Slurm 会把运行时限向上取整到分钟。
- CPU 数由 `--nodes`（范围取最大值）、`--ntasks`、`--ntasks-per-node`、`--cpus-per-task` 和 `--gpus` 得出。一个都没写时是 1 个 CPU。没写 `--nodes` 时，`--gpus` 按每个 GPU 最多一个节点计算。用 GPU 的作业必须写 `--cpus-per-task`。`--gpus-per-task` 必须和 `--ntasks` 一起写，但不能和 `--gpus-per-node` 或 `--gres` 里的 GPU 一起写；这时请改用 `--ntasks-per-node`。
- 光看脚本无法确定用量上限的选项会被拒绝，并指出选项名：`--array`、`--requeue`、`--exclusive`、`--reboot`、`--core-spec`、`--thread-spec`、`--nodelist`、`--nodefile`、`--spread-job`、`--mincpus`、`--cpus-per-gpu`、`--gpus-per-socket`、`--ntasks-per-gpu`、`--ntasks-per-core`、`--ntasks-per-socket`、`--tres-per-task`、`--hint`、`--extra`（Slurm 22.05 及更早的版本把它当作 `--extra-node-info`）、`--extra-node-info`、`--sockets-per-node`、`--cores-per-socket`、`--threads-per-core`、`--distribution=arbitrary`、`--dependency=expand`、`--constraint` 或 `--prefer` 里的节点数，以及异构作业。检查不认识的选项和缩写的选项名也会被拒绝。
- 影响用量的选项只接受下表里的写法。Slurm 还能读懂别的写法，但有些写法的实际含义比看上去要多（`--nodes=1-0` 表示没有上限），所以其他的值一律拒绝，拒绝信息会写明接受的写法。

| 选项 | 接受的写法 |
|---|---|
| `--nodes` | 一个数，或从小到大的范围：`2`、`1-4`。 |
| `--ntasks`、`--ntasks-per-node`（或 `--tasks-per-node`）、`--cpus-per-task` | 一个数：`4`。 |
| `--gpus`、`--gpus-per-node`、`--gpus-per-task` | 一个数，或一种 GPU 型号加一个数：`4`、`a100:4`。 |
| `--gres`（要 GPU 时） | `gpu:4` 或 `gpu:a100:4`，同一个值里不能再写别的。如果作业还要用 `--gres` 申请其他资源，GPU 请改用 `--gpus-per-node` 来写。 |
| `--mem`、`--mem-per-cpu`、`--mem-per-gpu` | 一个数，后面可以带 `K`、`M`、`G` 或 `T`：`16G`。 |
| `--time`、`--time-min` | 分钟数、`分:秒`、`时:分:秒`、`天-时`、`天-时:分` 或 `天-时:分:秒`。天数最多四位，其他各段最多五位。不能是 `0`，因为 `0` 表示不限时。 |

表里的数都是大于 0 的整数，最多九位，不带正负号，不带上面没列出的单位，也不以 0 开头。只有时间的各段可以是 0，或以 0 开头。GPU 型号以字母开头，只能包含字母、数字和 `_`。

只有集群才知道的情况不在检查之内，设 `max_cpu_hours` 时请留出余量：

- GPU 用量：`max_cpu_hours` 只算 CPU 小时，DiAGRI 不把 GPU 换算成计费单位。
- 整节点：有的分区不管脚本要多少，都按整个节点分配和计费。CSC 的文档说 Roihu 的 `medium` 和 `large` 就是这样；在这些分区上，请写明要节点的全部 CPU。分区还可能规定最少节点数，Slurm 可能把较小的作业提高到这个数。
- 内存：内存要得多，可能按更多的 CPU 计费，也可能让 Slurm 增加 CPU。CPU 数还可能向上取整到整个核心。
- 重跑：节点出故障后，或作业被更优先的作业抢占后，集群可能让它重新运行；写上 `#SBATCH --no-requeue` 可以避免这两种情况。
- 超时：集群可能允许作业超过时限继续运行（Slurm 配置里的 `OverTimeLimit`）。
- 集群上的提交设置：那里设置的 `SBATCH_*` 环境变量会覆盖 `#SBATCH` 行，提交插件也可能改动作业的申请。
- 脚本自己再提交的作业，以及让自己重新排队的作业（`scontrol requeue`）。

## `load` 做哪些检查

每个需要读配置的命令都会调用 `load`。CLI 不捕获这些错误，命令会带着回溯信息退出。

| 顺序 | 检查 | 不通过时的错误 |
| --- | --- | --- |
| 1 | 指定路径或默认路径上有这个文件（`~` 会展开）。 | `FileNotFoundError` |
| 2 | 文件是合法的 TOML。 | `tomllib.TOMLDecodeError` |
| 3 | 有 `data_dir`。 | `KeyError` |
| 4 | 每个字段符合上面两张表的类型、范围和模式，并且没有未知的键。`report_timezone` 是已知时区。使用非默认模型的角色写明了两个单价。本机设备空闲档位里的 `exhaust` 是 0 或不低于 `exhaust_min_level`。`autonomy_enabled` 只能和 `multi_user` 一起打开。 | `pydantic.ValidationError` |
| 5 | `pump_outlet`、`light_outlet`、`exhaust_outlet`、`fan_outlet` 是四个不同的编号。 | `ValueError: Each device must have a separate outlet` |

`load` 不读取模板文件，`serve` 在启动时检查它们。`load` 不检查这些：`data_dir`、`backup_dir` 和 `compute_templates_dir` 是否存在，`lan_bind` 和 `lan_port` 是否成对设置，`roles` 里的角色名，以及 `tools` 里的工具名。

## `initialize` 写入什么

`growbridge init --device DEVICE` 调用 `initialize`。它以 `0700` 权限创建上级目录，以 `0600` 权限创建文件。它从不覆盖：文件已存在就失败。它写入下面 11 个键，不写任何 DiAGRI 字段。

| 键 | 写入的值 |
| --- | --- |
| `device` | `--device` 参数 |
| `token` | 由 `secrets.token_urlsafe(32)` 新生成的随机值 |
| `data_dir` | `~/.local/share/spiderfarmer-growbridge`，写成绝对路径 |
| `controls_enabled` | `false`；带 `--enable-controls` 时为 `true` |
| `port` | `8766` |
| `max_pump_seconds` | `5` |
| `pump_cooldown_seconds` | `60` |
| `light_outlet` | `1` |
| `exhaust_outlet` | `2` |
| `fan_outlet` | `3` |
| `pump_outlet` | `4` |

## 从不写进文件的值

凭据从 `growbridge serve` 进程的环境变量读取，全部只在 DiAGRI 模式下起作用。向真实的 Telegram 和 SMTP 服务投递尚未验证，见[状态与已知限制](Status-and-Known-Limitations.md)。

| 变量 | 在哪里读取 | 是什么 | 规则 |
| --- | --- | --- | --- |
| 代码里没有写出变量名 | [`agents/llm.py`](../../../src/growbridge/agents/llm.py) 的 `AnthropicClient` | 模型凭据 | 客户端用不带参数的 `anthropic.AsyncAnthropic()` 创建，凭据由 SDK 从它自己的环境变量解析。测试里设置的是 `ANTHROPIC_API_KEY`。SDK 属于可选依赖 `agents`。客户端创建不了时，`serve` 记一条警告日志，发出 `model_client` 告警，然后在没有模型角色的情况下继续运行。 |
| `GROWBRIDGE_ROLE_TOKEN_<ROLE>` | [`cli.py`](../../../src/growbridge/cli.py) 的 `role_tokens_from_env` | 模型角色调用工作台路由时用的 Bearer 令牌。角色 ID 是后缀的小写形式。 | 至少 32 个字符，否则 `serve` 在启动任何东西之前就退出。空值会被忽略。 |
| `GROWBRIDGE_TELEGRAM_TOKEN` | [`runtime.py`](../../../src/growbridge/runtime.py) 的 `default_channels`，[`observer/channels.py`](../../../src/growbridge/observer/channels.py) 的 `TelegramChannel` | Telegram 机器人令牌 | 只有它和 `GROWBRIDGE_TELEGRAM_CHAT_IDS` 都设置了，才有 `telegram` 渠道。 |
| `GROWBRIDGE_TELEGRAM_CHAT_IDS` | `default_channels` | 接收通知的 chat ID | 用逗号分隔。 |
| `GROWBRIDGE_EMAIL_TO` | `default_channels` | 邮件通知的收件人 | 用逗号分隔。只有它和 `GROWBRIDGE_SMTP_HOST` 都设置了，才有 `email` 渠道。 |
| `GROWBRIDGE_SMTP_HOST` | `default_channels`，`observer/channels.py` 的 `_smtp_send` | SMTP 服务器 | 连接总是使用 STARTTLS。 |
| `GROWBRIDGE_SMTP_PORT` | `_smtp_send` | SMTP 端口 | 默认 `587`。 |
| `GROWBRIDGE_SMTP_USER` | `_smtp_send` | SMTP 登录名 | 不设置就不登录。 |
| `GROWBRIDGE_SMTP_PASSWORD` | `_smtp_send` | SMTP 密码 | 默认为空。 |
| `GROWBRIDGE_SMTP_FROM` | `_smtp_send` | 发件人地址（`From`） | 默认是 SMTP 登录名；没有登录名时是 `growbridge@localhost`。 |
| `FIRECREST_URL` | [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) 里的 `FirecrestBackend` | FirecREST API 的基础地址，例如 `https://api.roihu.csc.fi/v1`（FirecREST v2）。 | 属于"要么全配、要么都不配"的计算服务设置：这九项（这七个变量加 `compute_templates_dir`、`compute_member`）缺任何一项，计算服务都不会启动，日志只写缺了哪些名字，不写取值。 |
| `FIRECREST_TOKEN_URL` | [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) 里的 `FirecrestBackend` | 机器人账户的 OAuth 令牌地址，例如 `https://user-auth.csc.fi/idp/profile/oidc/token`。 | 属于"要么全配、要么都不配"的计算服务设置：这九项（这七个变量加 `compute_templates_dir`、`compute_member`）缺任何一项，计算服务都不会启动，日志只写缺了哪些名字，不写取值。 |
| `FIRECREST_CLIENT_ID` | [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) 里的 `FirecrestBackend` | CSC 机器人账户的客户端 ID（即账户名）。 | 属于"要么全配、要么都不配"的计算服务设置：这九项（这七个变量加 `compute_templates_dir`、`compute_member`）缺任何一项，计算服务都不会启动，日志只写缺了哪些名字，不写取值。 |
| `FIRECREST_CLIENT_SECRET` | [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) 里的 `FirecrestBackend` | 机器人账户的客户端密钥（即它的密码）。不写日志，不进错误信息，不出现在 `repr` 里。 | 属于"要么全配、要么都不配"的计算服务设置：这九项（这七个变量加 `compute_templates_dir`、`compute_member`）缺任何一项，计算服务都不会启动，日志只写缺了哪些名字，不写取值。 |
| `FIRECREST_SYSTEM` | [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) 里的 `FirecrestBackend` | Roihu 的子系统：只接受 `cpu` 或 `gpu`。 | 属于"要么全配、要么都不配"的计算服务设置：这九项（这七个变量加 `compute_templates_dir`、`compute_member`）缺任何一项，计算服务都不会启动，日志只写缺了哪些名字，不写取值。 |
| `FIRECREST_ACCOUNT` | [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) 里的 `FirecrestBackend` | 作业计费的 CSC 项目，例如 `project_2001234`。只允许字母、数字和 `_`。 | 属于"要么全配、要么都不配"的计算服务设置：这九项（这七个变量加 `compute_templates_dir`、`compute_member`）缺任何一项，计算服务都不会启动，日志只写缺了哪些名字，不写取值。 |
| `FIRECREST_WORKDIR` | [`compute/firecrest.py`](../../../src/growbridge/compute/firecrest.py) 里的 `FirecrestBackend` | 远端工作目录的绝对路径，每个作业在其下有自己的 `gb-<尝试编号>` 目录，例如 `/scratch/project_2001234/diagri`。不能含 `..`。 | 属于"要么全配、要么都不配"的计算服务设置：这九项（这七个变量加 `compute_templates_dir`、`compute_member`）缺任何一项，计算服务都不会启动，日志只写缺了哪些名字，不写取值。 |

两个渠道都没有配置时，不会有任何通知入队。告警照常记录，`GET /wb/alerts` 可以看到，运行时启动时还会发出一条 `notify_unconfigured` 警告级告警（[`runtime.py`](../../../src/growbridge/runtime.py) 的 `build_runtime` 和 `Runtime.start`）。

## 冻结读数门槛（`SafetyConfig.frozen`）

它不在配置文件里：门槛是已批准安全配置的一个字段 `SafetyConfig.frozen`，类型是 [`archive/models.py`](../../../src/growbridge/archive/models.py) 里的 `FrozenCheck`。它和其余安全限值一起由人批准（`POST /wb/safety/approve`），工作台的安全页会显示。观察者会标出读数持续完全不变、超过门槛的传感器。

| 字段 | 类型 | 默认值 | 校验 | 作用 |
| --- | --- | --- | --- | --- |
| `minutes` | 传感器名到数字的字典 | `{"temp": 120, "humi": 60, "co2": 60, "tempSoil": 240}`（`DEFAULT_FROZEN_MINUTES`，每份配置各拿一份副本） | 每个值必须大于 0 且不超过 1440（`0`、负数、NaN、无穷大和超过 1440 的值都会被拒绝）。允许空字典，意思是不检查任何传感器。批准时，设备没有的传感器名会被拒绝（`approval_invalid`）；AC5 有 `temp`、`humi`、`vpd`、`co2`、`ppfd` 和 `tempSoil`。拼错的名字因此不会悄悄关掉某项检查。 | 传感器读数保持不变多少分钟后算冻结。没有写在里面的传感器不检查。 |
| `max_gap_seconds` | 数字 | `600` | 大于 0 且不超过 3600（NaN、无穷大和更大的值会被拒绝）。 | 两次读数之间最长多少秒的空档，仍算同一段不间断的相同读数。 |

没有批准过安全配置时，门槛用上面的默认值。这个字段出现之前存下来的安全配置没有 `frozen`，读出来时用默认值。

## 没有对应配置项的功能

| 功能 | 代码里的现状 |
| --- | --- |
| 外部心跳（`ExternalMonitor`、`HeartbeatChannel`） | `Settings` 里没有字段，由环境变量 `GROWBRIDGE_HEARTBEAT_HOST_URL` 和 `GROWBRIDGE_HEARTBEAT_RUN_URL` 设置。两个都设或者都不设：只设一个，`serve` 拒绝启动；都不设，发出警告 `monitor_unconfigured`。URL 是机密，不会写进日志。见[通知、日报与备份](Notifications-Reports-and-Backup.md)。 |
| 计算服务（`ComputeService`） | 由 `compute_templates_dir`、`compute_member` 和七个 `FIRECREST_*` 环境变量设置，要么全配、要么都不配。全配：`serve` 在 `FirecrestBackend` 上创建计算服务。都不配：没有计算服务。配了一部分：没有计算服务，日志里警告缺了哪些名字。模板有错、没装 `pyfirecrest`，或 `FIRECREST_SYSTEM`、`FIRECREST_ACCOUNT`、`FIRECREST_WORKDIR` 无效，都会让 `serve` 启动失败。没有对真实的 CSC 服务验证过；见[状态与已知限制](Status-and-Known-Limitations.md)。 |
| 告警规则 | `Settings` 里没有字段。`runtime.py` 的 `DEFAULT_ALERT_RULES` 是空的。 |
| 操作员账号 | 由 `growbridge operator add` 存进 `data_dir`，不在配置文件里。 |

## 多用户

`multi_user = true`（且 `auto_research = true`）时，每个操作员有一个角色：`user` 或 `admin`（第一个管理员用 `growbridge operator add --admin` 创建）。操作员在控制台的「温室」页锁定温室；项目归创建它的人；动一个阶段既要是项目所有者，又要锁着这个阶段的温室。操作员只看到自己的项目、阶段、告警和回执；管理员看到全部，紧急时可以暂停或停止任何阶段，管理账号、强制释放温室，并把无人负责的项目转给别人。植物是使用者自带、用完搬走的：锁定人要先确认植物已经搬走才能释放温室。释放时交还养护规则；此后这个温室没有当前阶段，读数不再记入任何实验，旧项目也不再生成日报。温室还没启动过阶段、或已释放时（包括别人锁定之后、他的阶段启动之前；轮次中止或交付但没释放的不算，植物可能还在舱里），执行器把设备保持在这个温室的 `idle` 档位（如果配置了）：保护规则优先，从不写水泵，断连或重启后会补上。在控制器上手动改过的设置要到下次重启才会被改回。设计见 [`docs/superpowers/specs/2026-11-16-multi-user-locks-design.md`](../../superpowers/specs/2026-11-16-multi-user-locks-design.md)、[`docs/superpowers/specs/2026-11-24-empty-chamber-handover-design.md`](../../superpowers/specs/2026-11-24-empty-chamber-handover-design.md)。

**在已有部署上打开。** 先用 `growbridge operator add --admin <名字>` 创建第一个管理员。打开之前建的项目都没有所有者：只有管理员能看到，任何人都不能操作，直到管理员把它转出（「管理」页，或 `POST /wb/admin/projects/{project_id}/owner`）；转移要求项目没有未结束的阶段。升级时还开着的告警也没有归属：只给管理员看，其中一部分会带着归属再出现一次，所以会收到一轮重复通知。

```toml
multi_user = true

[[greenhouses]]
id = "gh-01"
name = "温室 1"
device_id = "SF-GGS-PS5"
idle = { light = 0, exhaust = 25, fan = 0 }
```

## 示例

最小的仅桥接模式配置。控制保持关闭。

```toml
device = "YOUR_SCANNED_ADDRESS"
token = "REPLACE_WITH_AT_LEAST_24_CHARACTERS"
data_dir = "/absolute/path/to/data"
```

最小的 DiAGRI 配置：两个入口、备份，以及都用默认值的模型角色。

```toml
device = "YOUR_SCANNED_ADDRESS"
token = "REPLACE_WITH_AT_LEAST_24_CHARACTERS"
data_dir = "/absolute/path/to/data"
controls_enabled = true
auto_research = true
lan_hosts = ["YOUR_PI_LAN_ADDRESS"]
lan_bind = "YOUR_PI_LAN_ADDRESS"
lan_port = 8767
overlay_hosts = ["YOUR_PI_OVERLAY_NAME"]
backup_dir = "/absolute/path/to/backup"

[roles.orchestrator]

[roles.planner]

[roles.researcher]

[roles.literature]
```

## 另见

- [CLI 参考](CLI-Reference.md)
- [HTTP、工作台与 MCP 接口](API-Reference.md)
- [启用 DiAGRI](Enable-DiAGRI.md)
- [通知、日报与备份](Notifications-Reports-and-Backup.md)
- [术语表](Glossary.md)
