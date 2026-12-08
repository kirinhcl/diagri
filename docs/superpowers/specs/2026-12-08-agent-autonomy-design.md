# Agent 自主模式：自己补缺口、自己批准启动，研究者事后审核（设计）

**日期：** 2026-12-08 · **状态：** 待研究者审核 · **分支：** `docs/agent-autonomy-design`

**它改了什么。** 这份设计推翻两份已批准设计里的几条决定：

| 原来的决定 | 现在（研究者 2026-12-08 定） |
| --- | --- |
| [2026-11-27 引导设计](2026-11-27-ai-guided-setup-design.md) §2 反目标："模型能保存协议，或者模型的输出不经人点选就进了协议" | 在**打开了自主模式的项目**里，模型可以保存新的协议版本、补目录条目、批准并启动阶段；研究者事后审核，可以回滚 |
| 同上：目录条目只能由管理员确认 | 自主项目里模型补的条目当场生效，标"模型确认、未审核"，研究者事后审核 |
| [2026-12-08 目录提议设计](2026-12-08-catalog-proposals-design.md) §2：处理因子的提议（4b）等第 3 块（人工施加的处理） | **设备能施加的因子**现在就能提议（人和模型都可以）；只有设备施加不了的因子（如营养液浓度）还等第 3 块 |

其余规则不变：目录条目定义字段永不改变、没有证据不算"已施加"、设备安全规则不归模型管。

## 1. 意图

研究者原话：

- "我要的不仅仅是添加光周期，我要的是在遇到类似的问题后 agent 可以自己解决这个问题，给予 agent 更多权限"
- "agent 自己改协议并补上光周期，我事后审核"
- "let the agent approve and start the stage too"

研究者在设计问答里定的（2026-12-08）：

- 模型改协议时可以连分析计划（主要终点、方法、排除规则、冻结的分析脚本、随机种子）一起改；在模型改过、研究者还没认可的计划下得到的结果算探索性。
- 模型启动一个阶段后，这个阶段正常结束时，接着起草、批准并启动同一轮次的下一个阶段；新轮次（新植物）仍要研究者给目标、占用温室。

触发的例子（2026-12-08）：银桦光周期项目的协议把光照处理写成 0–100 的档位，而研究问题要的是日长不同、光强相同；对照因此会变成 1% 的光。规划 agent 发现了，却只能停在 `needs_attention`，让研究者去改协议。引导页面在处理块上也只显示"自己填 / 目录里没有……需要先提议一个新条目"，因为目录里唯一的处理因子是光照档位，处理因子又不能提议。

研究者要的是：agent 从发现缺口到植物得到光照，一路自己做完；研究者事后看它做了什么、为什么，认可或回滚。

## 2. 目标、非目标、反目标

目标

- 研究者可以给单个项目打开自主模式。打开后，模型在这个项目里能：保存新的协议版本、把还没启动过的轮次改指向新版本、补目录条目（包括设备能施加的处理因子）、批准运行单、启动阶段、重试停下来的任务。
- 银桦这样的缺口，模型在一次规划运行里自己补完：加光周期因子 → 改协议 → 改轮次指向 → 存运行单草稿；随后协调 agent 批准并启动。
- 模型启动的阶段正常结束后，模型接着跑同一轮次的下一个阶段。
- 每一步模型操作都留下记录：哪个角色、哪个任务、为什么、改了什么；记录和改动在同一个事务里写入。
- 研究者在一个审核列表里逐条认可或拒绝；拒绝会按操作类型回滚（§5.8），不删除任何数据。
- 没审核的东西一路带着标记进入分析和训练导出。
- 光周期这类"设备能施加"的因子变成数据：新因子只要落在已支持的施加方式上，就不需要新代码，人和模型都能提议。
- 没打开自主模式的项目，行为和今天逐字节相同。

非目标

- 设备施加不了的因子（营养液浓度等，属于第 3 块"人工施加的处理"）。
- 模型写代码、开 PR 来补系统没有的能力（方案 C，§4）。一个缺口如果需要新的施加方式，模型照旧停下，说清楚缺什么。
- 人在工作台上结束或重试一个 `needs_attention` 任务的按钮（#53 发现今天没有这条路；本设计只给模型一条重试路径）。
- 跨部署同步本地目录条目；本地条目的别名、弃用、`refs`。

反目标（即使功能能用，出现这些也算失败）

- 有一次模型操作没有记录，或者记录成了某个人做的。
- 模型改了研究问题、假设、作物、批次、物种或品种。
- 在模型改过、还没认可的分析计划下得到的结果，被当作验证性结果报告或导出。
- 模型在项目负责人没有占用的温室里启动了阶段。
- 任何一项自动检查对模型操作放宽了（阻断性发现、处理核对、能力版本、安全规则、水泵上限、联锁、"同一温室只有一个运行中的阶段"）。
- 一个处理因子没有经过运行单核对和运行后的设备记录核对，报告却当作已施加。
- 回滚删除了数据，或者改了已发布目录条目的定义字段。
- 没打开自主模式的项目，协议摘要、目录摘要或运行单检查结果变了。
- 关掉自主模式后，模型还能再做一次本设计里的操作。

## 3. 现状（代码事实，2026-12-08 main 54ab475）

协议与轮次

- `ResearchProtocol`（`archive/models.py:562-592`）有 question、hypothesis、crop、batch、treatments、control_treatment_id、allocations、stages、rounds、blocks、experimental_unit、variables、crop_taxon、cultivar；摘要是整份内容的 `content_digest`。
- `WorkflowService.save_protocol`（`workflow/service.py:184-206`）只接受 `DESIGNERS = ("operator", "workflow")`（:99）。版本只追加（`store.py:234-245`），同 id 同版本不同内容被拒（`protocol_version_exists`）。新版本跑 `check_protocol`：每个因子键必须是目录里的 `factor` 条目（`vocab/checks.py:53-60`）。
- `create_round` 把当时最新的版本钉进轮次（`store.py:226-232`，`service.py:208-225`），没有任何代码改轮次指向的版本；运行单必须写轮次自己的（项目、协议、版本）（`service.py:237-241`）。
- 协议本身不带来源；只有引导会话的 `guide_events` 记录哪个值是 AI 推荐的。

目录

- 条目字段见 `vocab/catalog.py:45-58`；`DEFINING_FIELDS = id, kind, quantity, unit, method, min, max`（:37）；`QUANTITIES`（:22-36）里没有时长。
- 随包目录唯一的处理因子是 `light`：quantity `level`，单位 `%`，0–100（`catalog.toml:88-97`）。
- 本地条目：`catalog_proposals`、`catalog_proposal_reviews`（先到先得）、`catalog_proposal_withdrawals`（`vocab/proposals.py:26-35`）；`ProposalOrigin.drafted_by` 只能是 `"model:guide"`。提议走普通 operator 依赖；确认要 `fresh`（300 秒内重新验证）加管理员；`desk.confirm` 重新合并并替换 `workflow.catalog`（`desk.py:60-89`）。
- `PROPOSABLE_KINDS = {"manual"}`；`factor` 被拒为 `factor_deferred`（`proposal_checks.py:18, 92-95`）。

处理核对

- `levels`（`planning/treatment.py:34-40`）只认键是通道名、值是数字的因子；其他因子（比如光周期）被静默忽略。`applies` 只看档位是否出现在定时动作里，不看时间。
- `TimedAction` 是通道、`at`（"HH:MM"，项目本地时间）、档位；`scheduled_level`（`models.py:216-226`）把定时动作当成每天重复的阶梯函数。今天没有函数算"每天亮几小时"。
- 运行后的设备记录核对（`treatment.py:182-219`）只看档位；报告路径把样本裁成只剩 `data`（`agents/handlers_report.py:255-257`），时间戳丢了，算不了时长。

Agent、批准、启动

- 协调 agent 的 `delegate_task` 只能派给 planner 或 researcher；子任务结束后 `Dispatcher._end` 生成协调的后续任务，提示里说运行单"等研究者在工作台审核批准"（`agents/dispatch.py:154-173, 443-468`）。
- planner 的 `save_plan_draft` 以 `Actor(kind="model", id="planner")` 调 `submit_run_sheet`（`agents/handlers_common.py:121-134`）。planner 没有保存协议的工具。
- `approve`（`service.py:339-361`）要 `require_operator(recent=True)`、`guard_stage`、阶段在 `pending_review`、可选摘要一致、没有阻断性发现。`Approval`（`models.py:750-763`）的批准人是 `operator: str`。
- `start_stage`（`service.py:470-496`）对 `workflow` 以外的执行者要求 operator；`_check_startable`（:504-519）查设备控制开着、没有设备测试、手动控制空闲、安全规则冲突、水泵联锁、没有别的运行中阶段。
- 存运行单时 `require_sheet_device` 要求**项目负责人**占用设备所在温室（`access.py:68-77`）；操作阶段时 `require_stage` 要求**操作的人**占用（:60-66）。
- `needs_attention` 只能去 `in_progress` 或 `ended`（`workflow/tasks.py:31-43`），但今天没有任何代码把任务移出 `needs_attention`；同一个触发只运行一次（`dispatch.py:339-347`）。
- 项目只有 id、名称、创建时间、负责人（`store.py:41, 72`），没有设置记录；预算 `call_budget` 单独存。
- 工作台收件箱（`workbench/reads.py:358-382`）列待审阶段、告警、目录提议、`needs_attention` 任务等。服务器上通知渠道没配（`notify_unconfigured`），所以今天"事后审核"只能靠打开工作台。

训练导出

- `treatments.csv` 原样写因子键和值；`variables.csv` 的 `local` 列按**当前**本地条目判断（`dataset/rows_design.py:26-63`）；Croissant 元数据带 `local_variable_ids` 和目录摘要（`croissant.py:150-168`）。

## 4. 方案

| 方案 | 做法 | 取舍 |
| --- | --- | --- |
| **A（选定）** 扩展核心 | 每个项目一个自主开关；模型的新工具走和人一样的服务，加一条"模型"路径；设备能施加的因子写成数据，由一个通用核对检查；审核列表从操作记录里来 | 所有现有检查照常生效；每一步都记成模型做的，审核和回滚有东西可挂。改动面最大 |
| B 机器人账号 | 给 agent 一个 operator 账号，像人一样调工作台接口 | 核心改得少，但记录里显示是人批准的；"模型不能改研究问题、不能占温室"这类只针对模型的限制没法执行；审核列表无处可挂。否决 |
| C 模型写代码 | 缺能力时模型写代码开 PR，人合并部署 | 最通用，但每个缺口都要等合并和部署，违背"自己解决"；生产代码事后才审风险更大。留给真正需要新设备能力的情况，不在本设计里 |

研究者把"怎么做"交给了实现方，A 是我的选择（2026-12-08 已告知研究者）。

## 5. 设计

### 5.1 自主开关

- 部署级总开关：配置 `autonomy_enabled`（布尔，默认 `false`），写进配置参考文档。关着时整个部署没有任何模型自主操作，工作台也不显示项目开关。
- 项目级开关：只追加的表 `wf_project_autonomy_events(project_id, enabled, actor, at, note)`，当前状态是最后一条。路由 `POST /projects/{id}/autonomy`，`fresh` 依赖，只有项目负责人（和 `workflow/access.py` 今天的规则一样，管理员不操作别人的项目）。
- `autonomy_enabled` 需要 `multi_user = true`：没开多用户时没有温室占用，§5.7 的同意信号不存在，所以配置加载时报错。（我的决定；生产服务器 2026-12-08 是 `multi_user = true`。）
- 两个开关都开，模型才能做 §5.4–§5.7 的操作；否则拒绝码 `autonomy_off`。
- 关掉项目开关时：之后的模型操作一律拒绝；模型给出的、阶段还没启动的批准作废（`void_approvals`：阶段留在 `pending_review`，人之后可以重新批准；不用 `revoke_approval`，它会停掉阶段、让轮次等人选择）；已经在运行的阶段继续按原批准运行，人可以随时停。
- 打开开关的页面上，如果部署没配通知渠道，显示一句提醒："模型的操作只会出现在工作台的审核列表里，不会推送给你。"

### 5.2 模型操作记录

- 只追加的表 `wf_model_actions(id, project_id, kind, subject, depends_on, task_id, role, reason, at)`：
  - `kind` ∈ `protocol_revision`、`round_repin`、`catalog_entry`、`approval`、`stage_start`、`task_retry`；
  - `subject` 是 JSON，放被改对象的 id（协议 id 和新旧版本、轮次 id、条目 id、阶段 id 和运行单摘要、新旧任务 id）；
  - `reason` 是模型给的理由，必填，最长 2000 字符；
  - `depends_on` 是这条操作依赖的、还没审核的模型操作 id 列表，写入时算出：协议修改依赖它新用到的模型条目；改指向依赖它指向的协议修改；批准依赖运行单所写版本的协议修改和改指向；启动依赖批准。§5.8 的拒绝沿它往下传。
- 记录和它记录的改动在同一个数据库事务里写入；写不进记录，改动也不发生。
- 只追加的表 `wf_model_action_reviews(action_id, verdict, reviewer, note, at)`，`verdict` ∈ `accepted`、`rejected`；同一操作只认第一条审核（和目录审核一样先到先得）。
- 告警：每个项目一条 `model_actions_unreviewed`（info，键为项目 id，项目范围），每次新操作计数加一，所有操作都审核过时关闭。新告警码按惯例登记中英文说明。
- `Approval` 加两个字段：`actor_kind`（`operator` 或 `model`，默认 `operator`）和 `model_task_id`（可空）；模型批准时 `operator` 字段写 `model:<role>`。表结构变更用只追加的迁移步骤。

### 5.3 设备能施加的因子变成数据

这一节对所有项目生效，不依赖自主开关。

- `QUANTITIES` 加 `duration`。
- 目录 `factor` 条目加可选字段 `applies = {channel, measure}`：
  - `channel` 是设备通道（light、exhaust、fan、pump）；
  - `measure` 先支持两种：`level`（今天的规则：档位）和 `daily_hours`（这个通道每天档位大于 0 的时长）。
  - `daily_hours` 的条目必须是 quantity `duration`、单位 `h/d`、范围在 0–24 之内；`level` 的条目必须是 quantity `level`、单位 `%`。
  - `applies` 属于定义字段：确认后不能改。随包的 `light` 条目没有这个字段，继续按"键是通道名 → 档位"处理，`catalog.lock.json` 里已有条目的锁定值不变。
- 运行单核对（`check_treatment`）推广：先从处理的因子和目录条目算出"要求"列表（通道、方式、值），再逐条核对。
  - `level`：今天的核对，不变。
  - `daily_hours`：用这个通道的定时动作（`scheduled_level` 的每日阶梯函数）算一天里档位大于 0 的分钟数；灯还要满足灯的插座有电（沿用 `light_powered` 的规则）。和因子值×60 相差超过 `TOLERANCE_MINUTES = 5` 就是阻断性发现 `treatment_not_applied`，问题里写"每天 X 小时，要求 Y 小时"。
  - 一个处理同时有 `light: 80` 和光周期 `9`：两条都核对，即"开灯时是 80%，每天亮 9 小时"。
- 运行后的设备记录核对：报告路径保留样本时间戳。`daily_hours` 按项目本地日期，对每个完整的日子算通道档位大于 0 的时长（灯同样看插座有电）；和因子值相差超过 `DELIVERED_TOLERANCE_MINUTES = 15` 的日子列为问题，和今天的 `never_at`、`other_share` 一起报告。
- 提议：`PROPOSABLE_KINDS` 加 `factor`，但条目必须带 `applies`，而且方式、物理量、单位彼此一致；不带 `applies` 的因子仍被拒为 `factor_deferred`（系统没法核对它施加了没有）。
- 引导：一页草稿的处理块是缺口时，AI 像测量块一样起草缺的因子条目（`MAX_DRAFTED_ENTRIES` 同样适用）；页面上"自己填 / 目录里没有……"那段换成起草好的条目和"提议"按钮。人提议的因子仍由管理员确认（和 4a 一样）。

这样光周期就是一条数据：`id = "photoperiod"`、`kind = "factor"`、`quantity = "duration"`、`unit = "h/d"`、`min = 0`、`max = 24`、`applies = {channel = "light", measure = "daily_hours"}`。本设计**不**把它加进随包目录：它应该由引导或模型按本设计的路径加出来，这正是验收场景（§7）。

### 5.4 模型改协议

- planner 新工具 `revise_protocol`，只在自主项目里出现在它的工具列表中。输入：完整的新协议内容（不含 id、版本、项目）和理由。
- 服务 `save_protocol_by_model`：
  - 版本号 = 最新版本 + 1；
  - 锁定字段必须和最新版本相同：question、hypothesis、crop、batch、crop_taxon、cultivar；不同就拒绝，拒绝码 `model_locked_field`，写明哪个字段；
  - 已经有阶段启动过的轮次，它们的分配（allocations）不能变；
  - 照常跑 `check_protocol` 和协议的其他检查，问题像 `validate_run_sheet` 一样返回给模型；
  - 协议和 `protocol_revision` 记录同一事务写入。
- 模型能改的是"怎么检验"：锁定字段以外都能改，包括处理和因子、对照、测量变量、阶段、轮次和区组、未启动轮次的分配、随机种子，以及分析计划（主要终点、目标效应、方法、排除规则、分析脚本）。（研究者定。）
- 分析计划：
  - 新版本的分析计划和上一版本相同时，上一版本的冻结脚本带到新版本（同一个脚本摘要，冻结人仍是原来的人，注明"从 v<n> 带来"），结果照旧算验证性；
  - 模型改了分析计划时，新脚本在保存协议的同一事务里以 `model:planner` 冻结（这时新版本还没有数据，满足 `require_no_data_yet`）；在这个计划下得到的结果标为探索性，直到研究者认可这条 `protocol_revision`；认可后算验证性（脚本仍是在数据之前冻结的）。
- 已经有阶段启动过的轮次留在原版本（§5.5），新版本只管之后的轮次；验证性分析照旧按版本分开，不把两个版本的数据合在一起。（我的决定。）

### 5.5 轮次改指向

- 服务 `repin_round(round_id, version, actor)`：只有这个轮次没有任何阶段离开过 `pending_review` 时才允许；否则拒绝码 `round_already_ran`。
- 改指向后，这个轮次里待审阶段已有的批准作废（`void_approvals`；被作废批准的阶段仍在 `pending_review`，不算离开过）；旧运行单写的是旧版本，planner 要按新版本存新草稿（`submit_run_sheet` 已经要求运行单写轮次自己的版本）。
- 模型调用时记 `round_repin`；本设计只给模型这条路径（planner 的工具 `repin_round`，自主项目才有）。
- 已经跑过阶段的轮次不改指向；新版本只对之后新建的轮次生效（`create_round` 钉最新版本，见 §5.8 对被拒版本的处理）。

### 5.6 模型补目录条目

- planner 新工具 `add_catalog_entry`（自主项目才有）：条目过和人提议一样的检查（`proposal_problems`，包括 §5.3 的因子规则），然后当场确认：
  - 提议人 `model:planner`，`ProposalOrigin.drafted_by` 放开为 `model:planner`，带项目 id 和任务 id；
  - 确认人 `model:planner`；`desk.confirm` 照常重新合并并替换 `workflow.catalog`；
  - 记 `catalog_entry`。
- 研究者事后拒绝时：条目被标为"已拒绝"（新的只追加表，例如 `catalog_entry_rejections(entry_id, reviewer, at, note)`）。已经用了它的数据和协议版本照样能解析；之后的新协议版本不能再用它（和"已弃用"同样的处理）；定义字段不变。
- 未审核的模型条目只在加它的项目里能用：别的项目的协议用它时，`check_protocol` 报 `model_entry_unreviewed`。认可后它对整个部署可用，所以认可或拒绝 `catalog_entry` 要管理员加 `fresh`，和今天确认目录条目一样。（我的决定：一个项目打开自主模式，不应该让未审核的条目进到别人的项目。）
- 把本地条目并进随包目录的命令，拒绝并入未审核或已拒绝的模型条目。

### 5.7 模型批准、启动、重试

批准与启动

- 协调 agent 新工具 `approve_stage` 和 `start_stage`（自主项目才有）。planner 存了草稿之后，协调的后续任务看发现和证据，决定批准并启动，必须给理由。
- `approve` 加模型路径：执行者是 `model`、角色 `orchestrator`、项目自主开着时，不要求 `require_operator(recent=True)`，其余检查全部照旧（`pending_review`、摘要一致、没有阻断性发现）。另外要求：
  - 项目负责人占用着阶段所在温室（和 `require_sheet_device` 同一条规则）；
  - 运行单是 planner 存的，批准的是协调角色，两个角色不同（起草和批准分开）。
- `start_stage` 加同样的模型路径；`_check_startable` 一项不少。
- 运行单所在轮次有多于一个分配时，模型不能批准，拒绝码 `model_ambiguous_allocation`：今天这种轮次里 `allocated()` 返回空，处理核对只要运行单施加了任一处理就放行，对模型来说等于没核对。人批准时保持今天的行为。（我的决定。）
- `Approval` 记 `actor_kind = "model"` 和任务 id；分别记 `approval` 和 `stage_start` 两条操作。
- 模型不能占用或释放温室（温室路由只认 `fresh` 的人）。温室有没有人占着，就是研究者"这个帐篷里有植物，可以开始"的信号。

接着跑本轮次（研究者定）

- 自主项目里，一个阶段**正常结束**时，生成一个协调后续任务（同一个阶段只生成一次，沿用 `_claim_trigger`）：让 planner 为本轮次的下一个阶段存草稿，再由协调 agent 批准并启动，规则和上面一样。
- 阶段被人停掉、被安全规则停掉、轮次被中止，或本轮次已经没有下一个阶段时，不接着跑，等研究者。（我的决定。）
- 项目负责人这时已不再占用温室的话，批准照样被拒（同一条占用规则），任务停在 `needs_attention` 并写明原因。
- 新建轮次（新植物）仍只由研究者给目标；模型不建轮次。
- 挂在哪里留给实现者（今天生成任务的只有研究者目标、子任务结束后的后续任务和审计）。

重试

- 协调新工具 `retry_task(task_id, reason)`（自主项目才有）：任务必须是它自己派出的子任务、处于 `needs_attention`；把旧任务结束（`needs_attention → ended`，原因"重试为 <新任务>"），再派一个同问题的新子任务，附上一次的结果说明。
- 同一个原始任务最多重试 `MAX_RETRIES = 2` 次（新任务带 `retry_of` 指回原始任务）；超过时拒绝码 `model_retry_limit`。重试照样扣项目的模型调用预算。
- 旧任务结束后，#53 的规则会关掉它的 `agent_task` 告警。#53 还没合并（2026-12-08），第 3 块等它合并后再合并。

### 5.8 事后审核与回滚

- 工作台：项目页加"模型操作"一节，收件箱加未审核的模型操作。每条显示做了什么、模型的理由、改动（协议两个版本的差异、条目字段、批准时的运行单摘要和发现）、"认可" / "拒绝"两个按钮（`fresh`，项目负责人；`catalog_entry` 由管理员，见 §5.6）。
- 认可只写审核记录。拒绝按类型回滚，回滚本身也写进审核记录，不删除任何数据：

| 操作 | 拒绝后 |
| --- | --- |
| `protocol_revision` | 指向它、还没有阶段启动过的轮次改回上一版本；指向它、已经有阶段启动过的轮次**不改回**（分析按轮次的版本归档数据，改回会把新版本下采的数据归到旧版本），而是停掉运行中的阶段、中止这个轮次（原因"协议修改被拒"），需要时研究者建补做轮次；`create_round` 以后跳过被拒的版本，钉最新的未被拒版本；已有数据留在新版本下并带"被拒"标记 |
| `round_repin` | 没有阶段启动过就改回原版本；否则只做标记 |
| `catalog_entry` | 标为已拒绝（§5.6） |
| `approval` | 阶段没启动就作废批准（`void_approvals`）；在运行就停掉阶段 |
| `stage_start` | 阶段在运行就停掉 |
| `task_retry` | 只做标记 |

- 拒绝沿 `depends_on` 往下传：拒绝一条操作时，依赖它的未审核操作一并拒绝（审核说明写"所依赖的操作 <id> 被拒"），各自按上表回滚。依赖项已被拒的操作不能再认可。认可不往下传。（我的决定：只拒绝 `photoperiod` 条目却留着用它的运行中阶段，就违背了拒绝的意思。）

### 5.9 导出标记

- `variables.csv` 加 `review_state`：`packaged`、`confirmed_by_person`、`confirmed_by_model_unreviewed`、`confirmed_by_model_accepted`、`rejected`。
- 数据集的轮次和阶段元数据（Croissant）加：协议版本的审核状态（`person`、`model_unreviewed`、`model_accepted`、`model_rejected`）、批准人类型（`operator` / `model`）和批准的审核状态。
- 分析结果（工作台分析页、报告）和导出标出分析计划的来源：`person`（人冻结）、`model_unreviewed`（模型改、未认可，结果算探索性）、`model_accepted`、`model_rejected`。
- 状态按导出那一刻的审核表计算；导出说明里写明"未审核"和"探索性"的含义。

### 5.10 页面和拒绝码

- 项目页：自主开关（带 §5.1 的提醒）、模型操作列表。
- 引导：处理块缺口的起草条目和提议按钮（§5.3）。
- 新拒绝码在 `denial_codes.py` 登记中英文说明，并写进 `Denial-Codes-and-Events` 和 `Troubleshooting-Runbook` 两份 wiki（中英文）：`autonomy_off`、`model_locked_field`、`round_already_ran`、`model_retry_limit`、`model_entry_unreviewed`、`model_ambiguous_allocation`，以及新告警 `model_actions_unreviewed`。

## 6. 约束

- Python 3.11 起；数据库迁移只追加步骤（旧代码忽略更高的步骤，回滚代码仍安全）。
- 没打开自主模式的项目：协议摘要、目录摘要（没有新本地条目时）、运行单检查结果和今天逐字节相同。
- 目录条目定义字段永不改变；`catalog.lock.json` 里已有条目的值不变。
- 模型调用走现有的角色配置（目前 Anthropic API `claude-opus-5-5`）和项目预算。
- 设备安全规则、水泵上限、联锁、排风下限、本地配置开关都不进模型的工具。

## 7. 分块、顺序与验收

三块，各自一个 PR，按顺序合并：

1. **设备能施加的因子**（§5.3）：`duration`、`applies`、`daily_hours` 的运行单核对和运行后核对、人提议因子、引导起草因子条目。不依赖自主模式，单独就解决"为什么还要自己填"。
2. **自主开关和模型改协议**（§5.1、§5.2、§5.4、§5.5、§5.6，以及这些操作的审核和回滚）。
3. **模型批准、启动、接着跑本轮次、重试和导出标记**（§5.7、§5.9，以及批准和启动的回滚）。

验收（第 3 块合并后，在模拟器上端到端）：银桦场景。

验收用模拟器的单个帐篷，每个轮次一个分配（模拟器就是这样；多分配轮次见 §5.7）。

1. 自主项目，协议 v1 把光照处理写成档位；项目负责人占用温室，轮次 1 指向 v1。
2. 一次规划运行里：planner 加 `photoperiod` 因子 → 存协议 v2（两个处理都是 `light: 80`，光周期 9 和 18；两个阶段；轮次按顺序各分配一个处理）→ 轮次 1（分到 9 小时）改指向 v2 → 为阶段 1 存运行单草稿（每天 06:00–15:00 开灯）。
3. 协调 agent 批准并启动阶段 1；设备按运行单开灯。阶段 1 正常结束后，协调 agent 让 planner 为阶段 2 存草稿，再批准并启动。
4. 审核列表里有这几步操作，每条带理由和依赖；告警 `model_actions_unreviewed` 计数一致。
5. 拒绝协议修改：阶段被停、轮次 1 被中止（不改回 v1），v2 下的数据保留并带"被拒"标记，导出里看得到；之后新建的轮次钉 v1。
6. 重来一遍，这次只拒绝 `photoperiod` 条目：协议修改、改指向、批准、启动一并被拒并回滚。
7. 再来一遍，这次模型连分析计划一起改：新脚本以 `model:planner` 冻结；分析页和导出把结果标为探索性；认可这条协议修改后变成验证性。
8. 同一套步骤在没打开自主模式的项目里：每个模型工具都被拒（`autonomy_off`），协议摘要和今天一样。

## 8. 留给实现者

- 工具的输入结构和提示词措辞（协调后续任务的提示要改成"自主项目里可以批准并启动"）。
- 表名、列名、协议差异怎么展示。
- 照护规则（care rules）能不能把 `daily_hours` 打破：沿用今天档位核对对照护规则的处理方式（它不看照护规则），在 PR 里写明。
- 两个容差常数可以调，改了要写理由。

## 9. 我替研究者做的决定（请核对）

- 部署级总开关 `autonomy_enabled` 默认关，加项目级开关，两个都开才生效。
- 关掉项目开关时，模型给的、还没启动的批准作废；在运行的阶段继续。
- 模型能改的协议范围：锁定研究问题、假设、作物、批次、物种、品种，以及已跑过阶段的轮次的分配；其他都能改。
- 轮次只有在没有阶段启动过时才能改指向。
- 起草和批准由不同角色做：planner 起草，协调 agent 批准和启动。
- 温室占用仍然只能由人做，作为"有植物、可以开始"的信号。
- 重试最多 2 次。
- 容差：运行单 5 分钟，运行后 15 分钟。
- 光周期不加进随包目录，由验收场景里的模型路径加出来。
- 分三块按顺序做，第 1 块不依赖自主模式；第 3 块等 #53 合并后再合并。
- 自主模式要求 `multi_user = true`（生产服务器已是）。
- "作废批准"一律用 `void_approvals`（阶段留在待审，可以重新批准），不用 `revoke_approval`。
- 已经有阶段启动过的轮次永不改指向；拒绝它所用的协议修改时中止这个轮次，数据留在新版本下带标记。
- 只有项目负责人能开关自主模式、审核模型操作；模型补的目录条目在审核前只在本项目可用，认可或拒绝它要管理员。
- 拒绝沿依赖往下传，认可不传。
- 轮次有多于一个分配时，模型不批准。
- 验收在单个模拟帐篷里做，轮次按顺序。
- 分析计划没变时，上一版本的冻结脚本带到新版本；模型改了计划时，新脚本在保存协议时以模型身份冻结。
- 已经跑过的轮次留在原版本，验证性分析按版本分开。
- 只有正常结束的阶段才让模型接着跑；被人或安全规则停掉的阶段、被中止的轮次等研究者。
