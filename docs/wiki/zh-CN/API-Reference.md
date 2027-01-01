# HTTP、工作台与 MCP 接口

[English](../en/API-Reference.md)

这一页写给用程序调用 DiAGRI 的开发者和操作员。它列出桥接 HTTP 路由、工作台路由、两种模式下的 MCP 工具，以及每个模型角色的工具。

本页说的"仅桥接模式"指 `auto_research = false`。拒绝码的含义见[拒绝码与事件类型](Denial-Codes-and-Events.md)。这些表格是对照代码和测试核对的，而测试只在模拟的 AC5 上运行，见[状态与已知限制](Status-and-Known-Limitations.md)。

操作员通过下面的工作台路由创建项目、研究协议和研究轮次，设置项目的调用预算，并创建编排 Agent 的第一个任务；[运行一轮研究](Run-a-Research-Round.md)按顺序演示了这些请求。CLI 命令和模型工具都做不了这些事。`growbridge simulate` 直接做同样的服务调用，位置在 [`runtime.py`](../../../src/growbridge/runtime.py) 的 `_design_and_start`。`WorkflowService` 还有 `switch_run_sheet` 和 `revoke_approval` 两个方法，没有任何路由、命令或工具调用它们。

## 监听

| 监听 | 地址 | 模式 | 提供什么 |
| --- | --- | --- | --- |
| 回环 | `127.0.0.1:<port>` | 两种模式 | 桥接路由；DiAGRI 模式下还有工作台路由。从这个端口进来、`Host` 在 `overlay_hosts` 里的请求属于覆盖网络入口。 |
| 局域网 | `<lan_bind>:<lan_port>` | DiAGRI 模式，且两个字段都已设置 | 同一个应用。从这个端口进来、`Host` 在 `lan_hosts` 里的请求属于局域网入口。 |

请求的 `Host` 必须是 `localhost`、`127.0.0.1`，或者在 DiAGRI 模式下是 `lan_hosts`、`overlay_hosts` 里的地址；否则在进入任何路由之前就返回 400。

## 桥接 HTTP API

来源：[`api.py`](../../../src/growbridge/api.py) 的 `create_app`。共 14 个路由和一个静态挂载。

| 认证方式 | 含义 |
| --- | --- |
| 无 | 不需要凭据。 |
| 令牌 | 请求头 `Authorization: Bearer <token>`，`token` 取自配置文件。 |
| 令牌或会话 | 带上面的令牌请求头；没有 `Authorization` 请求头时，用 Cookie `growbridge_session`，这时除 `GET` 和 `HEAD` 以外的方法还需要允许的 `Origin` 和请求头 `X-GrowBridge-UI: 1`。 |

| 方法 | 路径 | 认证方式 | 输入 | 返回 | DiAGRI 模式下 |
| --- | --- | --- | --- | --- | --- |
| `GET` | `/` | 无 | 无 | 控制台页面 `index.html`。 | 不变 |
| 挂载 | `/assets` | 无 | 文件路径 | [`web/`](../../../src/growbridge/web) 下的静态文件。 | 不变 |
| `POST` | `/ui/session` | 令牌 | 无 | `code` 和 `expires_in`（60）。code 只能用一次。 | 不变 |
| `POST` | `/ui/session/redeem` | 无；但 `Origin` 必须在允许范围内 | 请求体 `code`（20 到 100 个字符） | `{"connected": true}`，并设置 Cookie `growbridge_session`（HttpOnly、SameSite=Strict、12 小时）。 | 不变；入口地址也算允许的来源 |
| `POST` | `/ui/logout` | 令牌或会话 | 无 | `{"connected": false}`。撤销会话并删除 Cookie。 | 不变 |
| `GET` | `/ui/settings` | 令牌或会话 | 无 | `stale_seconds`、`max_pump_seconds`、`pump_cooldown_seconds`、`pump_ready_at`、`retention_days`。 | 不变 |
| `GET` | `/health` | 令牌或会话 | 无 | `connected`、`protocol_version`、`controls_enabled`、`pump_off_unconfirmed`、`last_sample_at`、`age_seconds`、`stale`、`last_error`、`outlet_mapping`。 | 不变 |
| `GET` | `/status` | 令牌或会话 | 查询参数 `refresh`（布尔，默认 `false`） | `health`、`data`、`system`。带 `refresh` 时先向设备查询一次。 | 不变 |
| `GET` | `/history` | 令牌或会话 | 查询参数 `hours`（大于 0，不超过 168，默认 24）、`limit`（1 到 2000，默认 500） | `samples`：由 `timestamp` 和 `data` 组成的列表。 | 不变 |
| `GET` | `/history/series` | 令牌或会话 | 查询参数 `hours`（同上）、`points`（2 到 2000，默认 600） | `samples`、`window`、`total_samples`、`downsampled`。 | 不变 |
| `GET` | `/activity` | 令牌或会话 | 查询参数 `limit`（1 到 100，默认 20） | `operations`：由 `request_id`、`action`、`params`、`state`、`requested_at` 组成的列表。 | 不变 |
| `GET` | `/history/export.csv` | 令牌或会话 | 查询参数 `hours`（同上） | 文件 `growbridge-history.csv`：`timestamp_utc`、六个传感器列、`outlet_1_on` 到 `outlet_5_on`、`light_level`、`exhaust_level`、`fan_level`。 | 不变 |
| `POST` | `/control/{device}` | 令牌或会话 | 路径参数 `device`：`light`、`exhaust` 或 `fan`；请求体 `request_id`、`level`（整数 0 到 100；风扇是 0 到 10） | 一张回执：`request_id`、`action`、`completed_at` 和确认后的状态。 | 拒绝：403 |
| `POST` | `/outlet` | 令牌或会话 | 请求体 `request_id`、`number`（1 到 5）、`on`（布尔） | 同上的回执。 | 拒绝：403 |
| `POST` | `/pump` | 令牌或会话 | 请求体 `request_id`、`seconds`（大于 0，不超过 60，且不超过 `max_pump_seconds`） | 同上的回执。 | 拒绝：403 |

`request_id` 长度 8 到 100 个字符，只能用字母、数字、`_` 和 `-`。请求体里有未知字段会被拒绝。DiAGRI 模式下，三个写入路由在检查请求体之前就被拒绝，detail 是 `Device writes go through the workbench`。

| 状态码 | 什么情况 |
| --- | --- |
| 401 | 没带令牌或令牌不对（`Authentication required`）；没有有效会话（`Open the dashboard with growbridge dashboard to connect`）；code 已用过或已过期。 |
| 403 | `Origin` 不在允许范围内；缺少请求头 `X-GrowBridge-UI`；在 DiAGRI 模式下调用写入路由。 |
| 404 | `device` 不是 `light`、`exhaust` 或 `fan`。 |
| 409 | 请求被桥接层拒绝或执行失败（`BridgeError`），例如控制未开启、数据过期、水泵冷却未结束，或 `request_id` 被用于不同的参数。响应体是 `{"detail": "<message>", "code": <代码或 null>, "reason": <原因或 null>, "params": {}}`；`detail` 仍是字符串，`code`、`reason` 和 `params` 见工作台错误表后面对错误体字段的说明（`PumpOffUnconfirmed` 错误是 `interlock` / `pump_unconfirmed`，`params` 为 `{"device_id": null}`，因为桥接层在这里不知道设备；其余的 `code`、`reason` 为 `null`，`params` 为 `{}`）。 |
| 413 | 请求体超过 `max_request_body_bytes`（默认 1 MiB）。所有路由都适用，工作台的路由也一样；它在主机检查之后、登录检查之前进行，所以没带令牌时也是这个回答。声明的 `Content-Length` 超过上限时不读请求体直接拒绝；其他请求体边收边计数。响应体是 `{"detail": "Request body is larger than <limit> bytes", "code": "param", "reason": "body_too_large", "params": {"limit_bytes": <limit>}}`，并关闭连接（`Connection: close`）。 |
| 422 | 请求体或查询参数没有通过校验。请求里的 NaN 或无穷大会以文本形式回显，例如 `"nan"`。接收密钥的路由（这里是 `POST /ui/session/redeem`）不会重复所发送的内容：它的错误里没有 `input`。 |
| 429 | 已有 64 个 code 在等待，或已有 64 个会话。 |

## 工作台路由

工作台是 DiAGRI 模式下操作员使用的 HTTP 接口：`/wb` 下的一组 JSON 路由，由 [`workbench/api.py`](../../../src/growbridge/workbench/api.py) 的 `create_workbench` 构建，只在 `auto_research = true` 时挂载。发起和掌控一轮研究的路由在 [`workbench/rounds.py`](../../../src/growbridge/workbench/rounds.py) 里。操作员控制台是 `/workbench` 下的一个网页，只调用这些路由（见[启用 DiAGRI](Enable-DiAGRI.md)）；`web/workbench/` 之外的 `web/` 文件是桥接控制台。共 100 个路由；打开 `multi_user` 时再多 21 个（见[多用户路由](#多用户路由)），再打开 `autonomy_enabled` 时又多 1 个。[`workbench/reads.py`](../../../src/growbridge/workbench/reads.py)、[`workbench/environment.py`](../../../src/growbridge/workbench/environment.py) 和 [`workbench/rulebook.py`](../../../src/growbridge/workbench/rulebook.py) 里的十个读取路由（`/wb/safety`、`/wb/inbox`、`/wb/projects`、`/wb/projects/{project_id}`、阶段的读数、测量和历史，以及 `/wb/environment`、`/wb/capabilities` 和 `/wb/rulebook`）总是挂载：没有传入的服务，[`workbench/reads.py`](../../../src/growbridge/workbench/reads.py) 在待办里直接略过。其中两个告警路由只在传入告警簿时才存在，预算、目标和处置任务的路由（[`workbench/model_tasks.py`](../../../src/growbridge/workbench/model_tasks.py)）只在传入任务板和调用预算时才存在，三个分析路由（[`workbench/analysis.py`](../../../src/growbridge/workbench/analysis.py)）只在传入确认性分析运行器时才存在，两个留出集路由（[`workbench/holdouts.py`](../../../src/growbridge/workbench/holdouts.py)）只在传入留出数据登记时才存在，两个结果导出路由（[`workbench/export.py`](../../../src/growbridge/workbench/export.py)）只在传入档案时才存在，十一个引导路由（[`workbench/guide.py`](../../../src/growbridge/workbench/guide.py) 和 [`workbench/guide_draft.py`](../../../src/growbridge/workbench/guide_draft.py)）只在传入引导记录库时才存在。运行时总是全部都传。

| 调用方 | 凭据 | 检查 |
| --- | --- | --- |
| 操作员 | Cookie `growbridge_operator`，由 `POST /wb/login` 设置：HttpOnly、SameSite=Strict、路径 `/wb`、8 小时，在覆盖网络入口上带 `Secure`。 | 请求必须从已登记的入口进来，并且是会话建立时的那个入口。除 `GET`、`HEAD`、`OPTIONS` 以外的方法，还需要一个在允许范围内、并且和请求的 `Host` 一致的 `Origin`，以及请求头 `X-GrowBridge-UI: 1`。恢复编号一变，会话就失效。 |
| 模型角色 | 请求头 `Authorization: Bearer <role token>`。令牌来自 `GROWBRIDGE_ROLE_TOKEN_<ROLE>`。 | 不要求入口，也不检查 `Origin`。只要带了这个请求头，就不再看 Cookie。仅桥接模式的 `token` 在这里不被接受。 |

表中的"重新认证"指最近 8 小时内的重新认证：操作员在 `REAUTH_SECONDS`（8 小时，见 [`workflow/permissions.py`](../../../src/growbridge/workflow/permissions.py)）内登录过，或调用过 `POST /wb/reauth`。这正好是一次会话的长度，所以一次登录在整个会话期间都覆盖这些路由，不会再要密码；会话结束后操作员重新登录即可。模型角色照旧被拒绝（`model_role`）。关泵、设备交还以及不带 `renew_approval` 的阶段交还都不检查重新认证；带 `renew_approval` 时阶段交还会检查，登录同样算数，也不会要密码。请求体里下文没有列出的字段会被丢弃，所以请求体无法声明身份、权限或入口。

凡是需要操作员的路由，都可能返回 `session`、`entry` 和 `model_role`。最后一列列出该路由另外可能返回的拒绝码。"授予类拒绝码"指 `host_unregistered`、`right_held` 和 `scope`，在控制服务授予写入权时产生。"写入类拒绝码"指 `controls_disabled`、`host_unregistered`、`right_invalid`、`scope`、`unsettled`、`interlock`、`not_connected`、`stale` 和 `request_id_reused`，在控制服务受理动作时产生。

| 方法 | 路径 | 谁可以调用 | 入口 | 重新认证 | 其他拒绝码 |
| --- | --- | --- | --- | --- | --- |
| `POST` | `/wb/login` | 持有操作员名字和密码的任何人 | 局域网、覆盖网络 | 否 | 只有 `entry`、`session`、`locked` |
| `POST` | `/wb/logout` | 操作员 | 局域网、覆盖网络 | 否 | 无 |
| `POST` | `/wb/reauth` | 操作员 | 局域网、覆盖网络 | 否 | `locked` |
| `GET` | `/wb/me` | 操作员、角色令牌 | 局域网、覆盖网络 | 否 | 只有 `session`、`entry` |
| `GET` | `/wb/me/events` | 操作员 | 局域网、覆盖网络 | 否 | 无 |
| `POST` | `/wb/stages/{stage_id}/approve` | 操作员 | 局域网、覆盖网络 | 是 | `reauth_required`、`state`、`approval_invalid` |
| `POST` | `/wb/stages/{stage_id}/start` | 操作员 | 局域网、覆盖网络 | 否 | `state`、`approval_invalid`、`safety_conflict`、`interlock`、授予类拒绝码 |
| `POST` | `/wb/stages/{stage_id}/pause` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `POST` | `/wb/stages/{stage_id}/resume` | 操作员 | 局域网、覆盖网络 | 是 | `reauth_required`、`state`、`approval_invalid`、`interlock`、`not_connected`、授予类拒绝码 |
| `POST` | `/wb/stages/{stage_id}/stop` | 操作员 | 局域网、覆盖网络 | 否 | `state`、授予类拒绝码 |
| `POST` | `/wb/stages/{stage_id}/takeover` | 操作员 | 局域网、覆盖网络 | 是 | `reauth_required`、`state`、授予类拒绝码 |
| `POST` | `/wb/stages/{stage_id}/handback` | 操作员 | 局域网、覆盖网络 | 否（带 `renew_approval` 时是） | `reauth_required`、`state`、`approval_invalid`、`controls_disabled`、`interlock`、`not_connected`、授予类拒绝码 |
| `POST` | `/wb/stages/{stage_id}/onsite-check` | 操作员 | 局域网、覆盖网络 | 否 | `state`、授予类拒绝码 |
| `POST` | `/wb/drafts/run-sheet` | 操作员、planner 的角色令牌 | 局域网、覆盖网络 | 否 | 只有 `session`、`entry`、`state`，其他角色的令牌得到 `model_role` |
| `POST` | `/wb/manual/{channel}` | 操作员 | 局域网、覆盖网络 | 否 | `pump_on_forbidden`、`state`、写入类拒绝码 |
| `POST` | `/wb/irrigation` | 操作员 | 仅局域网 | 否 | `entry`（不在局域网入口上）、`state`、`cooldown`、写入类拒绝码 |
| `POST` | `/wb/pump/off` | 操作员（多用户时：温室的持有者或管理员） | 局域网、覆盖网络 | 否 | `not_lock_holder`、`state`（未知或非本机设备）、`controls_disabled`、`host_unregistered`、`unsettled`（仅在启动未完成时）、`not_connected`、`right_invalid`（排队时被作废）、`request_id_reused` |
| `POST` | `/wb/stages/{stage_id}/manual-tasks` | 操作员 | 局域网、覆盖网络 | 否 | `scope`（没有这次任务）、`state`（阶段未开始，或离到期还有一小时以上）、`param`（`done_at`） |
| `POST` | `/wb/stages/{stage_id}/manual-tasks/irrigate` | 操作员 | 仅局域网 | 否 | `entry`（不在局域网入口上）、`scope`（不是计划内浇水）、`state`（阶段不在 `running`、未到期、已过截止时间、已完成，或这次任务已经开过泵）、`cooldown`、写入类拒绝码 |
| `POST` | `/wb/measurements` | 操作员 | 局域网、覆盖网络 | 否 | `scope`、`param` |
| `POST` | `/wb/safety/approve` | 操作员 | 局域网、覆盖网络 | 是 | `reauth_required`、`not_lock_holder`、`host_unregistered`、`state` |
| `GET` | `/wb/stages/{stage_id}` | 操作员、角色令牌 | 局域网、覆盖网络 | 否 | 只有 `session`、`entry`、`state`，打开 `multi_user` 时角色令牌得到 `model_role` |
| `GET` | `/wb/experiments/{experiment_id}/variables` | 操作员、角色令牌 | 局域网、覆盖网络 | 否 | 只有 `session`、`entry`、`scope`，打开 `multi_user` 时角色令牌得到 `model_role` |
| `GET` | `/wb/receipts/{request_id:path}` | 操作员、角色令牌 | 局域网、覆盖网络 | 否 | 只有 `session`、`entry`，打开 `multi_user` 时角色令牌得到 `model_role` |
| `GET` | `/wb/alerts` | 操作员、角色令牌 | 局域网、覆盖网络 | 否 | 只有 `session`、`entry`，打开 `multi_user` 时角色令牌得到 `model_role` |
| `POST` | `/wb/alerts/{event_id}/read` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/devices/{device_id}/notes` | 操作员 | 局域网、覆盖网络 | 否 | `state`（不是本机设备）、`not_lock_holder` |
| `POST` | `/wb/devices/{device_id}/notes` | 操作员 | 局域网、覆盖网络 | 否 | `state`（不是本机设备）、`not_lock_holder` |
| `POST` | `/wb/guide/sessions` | 操作员 | 局域网、覆盖网络 | 否 | `state`（项目不存在） |
| `GET` | `/wb/guide/sessions/{session_id}` | 操作员 | 局域网、覆盖网络 | 否 | `state`（会话不存在） |
| `GET` | `/wb/guide/sessions/{session_id}/steps/{step}` | 操作员 | 局域网、覆盖网络 | 否 | `state`（会话不存在） |
| `POST` | `/wb/guide/sessions/{session_id}/steps/{step}/choose` | 操作员 | 局域网、覆盖网络 | 否 | `state`（会话不存在、`guide_not_owner`）、`param`（`guide_answer_invalid`） |
| `POST` | `/wb/guide/sessions/{session_id}/steps/{step}/reopen` | 操作员 | 局域网、覆盖网络 | 否 | `state`（会话不存在、`guide_not_owner`） |
| `GET` | `/wb/guide/sessions/{session_id}/review` | 操作员 | 局域网、覆盖网络 | 否 | `state`（会话不存在） |
| `GET` | `/wb/guide/sample-size` | 操作员 | 局域网、覆盖网络 | 否 | `param`（`guide_answer_invalid`） |
| `POST` | `/wb/guide/sessions/{session_id}/saved` | 操作员 | 局域网、覆盖网络 | 否 | `state`（会话或协议不存在、`guide_not_owner`） |
| `POST` | `/wb/guide/sessions/{session_id}/draft` | 操作员 | 局域网、覆盖网络 | 否 | `state`（会话不存在、`guide_not_owner`、`guide_model_off`、`guide_draft_running`）、`param`（`guide_answer_invalid`） |
| `POST` | `/wb/guide/sessions/{session_id}/accept` | 操作员 | 局域网、覆盖网络 | 否 | `state`（会话不存在、`guide_not_owner`、`guide_draft_stale`）、`param`（`guide_answer_invalid`） |
| `POST` | `/wb/guide/sessions/{session_id}/lookup` | 操作员 | 局域网、覆盖网络 | 否 | `state`（会话不存在、`guide_not_owner`、`guide_lookup_off`） |
| `POST` | `/wb/projects` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `POST` | `/wb/protocols` | 操作员 | 局域网、覆盖网络 | 否 | `state`、`param` |
| `POST` | `/wb/rounds` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/rounds/{round_id}` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/rounds/{round_id}/report` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/rounds/{round_id}/export` | 操作员 | 局域网、覆盖网络 | 否 | `state`、`snapshot_incomplete` |
| `POST` | `/wb/rounds/{round_id}/choice` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `POST` | `/wb/rounds/{round_id}/evidence` | 操作员 | 局域网、覆盖网络 | 否 | `state`（未交付、报告不可用、已转过、没有结论）、`param` |
| `POST` | `/wb/rounds/{round_id}/abort` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/stages/{stage_id}/run-sheet` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `POST` | `/wb/projects/{project_id}/budget` | 操作员 | 局域网、覆盖网络 | 是 | `reauth_required`、`state` |
| `POST` | `/wb/goals` | 操作员 | 局域网、覆盖网络 | 否 | `budget`、`state` |
| `GET` | `/wb/projects/{project_id}/conversation` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/projects/{project_id}/agents` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/projects/{project_id}/events` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/projects/{project_id}/model-actions` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `POST` | `/wb/projects/{project_id}/model-actions/{action_id}/review` | 操作员 | 局域网、覆盖网络 | 否 | `state`、`param` |
| `POST` | `/wb/projects/{project_id}/model-actions/{action_id}/undo` | 操作员 | 局域网、覆盖网络 | 否 | `state`、`not_lock_holder`、`scope`、`unavailable`、`param`、`model_role`（非模拟驱动） |
| `POST` | `/wb/projects/{project_id}/deviations/{deviation_id}/approve` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `POST` | `/wb/projects/{project_id}/chambers/{device_id}/takeover` | 操作员 | 局域网、覆盖网络 | 是 | `reauth_required`、`state`、`not_lock_holder` |
| `POST` | `/wb/projects/{project_id}/chambers/{device_id}/handback` | 操作员 | 局域网、覆盖网络 | 否 | `state`、`not_lock_holder` |
| `GET` | `/wb/projects/{project_id}/harness` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `POST` | `/wb/projects/{project_id}/harness` | 操作员 | 局域网、覆盖网络 | 否 | `state`、`param`、`model_role`（无条件禁止 L3；非模拟真机禁止 L1/L2） |
| `POST` | `/wb/tasks/{task_id}/end` | 操作员 | 局域网、覆盖网络 | 是 | `reauth_required`、`state` |
| `POST` | `/wb/tasks/{task_id}/retry` | 操作员 | 局域网、覆盖网络 | 是 | `reauth_required`、`budget`、`state` |
| `POST` | `/wb/protocols/{protocol_id}/analysis` | 操作员 | 局域网、覆盖网络 | 是 | `reauth_required`、`state`、`script_hash`、`param` |
| `GET` | `/wb/protocols/{protocol_id}/analysis` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `POST` | `/wb/analysis/runs` | 操作员 | 局域网、覆盖网络 | 是 | `reauth_required`、`state`、`scope`、`snapshot_incomplete`、`already_run`、`sandbox_unavailable` |
| `POST` | `/wb/holdouts` | 操作员 | 局域网、覆盖网络 | 是 | `reauth_required`、`scope`、`state`、`batches`、`param` |
| `GET` | `/wb/holdouts` | 操作员 | 局域网、覆盖网络 | 否 | `scope` |
| `POST` | `/wb/evidence` | 操作员 | 局域网、覆盖网络 | 否 | `param`（卡片没有通过目录检查） |
| `POST` | `/wb/evidence/{card_id}/verify` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/evidence` | 操作员 | 局域网、覆盖网络 | 否 | `state`（看不到这个项目） |
| `GET` | `/wb/evidence/{card_id}/source` | 操作员 | 局域网、覆盖网络 | 否 | `state`（卡不存在、看不到的项目的轮次卡、没有存档原文）、`unavailable`（`source_file_missing`）；都返回 404 |
| `POST` | `/wb/evidence/relations` | 操作员 | 局域网、覆盖网络 | 否 | `param`（形状不对、卡片与自己建立关系）、`state`（其余关系规则） |
| `POST` | `/wb/evidence/relations/{relation_id}/review` | 操作员 | 局域网、覆盖网络 | 否 | `state`（不在待确认、需要说明、规则复核、关系不存在） |
| `POST` | `/wb/evidence/relations/{relation_id}/withdraw` | 操作员 | 局域网、覆盖网络 | 否 | `state`（未确认、关系不存在） |
| `GET` | `/wb/evidence/relations` | 操作员 | 局域网、覆盖网络 | 否 | `state`（看不到这个项目） |
| `GET` | `/wb/catalog` | 操作员 | 局域网、覆盖网络 | 否 | 无 |
| `POST` | `/wb/catalog/proposals` | 操作员 | 局域网、覆盖网络 | 否 | `param`（条目没通过目录检查，编号已被占用也在其中）、`state`（看不到这个引导会话或草稿） |
| `POST` | `/wb/catalog/proposals/{proposal_id}/review` | 管理员 | 局域网、覆盖网络 | 是 | `reauth_required`、`admin_only`、`state`（不在待确认、编号已被占用、提议不存在）、`param` |
| `POST` | `/wb/catalog/proposals/{proposal_id}/withdraw` | 操作员（提议人本人，否则管理员） | 局域网、覆盖网络 | 否 | `admin_only`、`state`（不在待确认、提议不存在） |
| `POST` | `/wb/compute/balance` | 操作员 | 局域网、覆盖网络 | 是 | `reauth_required` |
| `POST` | `/wb/compute/tasks/{task_id}/budget` | 操作员 | 局域网、覆盖网络 | 是 | `reauth_required`、`scope` |
| `POST` | `/wb/compute/attempts/{attempt_id}/settle` | 操作员 | 局域网、覆盖网络 | 是 | `reauth_required`、`state` |
| `GET` | `/wb/compute` | 操作员 | 局域网、覆盖网络 | 否 | 无 |
| `GET` | `/wb/inbox` | 操作员 | 局域网、覆盖网络 | 否 | 无 |
| `GET` | `/wb/projects` | 操作员 | 局域网、覆盖网络 | 否 | 无 |
| `GET` | `/wb/projects/{project_id}` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/projects/{project_id}/export` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/stages/{stage_id}/readings` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/environment` | 操作员 | 局域网、覆盖网络 | 否 | `not_lock_holder`、`state`（未知或非本机设备） |
| `GET` | `/wb/stages/{stage_id}/measurements` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/stages/{stage_id}/history` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/stages/{stage_id}/manual-tasks` | 操作员 | 局域网、覆盖网络 | 否 | `state` |
| `GET` | `/wb/safety` | 操作员 | 局域网、覆盖网络 | 否 | `not_lock_holder`、`state`（未知或非本机设备） |
| `GET` | `/wb/capabilities` | 操作员 | 局域网、覆盖网络 | 否 | `state`（未知或非本机设备） |
| `GET` | `/wb/rulebook` | 操作员 | 局域网、覆盖网络 | 否 | 无 |
| `GET` | `/wb/pwa/manifest.webmanifest` | 任何人 | 局域网、覆盖网络 | 否 | 无 |
| `GET` | `/wb/pwa/sw.js` | 任何人 | 局域网、覆盖网络 | 否 | 无 |
| `GET` | `/wb/pwa/icon.svg` | 任何人 | 局域网、覆盖网络 | 否 | 无 |

最后三十个路由只给操作员用，其中的十八个读取路由也一样：角色令牌会以 `model_role` 被拒绝。

下表里的"阶段运行信息"指去掉运行单的 `StageRuntime`：`stage_id`、`experiment_id`、`project_id`、`state`、`prior_state`、`right_number`、`care_right`、`manual_right`、`started_at`、`paused_at`、`end_pending`。`RunSheet`、`ResearchProtocol`、`SafetyConfig`、`Approval` 和 `ActionRecord` 定义在 [`archive/models.py`](../../../src/growbridge/archive/models.py)。`RunSheet` 和 `SafetyConfig` 里的任何数都不能是 NaN 或无穷大（写成文本也不行），不管它们从哪里来：路由回答 `422`，模型工具返回错误结果，什么都不保存，也不批准。输入时它们还拒绝控制台表单拒绝的内容：`SafetyConfig` 里与前面某条规则重复的 `id`，以及负的 `validity_seconds` 或 `duration_seconds`（0 可以）；`RunSheet` 里在 `timed_actions`、`manual_tasks`、`feedback_rules` 或 `care_rules` 内重复的 `id`，同一条养护规则的 `schedule` 内重复的步骤 `id`（落在 `["body", "run_sheet", "care_rules", 0, "schedule", 1, "id"]`；执行器写入养护步骤时用的原因是 `care:<养护 id>/<步骤 id>`，所以两条养护规则可以用同一个步骤 `id`；在此之前写下的动作记录里是 `care:<步骤 id>`），与前面某个结束动作同一通道的结束动作（结束动作没有 `id`，动作记录里用通道称呼它，即 `end:<channel>`），以及超出该通道范围的 `retained_level`（范围是 `archive/models.py` 里的 `LEVEL_RANGES`，也就是 `GET /wb/capabilities` 给出的范围）。每一种都是落在出错字段上的 `422` 校验错误，例如 `["body", "run_sheet", "timed_actions", 2, "id"]`，类型是 `duplicate`（`ctx.value` 是重复的值）或 `greater_than_equal` / `less_than_equal`（`ctx.ge` / `ctx.le` 是界限）；模型工具返回错误结果，什么都不保存，也不批准。这些检查之前存下的安全配置和运行单照常原样读出：存储读取时带校验上下文 `STORED`，它只免去这些输入检查。

| 方法 | 路径 | 请求体 | 返回 |
| --- | --- | --- | --- |
| `POST` | `/wb/login` | `name`（1 到 64 个字符）、`secret`（1 到 256） | `operator`、`entry`、`reauth_seconds`，以及会话 Cookie |
| `POST` | `/wb/logout` | 无 | `{"operator": null}`；Cookie 被删除 |
| `POST` | `/wb/reauth` | `secret`（1 到 256） | `reauth_seconds` |
| `GET` | `/wb/me` | 无 | `kind`、`id`、`operator`、`entry`、`reauth_at`、`timezone`（即设置 `report_timezone`，控制台显示时间用的时区）、`multi_device`（本进程管理多个本地设备时为 true） |
| `GET` | `/wb/me/events` | 可选请求头 `Last-Event-ID`；可选查询参数 `last_event_id`、`include_all`（布尔，默认 `false`）、`follow`（布尔，默认 `true`）、`max_events`（1 到 500）、`heartbeat_seconds`（5 到 120） | 服务器推送事件流（`text/event-stream`），汇总当前操作员可见的跨项目事件（默认仅推送 `needs_you` 事件），带单调递增 `id`、支持 `Last-Event-ID` 断线补发、定期 `: heartbeat` 心跳与持续会话复核 |
| `POST` | `/wb/stages/{stage_id}/approve` | `expected_digest`（必填，1 到 128 个字符，不接受其他字段）：审阅过的运行单的摘要。当前运行单与它不同时，路由以 `state` 拒绝；缺少请求体或该字段、或带了其他字段时，以 `422` 拒绝 | 这次的 `Approval` |
| `POST` | `/wb/stages/{stage_id}/start` | 无 | 阶段运行信息 |
| `POST` | `/wb/stages/{stage_id}/pause` | 可选 `reason`（最长 200，默认 `operator request`） | 阶段运行信息 |
| `POST` | `/wb/stages/{stage_id}/resume` | 可选 `renew_approval`（布尔，默认 `false`）：只有设备能力变了时，按同一份运行单续批；续批记为干预 `approval_renewed` | 阶段运行信息 |
| `POST` | `/wb/stages/{stage_id}/stop` | 无 | 阶段运行信息 |
| `POST` | `/wb/stages/{stage_id}/takeover` | 无 | 阶段运行信息 |
| `POST` | `/wb/stages/{stage_id}/handback` | 可选 `accept_as_intervention`（布尔，默认 `false`）和 `renew_approval`（布尔，默认 `false`，同 `resume`；需要重新认证，登录期间都算） | `stage`（阶段运行信息）和 `differences`（由 `channel`、`field`、`expected`、`actual` 组成的列表） |
| `POST` | `/wb/stages/{stage_id}/onsite-check` | `note`（1 到 500） | 阶段运行信息 |
| `POST` | `/wb/drafts/run-sheet` | `round_id`（1 到 100）、`run_sheet`（一个 `RunSheet`） | `stage_id` 和 `findings`（由 `code`、`variant`、`params`、`message`、`blocking`、`rules` 组成的列表；`rules` 是要求这项检查的现行规则手册规则编号，没有时为空） |
| `POST` | `/wb/manual/{channel}` | 路径参数 `channel`：`light`、`exhaust`、`fan` 或 `pump`；请求体 `stage_id`、`request_id`、`level`（整数：灯和排风 0 到 100，风扇 0 到 10，水泵只能是 0；设置了 `exhaust_min_level` 时，排风为 0 或从这个下限起）、可选 `note`（最长 200） | 对应的 `ActionRecord` |
| `POST` | `/wb/stages/{stage_id}/manual-tasks` | `task_id`、`due_at`（指明哪一次任务，用列表给出的值）、`outcome`（`done` 或 `skipped`）、可选 `done_at`（UTC 秒，默认现在；只用于 `done`，不能晚于现在，也不能早于 `due_at` 一小时以上）、可选 `note`（最长 200）。追加一条记录，以最新的为准。 | 这次任务，格式同列表 |
| `POST` | `/wb/stages/{stage_id}/manual-tasks/irrigate` | `task_id`、`due_at`、可选 `note`；请求号由这次任务推导（请求体里的 `request_id` 会被忽略），所以重试只返回第一次运行，不会再开一次泵。在阶段写入权下让水泵运行该任务的 `seconds`，阶段继续运行（见[控制与安全模型](Control-and-Safety-Model.md)）；完整且得到确认的运行记为已完成，被截断或没有得到确认的运行记为 `partial`，带 `ran_seconds` 和 `ended_early`。 | `action`（`ActionRecord`，带 `ran_seconds` 和 `ended_early`）和 `task`（这次任务；运行没有到达设备时为 `null`） |
| `POST` | `/wb/irrigation` | `stage_id`、`request_id`、`seconds`（大于 0，不超过 60，且不超过 `max_pump_seconds`）、可选 `note`（最长 200） | 对应的 `ActionRecord` |
| `POST` | `/wb/pump/off` | `request_id`（每次按键都用新的，同一个编号只会返回原来的记录）；可选 `greenhouse_id` 或 `device_id`，用于在多设备部署中指定目标本地 `DeviceCell`（省略时默认主设备）。阶段处于任何状态都能关闭目标箱的水泵，不需要写入权（见[控制与安全模型](Control-and-Safety-Model.md)的「水泵」） | 对应的 `ActionRecord` 及其回读：`right_number` 为 0，带 `operator`；有进行中的阶段时带它的 `stage_id` |
| `POST` | `/wb/measurements` | `experiment_id`、`batch`、`plant_id`、`layout_version`、`measured_at`、`position`、`method`、`metric`、`value`、`unit`；可选 `id`、`corrects`；`experiment_id` 必须属于某个已存在的阶段，否则路由以 `scope` 拒绝 | `id` |
| `POST` | `/wb/safety/approve` | `config`（一个 `SafetyConfig`，含 `frozen` 门槛；不写则用默认值），可选 `greenhouse_id` 或 `device_id` 用于多设备部署中指定目标本地 `DeviceCell`。`config.version` 必须高于该设备以前批准过的每一个版本，不论是否仍然生效（即 `GET /wb/safety` 的 `highest_version`；第一次至少为 1），否则路由以 `state` 拒绝（409，原因 `safety_version_not_above`，参数 `version` 和 `current_version`），什么都不保存 | `protection_right` |
| `GET` | `/wb/stages/{stage_id}` | 无 | 阶段运行信息；操作员另外得到已存阶段的 `round_id`、`project_id` 和 `state_at`（角色令牌得到的运行信息和以前一样，没有 `round_id`）。操作员还得到 `project_name`、`round_number`、`stage_index`、`phase`、`sheet_number` 和 `attempt`，含义同轮次；找不到时各为 `null` |
| `GET` | `/wb/receipts/{request_id:path}` | 无 | 对应的 `ActionRecord`。ID 里可以有 `/`（原样或写成 `%2F` 都行）：执行器写入的请求 ID 里含有它的原因，而养护步骤的原因是 `care:<养护 id>/<步骤 id>`。失败、作废或结果不明的写入在英文 `error` 之外还有 `error_code` 和 `error_params`（`receipt` 族的代码）；提前结束的浇水在 `ended_early` 之外还有 `ended_early_code` 和 `ended_early_params`（`task_end` 族）。有代码之前写下的记录两者都没有。 |
| `GET` | `/wb/alerts` | 无 | `alerts`：未解决的告警。每条在英文 `message` 之外还有 `code`（`alert` 族的消息码；有代码之前存下的告警为 `null`）和 `params`（对象，代码没有参数时为空）。 |
| `POST` | `/wb/alerts/{event_id}/read` | 可选 `note`（最多 500 字）：原因或处理。每次已读带的非空原因都保留；模型把它当作背景，附在对应的读数卡住经历上 | `event_id` |
| `GET` | `/wb/devices/{device_id}/notes` | 无 | `notes`：这台设备最新的 10 条日志（`id`、`device_id`、`at`、`actor`、`sensor`、`text`），最新在前。日志写的是设备本身，不属于某个实验，之后持有这个温室的人也能看到 |
| `POST` | `/wb/devices/{device_id}/notes` | `text`（1 到 500 字）、可选 `sensor`（最多 40 字） | 新写入的日志 |
| `POST` | `/wb/guide/sessions` | `project_id`，可选 `lang`（`en` 或 `zh`，默认 `zh`） | `session_id`。项目已有保存的协议时，会话开始时六个要回答的步骤从最近保存的版本带过来；规模一步原样保留 `rounds` 和 `blocks`、随机种子，以及种子重现不出来的分配表，所以不改动的版本组成后和原来相同 |
| `GET` | `/wb/guide/sessions/{session_id}` | 无 | `session`、`steps`（六个要回答的步骤，每步有 `status`：`pending`、`done` 或 `needs_review`，以及最新的 `chosen`）、`saved`（`protocol_id`、`version`、`digest`、`edited`，以及事件序号 `seq`：某次保存的 `seq` 大于每个步骤所选的序号，说明保存之后没有再选过），以及 `sheet`：`model` 和 `lookup`（是否开启了模型和 NCBI）、`drafting`（服务器进程里这个会话的起草调用正在进行时为 true）、`draft`（最近一次没有被保存取代的起草调用，成功与否都算，带 `ok`、`reason` 和 `stale`，问题改过之后为真；还没起草过时为 `null`）和 `blocks`，即六块各显示什么：最近一次成功起草的答案，除非这一块在那次起草开始后又选过，否则是最新的选择（`origin` 为 `draft` 或 `chosen`），并带上草稿的 `reason`、`gap`、`dropped` 和 `unverified` 的名称。项目的所有者和管理员可以读；其他人得到的是"会话不存在"的回答 |
| `GET` | `/wb/guide/sessions/{session_id}/steps/{step}` | 无 | 这一步的 `options`（`id`、`value`、`label_en`、`label_zh`，来自目录、查证过的作物表或固定清单，从不来自模型）和 `defaults`。`step` 是 `question`、`crop`、`treatments`、`measures`、`analysis`、`scale`、`review`、`round` 之一，其他值返回 422 |
| `POST` | `/wb/guide/sessions/{session_id}/steps/{step}/choose` | `answer`（对象）、可选 `option_ids` | 会话视图。一次记下给出的选项和所做的选择；带 `option_ids` 时来源是 `system`，不带是 `own`。答案不合格、目录不接受的变量或因子、没有给出过的选项，或所选选项的值不在回答里（别的作物或物种、有处理缺少的因子、没列出的变量、别的方法或布局），都返回 422，原因是 `guide_answer_invalid`。引导组成的实验有上限：连续轮次最多 100 个区组，多帐篷并行最多 200 轮；单位最多 50 个，处理最多 20 个，阶段最多 20 个。另一个计数（连续轮次的轮数、多帐篷的区组数）只由沿用的版本带回来，分别最多 2000 和 200。分配超过 2000 条的布局在复核时列为问题。只有开始这个会话的操作员能调用 |
| `POST` | `/wb/guide/sessions/{session_id}/steps/{step}/reopen` | 无 | 会话视图，并记下一条 `reopened`。只有开始这个会话的操作员能调用 |
| `GET` | `/wb/guide/sessions/{session_id}/review` | 无 | 组成的 `protocol`（按各块显示的值组成，包括还没接受的草稿；缺步骤或答案不合格时为 `null`）、`missing`、`problems`、`problem_steps`（问题出自哪些步骤的回答，按步骤顺序）、`design`（发现）、`ready`（没有问题、也没有阻断性发现；引导页只在这时给出协议表单），以及协议将以什么保存的 `protocol_id` 和 `version`：会话开始时沿用或上次保存的协议的 ID 和下一个版本号，否则是新 ID。协议由 `POST /wb/protocols` 保存，不在这里 |
| `GET` | `/wb/guide/sample-size` | 查询参数 `effect`、`sd`（大于 0）、`design`（`paired_block` 或 `two_group`）、可选的 `layout`（`series` 或 `tents`，默认 `series`） | `n`（`series` 时是区组数，`tents` 时是轮数，`sd` 按每个处理一顶帐篷给；同样的数字，两种布局的 `n` 相同）、`design`、`limit`（引导的上限：`series` 是 100 个区组，`tents` 是 200 轮），以及 `over_limit`：`n` 超过 `limit` 时为真。数字相差太大、算不出样本量时返回 422，原因是 `guide_answer_invalid`（步骤 `scale`） |
| `POST` | `/wb/guide/sessions/{session_id}/saved` | `protocol_id`、会话所属项目已保存的某个 `version` | 会话视图，并记下一条 `saved`：该版本的 `digest` 和 `edited`（与选择组成的结果不同的字段；选择已组不成协议时为 `null`，没有可比较的对象）。别的项目的版本、不存在的版本，或在会话开始之前保存的版本（所以不是在这次会话里保存的）都返回 `state`，什么都不记 |
| `POST` | `/wb/guide/sessions/{session_id}/draft` | 无 | 会话视图。在项目的调用预算内向模型问一次，按已选的研究问题起草每一块；消息里只有问题、假设、目录中当前的因子和测量变量、作物表的名称（不含编号），以及研究者已选的块，这些块回来时标为 `kept`，不重新起草。每块按 `choose` 的规则校验，记成 `suggested` 事件，从不记成选择；不过的块记下被丢掉的原因。作物的编号来自作物表；表里没有的名称去 NCBI 查，查询记成作物步的一次给出选项；两边都确认不了的名称标为 `unverified`。作物的名称不是一到三个、或者有名称不在 1 到 100 个字符之间时，这一块被丢掉，也不会发给 NCBI。预算拒绝、调用失败或超时、回答读不懂时，只记下调用和它的 `reason`，不起草；调用返回前会话已保存过的，记为 `superseded`。没有问题时返回 422，原因是 `guide_answer_invalid`（步骤 `question`）；没有模型时返回 `state`，原因是 `guide_model_off`；同一个会话的起草正在进行时，返回 `state`，原因是 `guide_draft_running`，不会再调用一次模型。只有开始这个会话的操作员能调用 |
| `POST` | `/wb/guide/sessions/{session_id}/accept` | 无 | 会话视图。把仍显示为草稿的每一块在一个事务里记为研究者的选择：每块按 `choose` 的规则校验，记成 `chosen` 事件，`source` 为 `model`（问题块为 `own`，其中起草的部分是假设），并带上它对上的选项和 `suggestion`（草稿、事件和它提供的字段）。研究者自己选过的块保持原样。来自 NCBI 查询的作物加入本部署的作物表。有一块校验不过时什么都不写，返回 422，原因是 `guide_answer_invalid`；起草之后问题改过时什么都不写，返回 `state`，原因是 `guide_draft_stale`；没有草稿时什么都不写。只有开始这个会话的操作员能调用 |
| `POST` | `/wb/guide/sessions/{session_id}/lookup` | `names`（一到三个学名，每个不超过 100 个字符） | `seq`（这次回答记成的作物步给出选项的序号）、`options`（NCBI 返回的物种，作为作物选项；作物表里已有的物种按作物表里的那个作物给出，选它不会在作物表里多加一条）、`dropped`（不是学名或 NCBI 没有可用记录的名称，含 `term` 和 `reason`）和 `error`：连不上 NCBI 时为 `guide_lookup_unavailable`，否则为 `null`。不需要模型；没有 NCBI 时返回 `state`，原因是 `guide_lookup_off`。只有开始这个会话的操作员能调用 |
| `POST` | `/wb/projects` | `name`（1 到 200）；可选 `language`（`en` 或 `zh`）和 `welcome`（布尔值，默认 `false`；为 `true` 时若项目尚未设置预算则写入默认调用预算，按 `language` 写入一条编排 Agent 欢迎引导消息，并推送 `bot.state` 事件） | `project_id` |
| `POST` | `/wb/protocols` | `protocol`（一个 `ResearchProtocol`；`id` 和 `project_id` 为 1 到 100，`version` 为 1 到 1000000，不能有 NaN 或无穷大） | `protocol_id`、`version`、`digest`、`check`（这个版本第一次保存时记下的设计检查：`event`、`rulebook_version`、`findings`（每条结论带上它依据的 `rules`）和 `at`；检查记录出现之前保存的版本为 `null`） |
| `POST` | `/wb/rounds` | `project_id`、`protocol_id`（各 1 到 100） | `round_id`、`state` |
| `GET` | `/wb/rounds/{round_id}` | 无 | `round_id`、`project_id`、`protocol_id`、`protocol_version`、`state`、`stages_done`、`stage_total`、`awaiting_choice`、`snapshot_id`、`report_artifact_id`，`project_name` 和 `round_number`（轮次在项目里同一协议的轮次中的序号，从 1 起），以及 `stages`（由 `stage_id`、`state`、`stage_index`（它的运行单代表协议的第几个阶段，从 1 起；重做的阶段序号不变）、`phase`（协议版本给这个序号的生长期）、`sheet_number`（本轮第几份运行单，从 1 起）和 `attempt`（同一阶段的第几份运行单，从 1 起）组成的列表）。服务器找不到的名字（项目或协议已不存在、阶段早于开始存序号的版本）为 `null`；之前有运行单的序号未知时，`attempt` 也为 `null`。轮次在等待停止后的选择时，`after_choice` 有 `redo` 和 `next`，各给出下一份新运行单的 `stage_index` 和 `phase`，不能这样选或阶段未知时为 `null`；其他时候 `after_choice` 为 `null`。回答还带 `export`：`{"ready", "reason"}`，说明这一轮的结果能不能下载。这一轮有冻结的快照、而且没有被后来的更正作废时 `ready` 为 true；否则 `reason` 是 `export_not_ready`、`snapshot_invalidated` 或 `archive_not_mounted`。它只根据已存的记录判断，开始下载时才重新校验文件 |
| `GET` | `/wb/rounds/{round_id}/report` | 无 | 轮次已发布的报告：`round_id`、`artifact_id`、`label`、`sha256`，以及 `report`（报告文件内容：`label`、`reasons`、`conclusion`、`estimate`、`limitations`、`unresolved`、`next_round`、`evidence_chain`、`snapshot_id`；其中 `estimate` 在 `note` 之外还有 `note_code` 和 `note_params`，精确估计的 `note_code` 为空）和 `primary_endpoint`（轮次的协议所定的主要终点指标，协议已不存在时为 `null`）。只有文件和档案记录的摘要一致时才读出；不一致或轮次没有报告时返回 `state`。回答还带 `round_card`：能转时为 `{}`，转过后为 `{"card_id"}`，不能转时为 `{"refusal": {"reason", "params"}}`，写明原因。 |
| `GET` | `/wb/rounds/{round_id}/export` | 查询参数 `lang`：`en`（默认）或 `zh`，决定 README 和 `report.md` 的语言 | 一个 zip（`application/zip`，保存为 `diagri-<项目>-round-<n>.zip`），里面是这一轮冻结后的结果：`README.md`、`report/`（档案里的报告原件和 Markdown 版）、`protocol.json`、`analysis/<运行>/`（每次分析运行的记录、脚本、打印输出和输出文件）、`data/stage-<k>-<快照>/`（每个阶段冻结快照的数据集表格和 `croissant.json`；`<k>` 是协议的第几个阶段，没有记录时文件夹为 `run-sheet-<n>-<快照>`）以及 `spreadsheet/`（同样的表格，可以放心用表格软件打开）。先校验快照文件。拒绝时返回 `state`（`export_not_ready`、`snapshot_invalidated`、`export_holdout_conflict`、`export_too_large`）或 `snapshot_incomplete`（`snapshot_fails_verification`）；其他缺失的部分不放进去，并在 README 里说明原因。见[运行一轮研究](Run-a-Research-Round.md#导出结果) |
| `POST` | `/wb/rounds/{round_id}/choice` | `choice`：`redo`、`next`、`verify` 或 `abort`；可选 `stage_id`，即这个选择针对的已停止阶段（轮次的 `awaiting_choice`） | `round_id`、`state` |
| `POST` | `/wb/rounds/{round_id}/evidence` | 可选 `growth_stage`（至多 100）、`conditions`（至多 8 个范围）、`conditions_note`（至多 500）、`value`（有限数）、`unit`（至多 40） | `card_id`、`verified`（恒为 true）、`label`（报告的标签）。把已交付轮次报告的结论转成一张 `local` 卡，范围限于该轮次的项目，由操作员核实；论断取报告的 `conclusion`（超过 1000 字则截断），变量取方案的主要终点（目录里没有就不填），作物和品种取方案的。给了 `value` 而没给 `unit` 时，单位取该变量的目录单位。卡与报告及其快照关联：其中任何一个后来被修正，卡就变成 `dependency_invalid`。一份报告只转一次；报告缺失、被改动、已失效或读过留出集时被拒绝。需要该项目的所有者 |
| `POST` | `/wb/rounds/{round_id}/abort` | 无 | `round_id`、`state` |
| `GET` | `/wb/stages/{stage_id}/run-sheet` | 无 | `stage_id`、`state`、`run_sheet_version`、`run_sheet_digest`、`run_sheet`（即 `RunSheet`）、`findings`（由 `code`、`variant`、`params`、`message`、`blocking`、`rules` 组成的列表：`variant` 为空，或把 `code` 细分到某一句话，`params` 是那句话要写出的值，`rules` 是要求这项检查的现行规则手册规则编号，没有时为空；先是校验器的发现，再是每个设定值的证据提示 `no_evidence`、`unverified_source`、`uncalibrated`，这些提示不阻塞）、`blocking`、`approval`（阶段没有 `start` 会接受的批准时为 `null`，否则是 `approved_at` 和 `run_sheet_version`；它用的检查和 `start` 完全相同，所以控制台在它为 `null` 时让“开始”保持关闭） |
| `POST` | `/wb/projects/{project_id}/budget` | `max_calls`（整数，0 到 1000000）、`max_cost`（美元，0 到 1000000） | `project_id`、`max_calls`、`max_cost`、`remaining_calls`、`remaining_cost` |
| `POST` | `/wb/goals` | `project_id`、`goal`（去掉首尾空白后 1 到 2000）；可选 `round_id`、`constraints`（最多 20 条，每条 1 到 500）、`request_id`、`language`（`en` 或 `zh`；控制台发送页面语言，缺省时任务用 `zh` 写） | `task_id`、`state`、`reused`。新目标同时写进项目对话。目标的 `language` 存在它的任务上（`ResearchTask.language`，记录语言之前创建的任务为 `null`），模型从这个目标创建或处理的每个任务都沿用它：模型用这种语言写给操作员看的文字 |
| `GET` | `/wb/projects/{project_id}/conversation` | 查询参数 `after`（一个 `seq`，默认 0） | `entries`，从旧到新，最多 500 条：`seq`、`task_id`、`role`（`user` 或某个模型角色）、`kind`（`message`、`reply`、`tool`、`status`）、`text`、`detail`（工具调用时有 `input`、`is_error`、`result`，都会截短；`status` 条目有 `reason`，以及说明任务为何结束的 `code` 和 `params`，有代码之前写下的条目没有这两项）、`at` |
| `GET` | `/wb/projects/{project_id}/agents` | 无 | 纯代码计算的零 Token Bot 状态卡：`project_id`、`project_name`、`team_spec`、`harness`、`budget`、`chambers`、`agents`（各角色的 `state`、`queue_position`、`current_task`、`started_at`、`budget_used`、`chambers`、`has_agent_write_right`、`recent_actions`、`pending`、`task_counts`、`last_activity_at`）、`latest_event_seq` 与 `generated_at` |
| `GET` | `/wb/projects/{project_id}/events` | 可选请求头 `Last-Event-ID`；可选查询参数 `last_event_id`、`follow`（布尔，默认 `true`）、`max_events`（1 到 500）、`heartbeat_seconds`（5 到 120） | 该项目的服务器推送事件流（`text/event-stream`），带单调递增 `id`、支持 `Last-Event-ID` 断线补发、`: heartbeat` 心跳以及持续会话与项目权限复核 |
| `GET` | `/wb/projects/{project_id}/model-actions` | 可选查询参数 `device_id`、`only_pending`（布尔，默认 `false`）、`limit`（1 到 500，默认 100） | 项目 L2 AI 设定值审计记录：`unreviewed_out_of_scope_count`、`max_unreviewed_out_of_scope`（8）、`out_of_scope_paused`、`undo_window_seconds`（1800）、`actions`（每条含 `out_of_scope`、`is_treatment_factor`、`review_state`、`undo_window_until`、`undo_remaining_seconds`、`within_undo_window`、`can_undo`、`can_review`）、`deviations`、`chambers`（`taken_over`、`active_agent_rights`、`simulated`、`can_takeover`）与 `now` |
| `POST` | `/wb/projects/{project_id}/model-actions/{action_id}/review` | `decision`（`approve` 或 `veto`），可选 `note`（最多 500 字） | 操作员事后审核待审越界 AI 设定值修改；返回更新后的 `action`、`unreviewed_out_of_scope_count` 与 `out_of_scope_paused`，并推送 SSE 事件 |
| `POST` | `/wb/projects/{project_id}/model-actions/{action_id}/undo` | 可选 `reason`（最多 500 字）、可选 `force`（布尔，默认 `false`） | 经 `ModelActionLedger.undo_action` 执行操作员署名一键撤销（仅模拟箱，记为一条新操作，不改写历史）；返回 `original_action`、`undo_action`、`within_undo_window`、`unreviewed_out_of_scope_count` 与 `out_of_scope_paused`，并推送 `action.reverted` SSE 事件 |
| `POST` | `/wb/projects/{project_id}/deviations/{deviation_id}/approve` | 可选 `note`（最多 500 字） | 项目所有者批准实验因子协议偏离（`ProtocolDeviation`）；返回 `deviation` 并推送 SSE 事件 |
| `POST` | `/wb/projects/{project_id}/chambers/{device_id}/takeover` | 可选 `reason`（最多 200 字） | 本地培养箱原子人手接管：同事务撤销有效 `RightKind.AGENT` 写入权、作废待发 AI 写入、排空箱门控，并在存在运行中/暂停阶段时同步接管阶段；推送 `chamber.takeover` SSE 事件，返回 `taken_over`、`revoked_agent_rights` 与 `stage` |
| `POST` | `/wb/projects/{project_id}/chambers/{device_id}/handback` | 无 | 操作员显式交还模拟箱 AI 写入资格（绝不自动超时恢复）；推送 `chamber.takeover` SSE 事件并返回 `taken_over: false` |
| `GET` | `/wb/projects/{project_id}/harness` | 无 | 查询项目当前 `TeamSpec`、`Harness`、执行模式 `mode` 与控制档位 `authority_level`，以及 `can_switch`、`available_team_specs`（`classic-5`、`research-8`、`steward-per-chamber`）、`available_harnesses`（`builtin`、`scripted`、`claude-agent-sdk`）与 `available_authority_levels`（项目关联箱均为经校验的模拟驱动时为 `L0`、`L1`、`L2`，否则仅 `L0`） |
| `POST` | `/wb/projects/{project_id}/harness` | 可选 `team_spec`、`harness`、`authority_level`（`L0`、`L1` 或 `L2`；无条件拒绝 `L3`，非模拟真机禁止开启 `L1`/`L2` 并按 `is_driver_simulated` 严格校验） | 项目所有者切换团队规格、Harness 与模拟箱控制档位；推送 `bot.state` SSE 事件并返回更新后的配置视图 |
| `POST` | `/wb/tasks/{task_id}/end` | `reason`（去掉首尾空白后 1 到 500 个字符） | `task_id`、`state`（`ended`）。只结束处于 `needs_attention` 的任务，任务记录里留下理由和操作员。其他状态的任务以 `state`（`task_not_needing_attention`）拒绝；同一操作员重复同一请求，得到与第一次相同的回答 |
| `POST` | `/wb/tasks/{task_id}/retry` | 无 | `task_id`、`state`（`ended`）、`retry_task_id`、`retry_state`（`in_progress`）：原任务结束，新任务提出同一个问题，由模型循环去运行。重复请求得到同一个新任务。项目调用预算用完时以 `budget` 拒绝，其他状态的任务以 `state`（`task_not_needing_attention`）拒绝 |
| `POST` | `/wb/protocols/{protocol_id}/analysis` | `project_id`（1 到 100）、`script`（文本，1 到 20000 个字符，只编译、从不运行） | `protocol_id`、`version`、`script_sha256`、`frozen_at`、`note`（冻结的脚本不能更正） |
| `GET` | `/wb/protocols/{protocol_id}/analysis` | 查询参数 `project_id`（1 到 100） | `protocol_id`、`version`、`started`、`frozen`（`null`，或 `script_sha256`、`frozen_at`、`frozen_by`、`script`）、`snapshots`（一组 `snapshot_id`、`experiment_id`、`complete`、`run_status`、`created_at`） |
| `POST` | `/wb/analysis/runs` | `project_id`、`protocol_id`、`snapshot_id`（各 1 到 100） | `run_id`、`status`、`exit_code`、`timed_out`、`stopped_by`（让脚本停下的沙箱限制：`timeout`、`memory` 或 `cpu`，没有则为 null）、`stdout`、`stderr`（后两个截到 4000 个字符） |
| `POST` | `/wb/holdouts` | `project_id`、`batch_ids`、`development_batch_ids`、`outcome_fields`（各 1 到 50 个名字，每个 1 到 100 个字符，不重复；两个批次列表不重叠，开发批次至少 2 个） | `holdout_id`（由服务端生成）、`project_id`、`batch_ids`、`outcome_fields`、`development_batch_ids`、`registered_at`、`registered_by`（会话中的操作员） |
| `POST` | `/wb/evidence` | `source_class`（`handbook`、`paper` 或 `local`）、`citation`（去掉首尾空白后 1 到 500 个字符）、`claim`（1 到 1000）；可选 `value`（有限数）、`unit`（最多 40）、`calibrated`（默认为真），以及可选的适用范围字段：`variable`（目录里的标准变量，用它的 ID；用别名会被拒绝，拒绝时写明该用的 ID）、`conditions`（至多 8 个范围，每个是一个目录 `variable` 加 `min`、`max` 或两者）、`crop_taxon`（`NCBITaxon:<数字>`，给了品种就必须填）、`cultivar`（至多 200）、`growth_stage`（至多 100）、`conditions_note`（至多 500） | `id`（由服务器生成）、`verified`（恒为真：录入的操作员当场核实）、`source`（`operator:<姓名>`）。卡片先按目录检查：变量未知、已弃用或是因子，有数值却没有单位或单位与变量的不同，范围超出变量的界限，分类单元格式不对，都以 `param` 拒绝，并列出每个问题。没有这些字段的卡片照旧保存 |
| `POST` | `/wb/evidence/{card_id}/verify` | 可选 `note`（最多 500 个字符），可选 `calibrated`（默认为假：操作员证明这个数值已用本地测量校准过） | `card_id`、`verified`、`verified_by`、`verified_at`、`note`、`calibrated`。重复核实返回第一条记录（含证明），不再写入；对已核实的卡再传 `calibrated: true` 不会改变任何东西。卡不存在以 `state` 拒绝 |
| `GET` | `/wb/evidence` | 可选查询参数 `project_id`、`as_of`（有限的 epoch 秒，默认现在；在它之后录入的卡不列出）、`status`（`active`、`superseded`、`retracted` 或 `dependency_invalid`）、`variable`（目录变量，用 ID 或别名） | `cards`：这个范围内可见的卡，每张带 `check`（文献卡的自动核对结果，没有则为 `null`）、`source`（`operator:<姓名>`、`model:planner` 或 `model:literature`）、`task_id`、`added_at`、`verified`、`verified_by`、`verified_at`、`note`、`status`（`card_id`、`validity`、`superseded_by`、`current_replacement`、`retracted_reason`、`invalid_dependency`、`contested_with`、`pending`，都按 `as_of` 计算），轮次卡另带 `origin`（`round_id`、`report_artifact_id`、`label`）；`variables`：卡片可以使用的目录变量（`id`、`kind`、`unit`、`label_en`、`label_zh`）。不带 `project_id` 时不列出某个项目的轮次卡；带上时，列出公开卡和该项目自己的卡 |
| `GET` | `/wb/evidence/{card_id}/source` | 无 | 卡的存档原文（`source_sha256`）的原始字节，总是附件：`Content-Type: application/octet-stream`、`Content-Disposition: attachment; filename="<sha256 前 12 位>.<扩展名>"`、`X-Content-Type-Options: nosniff`、`Content-Security-Policy: sandbox`、`Cache-Control: no-store`。扩展名按存档的内容类型取 `pdf`、`html`、`txt` 或 `json`（论文记录），否则 `bin`，从不取自卡或它的网址。可见性与卡本身相同：看不到的项目的轮次卡、不存在的卡、没有原文的卡都返回 404 `record_not_found`；原文文件丢失或损坏返回 404 `source_file_missing`，带 `sha256` |
| `POST` | `/wb/evidence/relations` | `kind`（`supersedes`、`contradicts` 或 `retracts`）、`card_id`、`other_card_id`（`supersedes` 和 `contradicts` 必填，`retracts` 不能填）、`reason`（去掉首尾空白后 1 到 500 个字符） | 关系记录：`relation`（`id`、`kind`、`subject_id`、`object_id`、`reason`、`source`，形如 `operator:<姓名>`、`project_id`、`at`）、`review` 和 `withdrawal`（有才出现）、`state`（`confirmed`：操作员记下的关系立即生效）。`supersedes` 里新卡是 `card_id`，旧卡是 `other_card_id`；`retracts` 里 `card_id` 是被收回的卡。会被拒绝的情况：卡不存在或调用者看不到；要取代别的卡的那张卡自己不是有效状态（已撤回、已取代或依赖失效）；`retracts` 指向一张已撤回的卡；旧卡已被另一张卡取代；两张卡分属两个不同的项目（任何关系都不行；公开卡与项目卡之间可以记 `contradicts`，不能记 `supersedes`）；同一条关系重复。有一张卡属于某个项目时，需要该项目的所有者 |
| `POST` | `/wb/evidence/relations/{relation_id}/review` | `decision`（`confirmed` 或 `rejected`）、`note`（最多 500 个字符；只有确认计划 Agent 在公开卡之间的提议时才必填，这样的提议会在所有项目里生效） | 带新 `state` 的关系记录。只有待确认的关系能审核；第一次审核为准，再审核以 `relation_not_pending` 拒绝。确认时按卡片现在的样子重新检查规则，所以旧卡在此期间已被取代的提议会被拒绝（`relation_already_superseded`），但仍然可以驳回。需要提议所在项目的所有者 |
| `POST` | `/wb/evidence/relations/{relation_id}/withdraw` | `reason`（去掉首尾空白后 1 到 500 个字符） | 关系记录，`state` 为 `withdrawn`。只有已确认的关系能撤销；第一次撤销为准。关系从那一刻起不再算数，用更早的 `as_of` 读状态仍然看得到它 |
| `GET` | `/wb/evidence/relations` | 可选查询参数 `project_id` | `relations`：这个范围可见的关系记录，格式同上。模型的提议只在提出它的项目里可见；确认之后在别的项目里可见，但不带任务，并以操作员的审核说明代替模型的理由 |
| `GET` | `/wb/catalog` | 无 | `packaged`（内置目录的变量）、`quantities`（条目可以用的量）和 `proposals`：所有目录提议，待确认的在前，其余新的在前。每条有 `id`、`entry`、`proposed_by`（`operator:<id>`）、`drafted_by`（`model:guide` 或 `null`）、`at`、`state`（`pending`、`confirmed`、`released`、`conflict`、`rejected` 或 `withdrawn`）、`conflict`、`review`（`decision`、`reviewer` 写作 `operator:<id>`、`note`、`at`）和 `withdrawal`（`actor` 写作 `operator:<id>`、`reason`、`at`）（没有时为 `null`）、`can_review`、`can_withdraw`，以及 `guide_session_id` 和 `project_id`（只给提议人和管理员，其他人为 `null`）。`state` 不是 `conflict` 时 `conflict` 为 `null`；是的时候它有 `clash`、`local_digest`（本地条目的定义摘要）、`packaged_digest`（随包目录里同 ID 条目的定义摘要，其他冲突为 `null`）和 `detail`（检查的原话，只有 `invalid` 时非空）。`id` 或 `alias` 冲突时本部署仍按本地条目生效；`invalid` 冲突时这个条目已被排除在目录之外 |
| `POST` | `/wb/catalog/proposals` | `id`、`label_en`、`label_zh`、`quantity`、`unit`、`method`、`min`、`max`（`min` 和 `max` 可以是 `null`）、`kind`（默认 `manual`，可为 `manual` 或 `factor`），`factor` 还要带 `applies_channel`（`light`、`exhaust`、`fan` 或 `pump`）和 `applies_measure`（`level` 或 `daily_hours`），可选 `from_draft`、`guide_session_id`、`draft_id` | 提议，格式同 `GET /wb/catalog`，`state` 为 `pending`。会被拒绝的情况：`catalog_proposal_invalid`（`params.problems` 列出每个字段的问题：`field`、`code`、`message` 和 `expected`，`unit_alias` 时是标准单位写法，其他为 `null`；因子是其中一种）；引导会话不存在或不是调用者的，按会话不存在处理。`guide_session_id` 和 `draft_id` 为 1 到 100 个字符；`draft_id` 必须是该会话里的一份草稿（没有会话却带 `draft_id` 或 `from_draft`、带 `from_draft` 却没有 `draft_id`、草稿不存在、带 `from_draft` 但草稿没有对应的缺口——`manual` 条目要测量块里有缺口，`factor` 条目要处理块里有缺口，都按 `guide_draft` 不存在拒绝）。只有带 `from_draft` 且草稿验证通过后，`drafted_by` 才是 `model:guide` |
| `POST` | `/wb/catalog/proposals/{proposal_id}/review` | `decision`（`confirmed` 或 `rejected`）、`note`（最多 500 个字符） | 带新 `state` 的提议。只有刚登录过的管理员（或单用户模式下唯一的操作员）能审核。确认的条目立即对所有使用目录的地方生效。只有待确认的提议能审核：再审核以 `catalog_proposal_not_pending` 拒绝 |
| `POST` | `/wb/catalog/proposals/{proposal_id}/withdraw` | `reason`（去掉首尾空白后 1 到 500 个字符） | 提议，`state` 为 `withdrawn`。提议人可以撤回自己待确认的提议，其他人需要管理员。已有结论的提议以 `catalog_proposal_not_pending` 拒绝 |
| `GET` | `/wb/holdouts` | 查询参数 `project_id` | `holdouts`：每个登记如上，另有 `reads`，一组 `reader`、`at`、`label`、`model_sha` |
| `POST` | `/wb/compute/balance` | `cpu_hours`（有限的数，0 或更大；字符串和布尔值会被拒绝），可选 `note`（最多 500 个字符） | 这条录入：`cpu_hours`、`entered_by`（会话里的操作员；请求体里的姓名会被丢弃）、`note`、`recorded_at` |
| `POST` | `/wb/compute/tasks/{task_id}/budget` | `cpu_hours`、`storage_gb`（有限的数，0 或更大） | 该任务的一行：`task_id`、`cpu_hours_budget`、`storage_gb_budget`、`cpu_hours_used`、`storage_gb_used`、`cpu_hours_reserved`、`storage_gb_reserved`。任务不存在时以 `scope` 拒绝。 |
| `POST` | `/wb/compute/attempts/{attempt_id}/settle` | `reason`（去掉首尾空白后 1 到 500 个字符） | `attempt_id`、`phase`（`failed`；只为已取回的尝试重做清理时是 `done`）、`task_state`、`used_cpu`、`used_storage`、`settled_by`（最先结算它的操作员）、`settle_reason`、`error`、`error_code`、`error_params`。仍在进行的尝试按全额预留计账；用量已经计过账的，保持原来的账。作业还在运行就取消它，并删除它在集群上的目录，包括还没取回的结果。已经结束、但在集群上留下东西的尝试可以在这里清理，也可以再清理一次：`error_code` 是 `cleanup_failed`、`cancel_failed`、`cancel_unknown` 或 `orphan_not_cancelled` 的，以及失败后文件从未取回的。只做集群上的步骤，不再计账，成功后 `error_code` 变成 `settled_by_operator`。其他已经是终态的或不存在的尝试以 `state` 拒绝。 |
| `GET` | `/wb/compute` | 无 | `balance`（最近一条录入，或 `null`）、`tasks`（如上的行）、`service`（`cpu_hours_cap`、`storage_gb_cap`、`cpu_hours_committed`、`storage_gb_committed`）、`jobs`（进行中的尝试：`attempt_id`、`task_id`、`template_id`、`phase`、`task_state`、`remote_job_id`、`created_at`）、`stuck`（需要人处理的尝试：`attempt_id`、`task_id`、`phase`、`reason`、`reason_code`、`reason_params`、`since`；原因是尝试自己的错误时还有 `error_code` 和 `error_params`；有代码之前存下的行没有代码） |
| `GET` | `/wb/inbox` | 无 | `items` 和 `truncated`。每个条目有 `kind`（`stage_review`、`stage_manual`、`stage_recovery`、`stage_paused`、`alert`、`compute_stuck`、`round_choice`、`task` 或 `catalog_proposal`）、`id`、`project_id`、`round_id`、`since` 和 `detail`，以及名字 `project_name`、`round_number`、`stage_index`、`phase`、`sheet_number` 和 `attempt`（找不到或该类型没有时为 `null`：`stage_*` 条目六个都有，`round_choice` 条目有 `project_name` 和 `round_number`，`task` 条目有 `project_name`）。每一类最多保留 50 条：告警先按严重程度，同一严重程度内从未被读过的排在再次询问的之前，再按最近一次触发的时间取舍，其他类型取最早的。`alert` 条目的 `detail` 有 `alert_kind`、`severity`、`message`、`count`、`last_at` 和 `never_read`（没有操作员读过它、或读的时候没有记录严重程度时为 `true`）。`alert` 条目的 `detail` 还有告警的 `code` 和 `params`；`compute_stuck` 条目的 `detail` 就是 `/wb/compute` 给出的那一行。`round_choice` 条目的 `detail` 有 `awaiting_choice` 和 `since_from`：`stage_stopped` 表示 `since` 是 `awaiting_choice` 所指阶段停止的时间，`round_created` 表示那个阶段已不存在或没有停止，`since` 是轮次的创建时间。`catalog_proposal` 条目（每个待确认的目录提议一条，只给管理员或单用户模式的操作员）的 `detail` 有 `variable_id`、`label_en` 和 `label_zh`。保留下来的条目按最早的在前排列，`truncated` 给出每一类被截掉的条数。 |
| `GET` | `/wb/projects` | 无 | `projects`：每个项目的摘要，最多 200 个；其中的 `latest_round` 还有 `round_number` |
| `GET` | `/wb/projects/{project_id}` | 无 | 项目的 `project_id`、`name`、`created_at`、`rounds`（新的在前，每个带 `round_number`）和 `protocols`（每个协议的最新版本，每行有 `protocol_id`、`version`、`created_at`，以及取自协议 `analysis` 的 `primary_endpoint` 和 `method`，协议没写时为 `null`，还有 `check`，即这个版本的设计检查，和 `POST /wb/protocols` 的回答一样）、`budget`（`calls_left`、`cost_left`、`used_calls`、`used_cost`、`max_calls` 和 `max_cost`，没有设置预算时为 `null`；`used_cost` 可以超过 `max_cost`，照实显示）和 `tasks`（最多 100 条；每个任务还带 `waiting_for`，即它还在等的前置任务，每项为 `{task_id, owner_role, state, deadline}`，`deadline` 是 epoch 秒或 `null`；任务不在进行中时为空；找不到任务的编号，其 `owner_role` 和 `state` 为 `null`）。项目不存在时以 `state` 拒绝。每个轮次行还带 `export`（和轮次上的一样），项目带 `export_ready`：至少有一轮能导出时为 true。打开 `autonomy_enabled` 时，项目还带 `autonomy`，即它的自主开关，字段和 `POST /wb/projects/{project_id}/autonomy` 的回答一样（见[多用户路由](#多用户路由)）；没有这项设置时没有这个字段。 |
| `GET` | `/wb/projects/{project_id}/export` | 查询参数 `lang`，同轮次 | 一个 zip（保存为 `diagri-<项目>.zip`），里面是 `README.md` 和每个能导出的轮次各一个文件夹 `round-<n>/`，每个文件夹的结构和单轮导出一样。README 列出没有放进去的轮次和原因，以及导出人（化名）。拒绝时返回 `state`：没有任何一轮能导出时为 `export_project_not_ready`，超过 `export_max_bytes` 时为 `export_too_large` |
| `GET` | `/wb/stages/{stage_id}/readings` | 查询参数 `points`（2 到 2000，默认 600） | `samples`（由 `timestamp`、`data`、`quality`、`clock_synced`、`flagged` 组成的列表）、`window`（`start`、`end`、`bucket_seconds`，阶段尚未开始时为 `null`）、`total_samples`、`flagged_total` 和 `downsampled`。每个时间桶保留最新的一条样本；`flagged` 是该桶里质量不是 `ok` 或时钟未同步的样本数。`points` 超出范围时返回 422。 |
| `GET` | `/wb/environment` | 查询参数 `window`（秒，300 到 604800，默认 21600）、`points`（2 到 1000，默认 360），可选 `greenhouse_id` 或 `device_id` 用于多设备部署中指定目标本地 `DeviceCell` | 实时环境页的数据，取自档案，不向设备发请求：`now`、`device_id`（目标本机设备，用于设备日志）、`clock_synced`；`latest` 是最新一条样本（`timestamp`、`age_seconds`、`quality`、`clock_synced`、`experiment_id`、`sensors`，以及 `channels` 里每个通道记录的 `level` 和 `on`），没有样本时为 `null`；`stage` 是当前阶段，包括它的 `project_name`、`round_number`、`stage_index`、`phase`、`sheet_number` 和 `attempt`（找不到时各为 `null`）、它的 `state`、每个通道的 `ownership`，以及仅在阶段处于 `running` 时运行单此刻要求的档位 `expected`（其他状态为 `null`）和 `planned`（时间窗内的计划：`light`、`exhaust`、`fan` 各一个 `[时间, 档位]` 点的列表，窗口起点一个、每次计划变化一个；阶段不在运行时为 `{}`；温度和湿度没有计划值）；没有当前阶段时 `stage` 为 `null`；`sensors`、`level_ranges` 和 `min_running_levels` 取自设备能力；`alerts` 是按严重程度计数的未处理告警；`readings` 是时间窗内的全部样本（不论是否属于阶段），格式和阶段读数相同。 |
| `GET` | `/wb/stages/{stage_id}/measurements` | 无 | `measurements`：该阶段所属实验的测量，包含已被更正的 |
| `GET` | `/wb/stages/{stage_id}/manual-tasks` | 无 | `stage_id`、`stage_state`、`timezone`、`on_time_seconds`、`early_seconds`、`now`，以及 `occurrences`：运行单的人工任务在阶段时间窗内的每一次（`task_id`、`kind`、`due_at`、`make_up_allowed`、`seconds`），带 `status`（`upcoming`、`open`、`done`、`late`、`skipped`、`missed`）和起作用的那条 `record`（没有时为 `null`）；阶段开始前为空 |
| `GET` | `/wb/stages/{stage_id}/history` | 无 | `history`（阶段的状态变化）和 `interventions`（该实验中属于本阶段的干预） |
| `GET` | `/wb/safety` | 可选查询参数 `greenhouse_id` 或 `device_id`，用于在多设备部署中指定目标本地 `DeviceCell` | `safety`：已批准的 `SafetyConfig`（含 `frozen`：每个传感器的 `minutes` 和 `max_gap_seconds`），没有批准过时为 `null`；`highest_version`：这台设备批准过的最高版本，没有生效的配置时（例如恢复之后）也照样给出，第一次批准之前为 `null`。新的批准必须高于它 |
| `GET` | `/wb/capabilities` | 可选查询参数 `greenhouse_id` 或 `device_id`，用于在多设备部署中指定目标本地 `DeviceCell` | `level_ranges`（`light`、`exhaust`、`fan`、`pump` 各一个 `[最小, 最大]`）、`min_running_levels`（控制器让某个通道运行的最低档位，来自 `exhaust_min_level`：`{"exhaust": 25}`，没有下限时为 `{}`）、`sensors`（设备上报的每个传感器名及其单位）和 `max_pump_seconds`（水泵一次最长运行时间）。取自设备能力和桥接自己的上限；控制台用它们给表单标出范围，读取失败时从不自己填值 |
| `GET` | `/wb/rulebook` | 无 | `version`、`sha256`、`sources`（各含 `id`、`citation`、`url`、`role`）和 `rules`（各含 `id`、`layer`、`enforcement`、`text_en`、`text_zh`、`sources`、`checked_by` 和 `replaced_by`）：检查所依据的设计规则手册。每个操作员读到的都一样；角色令牌以 `model_role` 被拒绝 |
| `GET` | `/wb/pwa/manifest.webmanifest` | 无 | 固定 Web App 清单（`application/manifest+json`），用于 `/workbench` PWA 外壳，不含任何用户或实验数据 |
| `GET` | `/wb/pwa/sw.js` | 无 | 最小静态外壳 Service Worker（`application/javascript`，`Service-Worker-Allowed: /workbench`），仅缓存静态外壳资源，绝不缓存任何接口或用户数据 |
| `GET` | `/wb/pwa/icon.svg` | 无 | 固定 DiAGRI SVG 应用图标（`image/svg+xml`） |

`GET /wb/experiments/{experiment_id}/variables` 返回该实验的测量可以使用的变量，也就是已声明的人工变量（已声明的 sensor 或 factor 变量不在其中）：`{"experiment_id": "...", "variables": [{"id", "label_en", "label_zh", "unit", "method", "min", "max", "deprecated"}]}`，按 `id` 排序。操作员和角色令牌都可以读取。没有任何阶段运行的实验以 `scope` 拒绝。`POST /wb/measurements` 在以下情况以 422 `param` 拒绝并列出每一个问题：实验没有声明变量、指标未声明（列出已声明的 ID）、变量种类不对、单位不对（给出正确单位）、数值超出 `min` 和 `max`（闭区间）。`POST /wb/protocols` 在以下情况以 422 `param` 拒绝并列出每一个问题：`variables` 为空或有重复、某个 ID 未知、是别名、或已弃用而更早的版本没有声明过、主要终点未声明或不是人工变量、处理的因子键不是目录里的因子 ID。见[变量目录](Variable-Catalog.md)。

已保存的协议版本不会被覆盖：`id` 和 `version` 相同而内容不同，会以 `state` 被拒绝。`POST /wb/drafts/run-sheet` 提交的新阶段，如果 `experiment_id` 已经属于项目的另一个轮次（包括中止的轮次），会以 `state` 被拒绝（`experiment_of_another_round`，参数是 `experiment_id` 和已经占用它的轮次 `round_id`）：换一个新的实验编号再提交。这一轮剩下的每个阶段都已经有运行单时，新阶段也会被拒绝（`round_stages_full`，参数是 `round_id` 和 `stage_total`）；给已有阶段提交更高版本不受限制。审批和启动路由只在轮次是 `stage_review` 且没有等待选择时放行，否则以 `state` 拒绝（`round_not_in_review`、`round_awaiting_choice`、`round_already_ended`）。`POST /wb/rounds/{round_id}/choice` 在这一轮还有阶段没有结束时拒绝 `redo`、`next` 和 `verify`（`round_stage_live`，参数是 `round_id`、`stage_id` 和 `state`），各阶段都已完成时拒绝 `redo`（`no_next_stage`）；请求带了 `stage_id`、而轮次现在等待选择的是另一个阶段时，这三种选择也被拒绝（`round_choice_stage_changed`，参数是 `round_id` 和现在等待的 `stage_id`）。`abort` 不因这些被拒绝。`POST /wb/rounds` 使用最新保存的版本。读取路由给出的 `run_sheet_digest` 就是审批记录里的那个摘要。再设一次预算只改上限，已记录的用量保留。`POST /wb/goals` 创建一个归编排 Agent 所有的研究任务；项目还没有预算，或者预算已经用完时，它以 `budget` 被拒绝。带 `request_id` 时，同一个操作员对同一个项目把同样的请求再发一次，得到的是第一次建的任务，并带 `"reused": true`；同一个 ID 下换了目标文本、轮次或约束条件，会以 `state` 被拒绝。不带 `request_id` 时，每次请求都新建一个任务。`POST /wb/tasks/{task_id}/end` 和 `POST /wb/tasks/{task_id}/retry` 处置一个待处理的模型任务。重试不会把任务移回 `in_progress`：调度器每个触发只运行一次，而任务留着它已经运行过的触发。所以原任务被结束（理由是 `retried as NEW_TASK_ID`），再新建一个任务，问题、角色、预算、父任务、约束、引用和关联 id 都相同，触发是 `FIRST_TRIGGER:retry:OLD_TASK_ID`（`FIRST_TRIGGER` 是这条链上第一个任务的触发）。模型无法抢先占用这个触发，也无法抢先占用系统自己生成的其他触发：创建任务的 Agent 工具遇到以 `followup:`（委派任务结束后给编排 Agent 的后续任务）、`audit:`（阶段审计）或 `goal:`（经 `POST /wb/goals` 发来的目标）开头的触发，或含 `:retry:` 的触发，会以 `state`（`trigger_id_in_use`）拒绝，什么也不创建。原任务有截止时间的，新任务的截止时间是重试后一天。`needs_review` 和 `reconcile` 的任务不由这两个路由处置：前者等的是对报告中确证性结论的复核，后者等的是它的计算作业（`POST /wb/compute/attempts/{attempt_id}/settle`）。这些路由路径里的 ID 为 1 到 100 个字符。分析路由冻结协议最新版本的分析脚本（这个版本下一旦有阶段启动，冻结就以 `state` 被拒绝），并在一份数据快照上把它运行一次；它们的检查顺序见[开展一轮研究](Run-a-Research-Round.md#运行冻结的分析)。

`request_id` 的规则和桥接 API 相同。`POST /wb/manual/{channel}` 和 `POST /wb/irrigation` 要求阶段处于 `manual` 状态；`POST /wb/pump/off` 不需要阶段，也不需要接管。对 `POST /wb/manual/pump`，`level` 为 1 会以 `pump_on_forbidden` 被拒绝。

控制台显示的文字由代码拼出，不取英文句子。一个代码属于某一族（`alert`、`finding`、`receipt`、`task_end`、`compute_error`、`compute_stuck`、`chat_end`、`estimate`），`params` 放句子要写出的值，控制台按页面语言写出文字。各族代码的完整清单在 `tests/web/fixtures/message-codes.json`，由 `scripts/export_message_codes.py` 从 `src/growbridge/codes.py` 导出。`message`、`error`、`reason` 和 `note` 保持英文、内容不变，供日志、旧客户端和通知使用。有代码之前存下的记录没有代码，控制台显示一句通用的话。

人起的名字显示出来，id 只进技术详情。处理相关的发现 `treatment_not_applied`、`no_replication` 和 `missing_control.unallocated` 在 `treatment`、`treatments` 或 `control` 里写处理的名字，在 `treatment_id`、`treatment_ids` 或 `control_id` 里写 id。`unknown_treatment` 和 `missing_control.undefined` 没有名字可写，仍写 id。计划浇水时没能确认水泵已关，任务记录以 `task_end` 族的 `pump_off_unconfirmed` 结束（无参数），它优先于这次运行自己的提前结束代码。因输出文件太多而被拒绝的取回带 `compute_error` 族的 `too_many_files`，参数是 `file_count` 和 `limit_count`；其余输出上限仍是 `output_limit`。

| 状态码 | 什么情况 | 响应体 |
| --- | --- | --- |
| 401 | 拒绝码 `session` | `{"detail": {"code": "<code>", "message": "<text>"}}` |
| 403 | 本表没有单独列出的其他所有拒绝码 | 同样的结构 |
| 409 | 拒绝码 `state`；打开 `multi_user` 时还有 `lock_taken` 和 `greenhouse_busy` | 同样的结构 |
| 429 | 拒绝码 `locked` | 同样的结构 |
| 503 | 拒绝码 `unavailable`：别的程序占用了请求要写的数据库（原因 `database_locked`），或工作台没有带设备备注存储（运行时总会带上） | 同样的结构 |
| 404 | `GET /wb/receipts/{request_id:path}` 的 ID 不存在 | `{"detail": {"code": "state", "message": "Unknown request id", "reason": "unknown_request", "params": {"request_id": "<id>"}}}` |
| 422 | `level` 超出该通道的范围，测量记录没有被接受，或者协议的 ID 或版本超出范围、含有非有限的数 | `{"detail": {"code": "param", "message": "<text>"}}` |
| 422 | 请求体没有通过校验，包括运行单里有非有限的数，以及安全配置或运行单里有重复的 id 或超出范围的值（见上面关于模型的一段） | 校验错误列表；请求里的 NaN 或无穷大以文本形式回显。接收密钥的路由（`/wb/login`、`/wb/reauth`、`/wb/admin/operators`、`/wb/admin/operators/secret`）不会重复所发送的内容：它们的错误里没有 `input` |

### 多用户路由

打开 `multi_user` 时挂载（[`workbench/greenhouses.py`](../../../src/growbridge/workbench/greenhouses.py)、[`workbench/admin.py`](../../../src/growbridge/workbench/admin.py)）。此时其余每个路由也检查调用者：操作员只看到并操作自己拥有的项目，动阶段还要锁着它的温室；别人的对象按"不存在的编号"回答。`GET /wb/me` 增加 `multi_user`、`role`、`greenhouses`。`POST /wb/drafts/run-sheet` 拒绝角色令牌（`model_role`）：模型只能通过绑定任务的工具起草运行单。阶段、实验变量、回执和告警这四个读取也拒绝角色令牌（`model_role`，原因 `role_token_unscoped`），而且在查找任何对象之前就拒绝：角色令牌不绑定任务，没有可以限定的项目。`GET /wb/me` 仍然回答角色令牌。每个读取路由遵循哪条规则，列在 [`workbench/visibility.py`](../../../src/growbridge/workbench/visibility.py)。

| 方法与路径 | 谁可以 | 请求体 | 回答 | 拒绝码 |
| --- | --- | --- | --- | --- |
| `GET /wb/greenhouses` | 操作员 | | `greenhouses`：`id`、`name`、`state`（`free`、`mine`、`taken`）、`locked_at`、`controlled`（本系统驱动它的设备；只有这个温室能运行阶段、显示环境和安全限值）；管理员另有 `holder`。设备测试：`testable`、`test_running`（通道或 `null`）、`test_unsettled`（`test_id`、`channel`、`state`，或 `null`）、`test_seconds`（按通道）、`test_by_hand`（设备在手动控制中时为 `true`：交还设备后才能测试）；只对调用者锁定的温室给出，其余为 `false`/`null` | |
| `POST /wb/greenhouses/lock` | 操作员，需重新认证 | `greenhouse_ids`（1 到 64 个） | `locked` | `lock_taken`、`state` |
| `POST /wb/greenhouses/{greenhouse_id}/release` | 锁定它的操作员 | `plants_removed`（必须为 `true`） | `released` | `not_lock_holder`、`greenhouse_busy`、`state`（`plants_not_removed`：没有确认植物已搬走；`device_test_unsettled`：有设备测试正在进行或没能还原） |
| `POST /wb/greenhouses/{greenhouse_id}/test/{channel}` | 锁定它的操作员 | 路径里的 `channel`：`light`、`exhaust`、`fan`、`pump` | 测试结束后：`test_id`、`channel`、`test_level`、`seconds`、`result`（`restored`、`restore_failed`、`protected`、`not_run`：设备没有接受测试值）、`actions` | `not_lock_holder`、`state`（`device_test_not_local`、`device_test_not_idle`、`device_test_running`、`device_test_unsettled`、`device_test_protected`）、`unsettled`（`ledger_locked`、`ledger_unwritable`：什么也没有写；`device_test_not_put_back`：测试值已经写出，控制记录空出来后系统自己改回原来的设置）、`not_connected`、`controls_disabled`、水泵限制 |
| `POST /wb/greenhouses/{greenhouse_id}/tests/{test_id}/retry` | 锁定它的操作员 | | 同上 | `not_lock_holder`、`state` |
| `POST /wb/greenhouses/{greenhouse_id}/tests/{test_id}/settle` | 锁定它的操作员 | `note`（1 到 500 字） | `settled` | `not_lock_holder`、`state`、`param` |
| `GET /wb/greenhouses/{greenhouse_id}/tests` | 锁定它的操作员、管理员 | | `tests`（最近 20 条）：`test_id`、`channel`、`operator`、`state`（`running`、`done`、`restore_failed`、`settled_onsite`）、`result`、`started_at`、`ended_at`、`note` | `not_lock_holder` |
| `GET /wb/greenhouses/{greenhouse_id}/devices` | 锁定它的操作员、管理员 | | `greenhouse_id`；`mode`（`hand`：调用者的手动控制；`takeover`：调用者接管了正在运行的阶段；`closed`）；`refusal`（写入为什么关闭：`code`、`reason`、`params`、`message`；否则为 `null`）；`session`（这台设备未结束的手动控制，或 `null`）；`stage_id`；`state`（控制器回读：`levels`、`modes`、`outlets`、`at`；每次调用读一次，只对本系统驱动的设备）和 `state_error`；`outlets`（`number`、`role`：`switch` 加它供电的 `channel`、`with_light`、`pump` 或 `none`；`on`）；`ranges`；`max_pump_seconds`；`pump_cooldown_seconds`；`protected`（安全规则正在控制的通道）；`actions`（这次手动控制最近的写入，仅 `hand` 模式） | `not_lock_holder` |
| `POST /wb/greenhouses/{greenhouse_id}/hand` | 锁定它的操作员，需重新认证 | | `session`：`session_id`、`greenhouse_id`、`device_id`、`operator`、`right_number`、`started_at`、`ended_at`、`end_reason`、`ended_by`；调用者已有未结束的手动控制时返回它 | `not_lock_holder`、`state`（`devices_not_local`；`devices_stage_running`：请到阶段页面接管；`devices_not_idle`、`device_test_running`、`device_test_unsettled`、`hand_open`） |
| `POST /wb/greenhouses/{greenhouse_id}/hand/back` | 锁定它的操作员 | | `session`，带 `ended_at`，`end_reason` 为 `hand_back` | `not_lock_holder`、`state`（`hand_not_taken`） |
| `POST /wb/greenhouses/{greenhouse_id}/devices/level/{channel}` | 锁定它的操作员 | 路径里的 `channel`：`light`、`exhaust`、`fan`；`level`（整数：灯光和排风 0 到 100，风扇 0 到 10）、`request_id`、`note`（最多 200） | 这次动作及其回读（`state`、`confirmed_level` 等） | `not_lock_holder`、`param`（`level_out_of_range`）、`state`（`hand_not_taken`、`hand_taken`、`devices_protected`）、写入类拒绝码 |
| `POST /wb/greenhouses/{greenhouse_id}/devices/outlet/{number}` | 锁定它的操作员 | `on`（`true` 或 `false`）、`request_id`、`note` | 这次动作，`channel` 是插座供电的设备，`outlet` 是插座编号 | 同上，另有 `param`（`outlet_not_switchable`：这里只能开关排风和风扇的插座） |
| `POST /wb/greenhouses/{greenhouse_id}/devices/pump` | 锁定它的操作员，现场入口 | `seconds`（大于 0，最多 60，且不超过 `max_pump_seconds`）、`request_id`、`note` | 运行结束后的动作，带 `ran_seconds` | 同上，另有 `entry`（`onsite_only`） |
| `POST /wb/greenhouses/{greenhouse_id}/devices/pump/off` | 锁定它的操作员或管理员 | `request_id` | 这次动作 | `not_lock_holder`、`state`（`devices_not_local`），以及 `POST /wb/pump/off` 的拒绝码，两者是同一个操作；不需要先开始手动控制，也不会因安全规则被拒绝 |
| `GET /wb/admin/operators` | 管理员 | | `operators`：`name`、`role`、`created_at`、`disabled_at`、`unfinished_stages`；`events`（最近 200 条，新的在前）：`name`、`action`（`add`、`disable`、`reset_secret`）、`actor`（`null` 表示命令行）、`detail`（添加账号时的角色）、`at` | `admin_only` |
| `POST /wb/admin/operators` | 管理员，需重新认证 | `name`（1 到 64 个字符，不能含 `:`；早先已存的含 `:` 的账号照常可用）、`secret`、`role` | `name`、`role` | `admin_only`、`param`（`operator_name_length`、`operator_name_characters`、`operator_exists`、`secret_length`、`param_not_in_choices`） |
| `POST /wb/admin/operators/disable` | 管理员，需重新认证 | `name` | `disabled` | `admin_only`、`param` |
| `POST /wb/admin/operators/secret` | 管理员，需重新认证 | `name`、`secret` | `reset` | `admin_only`、`param` |
| `GET /wb/admin/locks` | 管理员 | | `locks`、`events` | `admin_only` |
| `POST /wb/admin/greenhouses/{greenhouse_id}/release` | 管理员，需重新认证 | `note`（1 到 500 字） | `released` | `admin_only`、`greenhouse_busy` |
| `POST /wb/admin/projects/{project_id}/owner` | 管理员，需重新认证 | `owner`、`note` | `project_id`、`owner` | `admin_only`、`state`（原所有者仍可操作、有未结束阶段，或新所有者不可用） |
| `POST /wb/projects/{project_id}/autonomy`（仅在打开 `autonomy_enabled` 时） | 项目所有者，需重新认证 | `on`（`true` 或 `false`）、`days`（整数，1 到 30；打开时必填，关掉时忽略） | [项目的自主开关](The-Five-Agents.md#项目的自主开关)：`state`（`on`、`off`，或按关处理的 `unsure`）；最近一次打开的 `switched_by`、`switched_at`、`until`；它结束的 `ended_by`（自己结束时为 `null`）、`ended_at`、`end_reason`（`switched_off`、`expired`、`owner_changed`、`account_disabled`、`clock_changed`、`recovery_changed`）；`can_switch`（调用者就是所有者）、`notifies`（设置了通知渠道）、`now`（服务器的时钟）、`default_days`、`max_days`。时间是 epoch 秒；不适用的为 `null` | `model_role`、`not_owner`（管理员操作别人的项目）、`state`（`record_not_found`）、`param`（`autonomy_days`） |

每个拒绝都会说明原因。工作台路由的 `detail` 对象多出 `reason`（`denial` 族的一个代码，没有原因的拒绝为 `null`）和 `params`（对象，原因不带参数时为空）：`{"detail": {"code": "<code>", "message": "<text>", "reason": "<reason>", "params": {}}}`。桥接路由的 `detail` 仍是字符串，响应体多出顶层的 `code`、`reason` 和 `params`。粗码和状态码不变，`message` 仍是英文文本。一个原因属于一个粗码（它的 `of`）；控制台按页面语言写出该原因的句子，旧客户端或没有原因时退回到粗码。`tests/web/fixtures/message-codes.json` 的 `denial` 族列出每个原因及其 `params`、`action`（控制台给出的下一步）和 `of`。表单字段在发出请求之前显示的文字由控制台自己给出（`msg.validation.*`），不属于这个 API。模型看到的仍是 `Error: denied (<code>): <message>`，看不到原因。

## MCP 工具

来源：[`mcp_server.py`](../../../src/growbridge/mcp_server.py)。`growbridge mcp` 通过标准输入输出运行名为 `spiderfarmer-growbridge` 的服务。每个工具都带着令牌调用桥接 HTTP API。仅桥接模式有 8 个工具，DiAGRI 模式只有 3 个读取工具。

| 工具 | 仅桥接模式 | DiAGRI 模式 | 输入 | 调用 |
| --- | --- | --- | --- | --- |
| `get_health` | 有 | 有 | 无 | `GET /health` |
| `get_status` | 有 | 有 | 无 | `GET /status` |
| `get_history` | 有 | 有 | 可选 `hours`（默认 24）、`limit`（默认 500） | `GET /history` |
| `set_light` | 有 | 无 | `brightness_percent`、`request_id` | `POST /control/light` |
| `set_exhaust` | 有 | 无 | `speed_percent`、`request_id` | `POST /control/exhaust` |
| `set_fan` | 有 | 无 | `level`、`request_id` | `POST /control/fan` |
| `set_outlet` | 有 | 无 | `number`、`on`、`request_id` | `POST /outlet` |
| `run_pump` | 有 | 无 | `seconds`、`request_id` | `POST /pump` |

## 模型角色的工具

来源：[`agents/tools.py`](../../../src/growbridge/agents/tools.py) 的 `ROLE_TOOLS`，以及 [`handlers_orchestrator.py`](../../../src/growbridge/agents/handlers_orchestrator.py)、[`handlers_planner.py`](../../../src/growbridge/agents/handlers_planner.py)、[`handlers_researcher.py`](../../../src/growbridge/agents/handlers_researcher.py)、[`handlers_report.py`](../../../src/growbridge/agents/handlers_report.py)、[`handlers_auditor.py`](../../../src/growbridge/agents/handlers_auditor.py)、[`handlers_literature.py`](../../../src/growbridge/agents/handlers_literature.py)、[`literature_cards.py`](../../../src/growbridge/agents/literature_cards.py)、[`handlers_memory.py`](../../../src/growbridge/agents/handlers_memory.py) 和 [`handlers_common.py`](../../../src/growbridge/agents/handlers_common.py) 里的处理函数。编排 Agent 有 9 个工具，计划 Agent 有 9 个，研究 Agent 有 10 个，监察 Agent 有 7 个，文献 Agent 有 10 个。这些工具由守护进程内部的模型调用，既不是 HTTP 路由，也不是 MCP 工具。

"类别"取值为 `read`、`write`、`web`（结果是不可信的网页内容）或 `sandbox`。一个角色在一次运行里调用过 `web` 工具之后，它的 `write` 和 `sandbox` 工具在这次运行的剩余部分都会被拒绝，只有文献 Agent 的 `propose_evidence_card` 和 `report_no_sources` 例外：卡要对照这次运行存档的原文核对，并以“未核实”保存；报告只改变这个任务自己的记录。输入里有未知字段时校验失败。被拒绝时，模型收到的是一条错误结果，格式为 `Error: denied (<code>): <message>`。

| 角色 | 工具 | 类别 | 必填输入 | 作用 |
| --- | --- | --- | --- | --- |
| orchestrator | `get_project_state` | read | `project_id` | 读取项目的任务和当前活动阶段；带 `round_id` 时还读取轮次状态和它的各个阶段。 |
| orchestrator | `get_run_status` | read | `stage_id` | 读取一个阶段的状态和近期历史。 |
| orchestrator | `create_research_task` | write | `project_id`、`owner_role`、`question`、`trigger_event_id`、`correlation_id` | 给计划 Agent、研究 Agent 或文献 Agent 创建一个研究任务。`depends_on`（同一项目里最多 5 个任务 id）让任务等到它们都结束才运行；不存在或属于别的项目的 id 以 `dependency_not_found` 拒绝。文献搜索关闭时派给 `literature` 以 `unavailable` 拒绝。 |
| orchestrator | `delegate_task` | write | `project_id`、`to_role`、`goal`、`budget`、`trigger_event_id`、`correlation_id` | 带完整交接信息，给计划 Agent、研究 Agent 或文献 Agent 创建一个研究任务；`depends_on` 的用法同 `create_research_task`。要等待的任务在每个依赖以任何状态结束后才运行，它的上下文列出每个依赖的 id、角色、状态和卡号。 |
| orchestrator | `get_task_status` | read | `task_id` | 读取正在运行的任务或它下面委派出去的任务的状态、它的产物 ID，以及它在等待时所等的前置任务（编号、角色、状态、截止时间）。 |
| orchestrator | `read_artifact` | read | `artifact_id` | 核对摘要后读取一个已登记的文本产物。 |
| orchestrator | `query_evidence` | read | 无 | 与计划 Agent 的 `query_evidence` 是同一个搜索、同一段说明；编排 Agent 在派文献搜索之前，用它查已有的卡是否覆盖某个作物和主题。 |
| orchestrator | `list_project_rounds` | read | 无 | 从最新的开始列出本项目的轮次，每页 `limit` 轮（默认 10，最多 20）；用 `before_round_id` 取下一页。每一轮给出状态、协议、各阶段、数据快照（版本、是否完整、是否已作废，以及 `confirmatory_run`：`missing`、`pending`、`done`、`failed`、`not_registered` 或 `unknown`），还有报告的结论等级和结论，或者报告为什么不能用。它会写明略去了几个轮次、阶段和快照。见[五个 Agent](The-Five-Agents.md#每个角色都能查到的项目情况)。 |
| orchestrator | `read_round_history` | read | `round_id` | 读取本项目以前某一轮的完整记录：报告（或它为什么不能用：`invalid`、`held_out`、`unavailable`）、人做的决定，以及该轮运行期间设备上的经历。别的项目的轮次按不存在处理。只作背景。 |
| planner | `get_device_capabilities` | read | 无 | 读取设备的传感器、通道和档位范围。 |
| planner | `find_prior_runs` | read | `experiment_id` | 列出一个实验的数据快照和测量条数。 |
| planner | `check_experimental_design` | read | `project_id`、`protocol_id` | 检查一份已保存的研究协议的设计。 |
| planner | `estimate_sample_size` | read | `effect`、`sd` | 估算需要多少个区组（并行时是轮数）。 |
| planner | `validate_run_sheet` | read | `run_sheet` | 校验运行单，但不保存。带 `round_id` 时，还会像 `save_plan_draft` 一样检查运行单是否执行了本轮分配的处理。 |
| planner | `query_evidence` | read | 无 | 按 `ids`、`text` 或 `variable` 搜索任务所在项目看得到的证据卡；每张卡标明操作员是否已核实以及它的状态。已被取代、已撤回或依赖失效的卡不出现在搜索结果里，只计入 `hidden_inactive`；按 ID 点名要时，只返回它的状态和替代它的卡。 |
| planner | `save_plan_draft` | write | `round_id`、`run_sheet` | 提交运行单草稿，等操作员审阅。它不做审批。没有执行本轮分配处理的运行单（`treatment_not_applied`）不会保存；唯一的例外是问题只在于设备无法设成处理的值（旧协议里可能有）：值不是数字，或者档位是 70.5 这样的小数，而运行单设的是紧挨着它下方的整数档位（70）。这时该发现不阻断，草稿会保存。 |
| planner | `list_project_rounds` | read | 无 | 与编排 Agent 相同。 |
| planner | `read_round_history` | read | `round_id` | 与编排 Agent 相同。 |
| researcher | `inspect_stage_data` | read | `task_id`、`stage_id` | 按冻结会用的时间窗汇总一个已启动阶段的数据（覆盖率、缺口、样本数、各通道取值范围、各指标的人工测量、人工任务是否按时完成、已有快照），不写入任何东西。留出批次的测量只给条数。 |
| researcher | `freeze_dataset` | write | `task_id`、`stage_id` | 把一个阶段的数据冻结成经过校验的数据快照；带 `round_id` 且快照完整时，还会推进轮次。 |
| researcher | `query_evidence` | read | 无 | 与计划 Agent 的 `query_evidence` 是同一个搜索，说明也相同。 |
| researcher | `run_local_analysis` | sandbox | `task_id`、`snapshot_id`、`script` | 在沙箱里对一个数据快照运行探索性脚本。回答里的 `stopped_by` 写明停下脚本的限额（`timeout`、`memory` 或 `cpu`）；脚本自己结束时为 null。 |
| researcher | `submit_compute_job` | write | `task_id`、`template_id` | 按已登记的模板提交一个计算作业。 |
| researcher | `get_compute_job` | read | `task_id`、`attempt_id` | 读取任务所属项目的计算作业的状态。 |
| researcher | `fetch_compute_artifacts` | write | `task_id`、`attempt_id` | 取回并校验任务所属项目的计算作业的输出。 |
| researcher | `publish_research_report` | write | `task_id`、`protocol_id`、`treatment_id`、`snapshots` | 发布本轮的报告；带 `round_id` 且报告为最终版时，还会交付轮次。引用的快照里至少要有一份属于这一轮：这一轮用的是别的协议时以 `snapshots_other_protocol` 拒绝，没有任何引用的实验在这一轮运行时以 `snapshot_round_mismatch` 拒绝，什么都不会发布。引用了几个轮次的报告可以交付其中任何一轮。返回 `treatment_check`：设备记录的档位和分配处理不符的轮次（按方案偏离计算），以及样本里没有档位、无法核对的轮次；`manual_task_check`：每轮计划的人工任务数和没有按时完成的次数；`server_notes`：服务器加进报告的每条说明，含中英文。别的项目的留出集 `holdout_id` 按不存在的留出集拒绝，它的那一次读取不会被用掉。 |
| researcher | `list_project_rounds` | read | 无 | 与编排 Agent 相同。 |
| researcher | `read_round_history` | read | `round_id` | 与编排 Agent 相同。 |
| auditor | `get_project_state` | read | `project_id` | 与编排 Agent 相同。 |
| auditor | `get_run_status` | read | `stage_id` | 与编排 Agent 相同。 |
| auditor | `inspect_stage_data` | read | `task_id`、`stage_id` | 与研究 Agent 相同：在冻结会用的时间窗口内汇总一个已开始阶段的数据，不写入任何东西。 |
| auditor | `get_stage_records` | read | `task_id`、`stage_id` | 读取一个已开始阶段的计划和记录：运行单、人工任务及其状态和记录、测量值，以及该阶段未处理的告警。 |
| auditor | `list_project_rounds` | read | 无 | 与编排 Agent 相同。 |
| auditor | `read_round_history` | read | `round_id` | 与编排 Agent 相同。 |
| auditor | `raise_audit_finding` | write | `task_id`、`stage_id`、`severity`、`summary` | 发出一条建议性的 `audit_finding` 告警（`info` 或 `warning`），可附若干行 `evidence`。它不暂停任何东西，也不改动别的东西。 |
| literature | `query_evidence` | read | 无 | 与计划 Agent 的 `query_evidence` 是同一个搜索，说明也相同。 |
| literature | `search_papers` | web | `query` | 在 OpenAlex 检索论文（`limit` 默认 5，最多 10）。每条记录连同由标题和摘要组成的文本一起存档。结果给出 DOI、标题、年份、期刊、前三位作者、被引次数、摘要（截到 1500 字符）、开放全文链接、`source_id`（存档的记录）和 `text_id`（它的文本）。 |
| literature | `search_web` | web | `query` | 做一次网页搜索（Anthropic 的网页搜索工具），只返回网址、标题和网页时间，从不返回网页正文。一次运行最多 `web_searches_per_run` 次；花费计入项目的费用预算，收到回复后失败的搜索也计入。 |
| literature | `fetch_source` | web | `url` | 抓取一个公开的网页或 PDF（`http` 或 `https`，只限公网地址，最大 `max_source_bytes`），把原始字节和抽出的文本存档，返回文本的第一页以及 `source_id`、`text_id`、`final_url` 和 `pages`。一次运行最多 `fetches_per_run` 次。被拒绝的抓取什么也不存，并说明原因；服务器即使在主机名或媒体类型的格式之内也能写进文字，所以文件类型只在属于一份固定的常见类型清单时才照写，主机名只在就是 `url` 的主机时才照写（重定向选的主机写成 `redirect`），其余一律写成 `unrecognised`。 |
| literature | `read_source` | web | `text_id` | 读这次运行抓取或检索到的一段文本的第 `page` 页（从 1 开始）；别的文本以 `source_not_read_in_run` 拒绝。只读本地存档。 |
| literature | `propose_evidence_card` | write | `task_id`、`source_class`、`citation`、`claim`、`source_id`、`quote` | 存一张“未核实”的证据卡，引用这次运行读过的一份来源（`source_id` 来自 `search_papers` 或 `fetch_source`）；原句必须在这份来源的存档文本里。还可以给出 `value`、`unit`、`variable`、`conditions`、`crop_taxon`、`cultivar`、`growth_stage`（从固定列表里选）、`conditions_note` 和 `doi`。返回 `card_id`、`verified`（总是 false）、三项 `checks` 和一句说明。调用过 `web` 工具之后仍然可用。 |
| literature | `report_no_sources` | write | `task_id`、`topics` | 记下检索没有找到可用来源的主题（1 到 10 个，每个是列表里的主题，可附目录里的 `variable`、`crop_taxon` 和 `growth_stage`），并把这份报告连同这次运行的检索词一起存档。返回 `report_id` 以及主题数和检索词数。调用过 `web` 工具之后仍然可用。 |
| literature | `propose_evidence_relation` | write | `task_id`、`kind`、`card_id`、`reason` | 提议一张卡（`card_id`）取代另一张卡（`other_card_id`）或与它矛盾；或者用 `retracts` 提议收回 `card_id` 这张卡，这时不填 `other_card_id`。`supersedes` 里 `card_id` 是新卡，`other_card_id` 是被它取代的旧卡。提议保持待定，操作员确认之前不改变任何卡。调用过 `web` 工具之后不再提供。 |
| literature | `list_project_rounds` | read | 无 | 与编排 Agent 相同。 |
| literature | `read_round_history` | read | `round_id` | 与编排 Agent 相同。 |

证据卡。`propose_evidence_card` 需要调度器正在运行的任务，而且这个任务必须是文献任务（其他任务以 `wrong_task_kind` 拒绝）；计划 Agent 只读卡、引用卡。不管输入怎么写，卡片都以“未核实”保存，来源记为 `model:literature` 和任务 ID：输入里没有核实字段，多余的字段会被拒绝。卡引用的必须是这次运行自己读过的来源：不是这次运行从 `search_papers` 或 `fetch_source` 得到的 `source_id` 以 `source_not_read_in_run` 拒绝；`quote` 在统一空白之后不足 20 个字符的以 `quote_too_short` 拒绝；`quote`（最多 600 个字符）在统一大小写、空白、换行连字符、引号和破折号之后不在这份来源的存档文本里，以 `quote_not_in_source` 拒绝。原文网址、访问日期，以及原句出自全文还是摘要，都取自这次运行的记录，从不取自输入。另外两项核对只提示、不拒收，存为这张卡的核对记录：`value` 是否按原样出现在原句里；卡的 DOI（输入给的，或者记录本身的）是否是这次运行找到的某篇论文的 DOI，并且那篇论文的标题出现在 `citation` 里。拒绝只说明字段和目录条目，从不复述模型写的文字。输入里也没有 `calibrated` 字段：模型不能声称已校准，所以提议的卡以“未校准”保存，即使操作员核实之后，`uncalibrated` 提示仍然保留，直到操作员核实时用 `calibrated: true` 证明校准过（这个证明随核实记录一起保存；第一次核实为准）。操作员自己录入的卡，保留操作员录入的 `calibrated` 值。模型不能提议 `local` 卡：`source_class` 只能是 `paper` 或 `handbook`，因为只有操作员才能把本地测量记成证据。任何类别的未核实卡，包括 `local`，在运行单的审阅里一律带 `unverified_source` 提示，直到操作员核实。卡 ID 由服务器生成，一个任务最多提议 20 张卡（`quota`）。只有操作员能核实一张卡，经 `POST /wb/evidence/{card_id}/verify`；那会追加一条记录，卡片原文永不改动。提议的卡可以带和操作员录入的卡相同的适用范围字段（`variable`、`conditions`、`crop_taxon`、`cultivar`、从 `germination`、`seedling`、`vegetative`、`flowering`、`fruiting`、`whole_cycle` 里选的 `growth_stage`、`conditions_note`），按目录做同样的检查；检查不通过以 `param` 拒绝。

没有来源。`report_no_sources` 同样需要调度器正在运行的文献任务；这次运行在之前的轮次里还没有成功检索过（`search_papers` 或 `search_web`）时以 `no_search_in_run` 拒绝，什么也不写（同一轮里的检索还不算）。它把 `{"topics": [...], "queries": [...]}`（给出的主题，和这次运行发出的检索词）写成规范 JSON 存进来源存档，并登记为这个任务的一条 `no_sources_report` 产物，产物参数里只有主题。文献运行提议过至少一张卡、或者报告过没有来源，才算完成；两样都没有的运行需要处理。运行到时长上限时，如果已经交付了其中一样，按正常完成结束。

证据关系。`propose_evidence_relation` 同样需要调度器正在运行的文献任务（其他任务以 `wrong_task_kind` 拒绝），并且只在这次运行的第一次检索或抓取返回之前提供。它把提议存成待定，记下 `model:literature`、任务 ID 和提出它的项目，返回 `relation_id`；一个任务最多提议 10 条关系（`quota`）。提议时适用和操作员一样的规则（项目看不到的卡视为不存在），操作员确认时再检查一遍。待定的提议不改变任何卡：它只会让引用这张卡的运行单在审阅里出现 `pending_relation` 提示。只有操作员能确认、驳回或撤销关系，经上面三条路由；模型没有这样的工具，它写的理由也不会离开它自己的项目。

研究 Agent 的工具只要涉及快照、阶段、轮次或计算提交，就必须带 `task_id`。这个编号要和调度器正在运行的任务比对，而不是照单全收：任何其他编号、别的角色的任务、以及在调度运行之外发起的调用，都会以 `scope` 被拒绝；其他项目的阶段、轮次或快照同样以 `scope` 被拒绝。

另外两个角色以同样的方式绑定。编排和计划 Agent 调用里的每个 `project_id`、`round_id`、`stage_id` 和 `experiment_id`，都必须属于正在运行的任务所在的项目，而且该实验必须只有一个所属项目。`get_task_status` 只回答正在运行的任务和它下面委派出去的任务；`read_artifact` 只回答本项目任务的产物；`delegate_task` 只接受正在运行的任务作为 `parent_task_id`。以上情况都以 `scope` 拒绝。

`growbridge serve` 构建的守护进程里，`literature_search` 打开时（默认打开，见[配置参考](Configuration-Reference.md)）文献 Agent 的 `search_papers`、`search_web` 和 `fetch_source` 可用；关闭时它们返回 `denied (unavailable)`。它们读到的一切都存档在 `<data_dir>/sources` 下，以 sha256 命名，并在任务上记一个 `source_snapshot` 产物。`submit_compute_job`、`get_compute_job` 和 `fetch_compute_artifacts` 只在配置了计算服务时才可用（见[启用 DiAGRI](Enable-DiAGRI.md)第 5 步），否则同样返回 `denied (unavailable)`。计算输入的 `ref` 是 `<快照 id>` 或 `<快照 id>/<文件>`，服务只接受任务所属项目的、已通过校验且不含留出结果的快照；其他一律在任何字节离开本机之前被拒绝。`get_compute_job` 和 `fetch_compute_artifacts` 对别的项目的任务提交的作业，回答和不存在的作业完全一样，而且在询问后端或创建文件夹之前就回答。工作台的四个计算路由只在有计算服务时存在。沙箱在 macOS（`sandbox-exec`）和装了 bubblewrap 的 Linux（`/usr/bin/prlimit` 下的 `/usr/bin/bwrap`，运行在 `systemd-run --user` 的 scope 里）上可用；在其他系统上，或者 Linux 的自检没有通过时，`run_local_analysis` 返回 `denied (sandbox_unavailable)`。

`agents/tools.py` 的 `CONTROL_TOOLS` 列出了 14 个阶段和设备控制类的工具名，任何模型角色都拿不到它们。这些名字都没有对应的处理函数。

## 另见

- [拒绝码与事件类型](Denial-Codes-and-Events.md)
- [配置参考](Configuration-Reference.md)
- [CLI 参考](CLI-Reference.md)
- [控制与安全模型](Control-and-Safety-Model.md)
- [Agent 一览](The-Five-Agents.md)
- [术语表](Glossary.md)
