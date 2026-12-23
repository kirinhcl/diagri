# 每份运行单记下它代表协议的第几个阶段（设计）

**日期：** 2026-12-23 · **状态：** 团队设计（T-0261） · **分支：** `feat/stage-place`（从 `origin/main` f6df3170 开）

## 为什么

协议按顺序列出生长阶段，一轮为每个阶段交一份运行单。工作流只存完成了几个（`stages_done`），不存每份运行单代表哪一个。各处改用“第几份提交”去查阶段名，一旦有阶段停止后重做，后面的名字就全部错一位。PR #179 用时间和选择记录倒推，时钟回拨或一次选择对应两次停止时，仍会错或答不出。本设计在提交时存下阶段序号。

## 现在的样子

在模拟环境中运行，协议为 `vegetative`、`flowering`、`ripening`：

| 过程 | 轮次页面显示 | 给 planner 的新阶段名 |
| --- | --- | --- |
| 第一阶段停止，选重做 | 停止的：1 vegetative | flowering（应为 vegetative） |
| 重做的运行单已启动 | 重做的：2 flowering（应为 1 vegetative） | 不提供 |
| 接着做完 flowering，交 ripening | 2 flowering、3 ripening、4 无名（应为 1、2、3） | 不提供 |
| 前两份都已交，第一份停止后重做 | 重做的：3 ripening（应为 1 vegetative） | 无（应为 ripening） |
| 撤回第一份草稿后重做 | 重做的：2 flowering（应为 1 vegetative） | ripening（应为 flowering） |
| 单阶段协议重做 | 重做的：2 无名（应为 1 vegetative） | 不提供 |
| 第一阶段停止，选下一阶段 | 1 vegetative、2 flowering（正确） | ripening（正确） |
| 前两份都停止，选一次下一阶段 | 1 vegetative、2 flowering | ripening；其实还能再交两份 |

用到阶段名或序号的地方（页面、planner 和导出编号的重做情形已在模拟环境中运行，其余由读代码得出）：

| 地方 | 重做后 | 只跳过后 | 影响 |
| --- | --- | --- | --- |
| 轮次页、阶段页、待办、环境页（`naming.py`、`round_json`） | 错 | 对 | 标签；操作者批准时看到的阶段名是错的 |
| planner 的 `new_stage.stage_name` | 错 | 只停一个时对 | **实验内容**：模型可能按 flowering 起草本该重做 vegetative 的运行单，人批准后就会运行 |
| 结果导出的文件夹 `stage-<k>`、README 的“第 k 阶段”、未冻结提示 | 错 | 对 | **数据解读**：表格不含阶段名，读者会按 k 去对 `protocol.json`，把数据归到错误的生长阶段 |
| 同上，按实验编号回退归属的快照（`_add_own`） | 可能错：同一实验有几份运行单时取第一份 | 可能错 | 同上 |
| 轮次页的进度、`stages_done` 和名额检查 | 对 | 对 | 只计数 |
| 数据集导出（CSV、Croissant） | 对 | 对 | 只有 `stage_id`，没有阶段名或序号；数值和归属不变 |
| 研究报告、每日报告、轮次历史、事件段（episodes） | 对 | 对 | 按时间窗口、实验和 `stage_id`，不用阶段名 |
| 测量任务检查、处理检查 | 对 | 对 | 前者不分阶段，后者只看轮次编号 |
| 证据卡的 `growth_stage` | 无关 | 无关 | 是文献或操作者自己写的内容 |

已冻结的快照、数值和统计结果不受影响。错的是名字、planner 得到的指引，以及导出里数据与生长阶段的对应。

## 改成什么样

### 1. 存一个事实

`wf_stages` 加一列 `protocol_stage`（整数，从 1 起，可空），对应 `StageRow.protocol_stage`。

- **谁写、何时写：** 只由工作流的 `_add_stage` 写，和新阶段在同一个事务里，值从轮次自己的记录算出。运行单、接口和模型工具都没有这个字段，模型不能指定。
- **只写一次：** `update_stage` 不接受改这一列。
- **规则：** 取 1 到阶段总数中最小的空位。占位的是：未结束的阶段、正常结束的阶段、停止后选了 `next` 的阶段。其他停止的阶段让出位置。

纯函数 `next_place` 放在新模块 `workflow/stage_places.py`；提交、planner 的上下文和选择前的预告都用它，不各算一遍。

| 情形 | 序号 |
| --- | --- |
| 重做 | 停止的让出位置，新运行单得到同一个序号 |
| 跳过（`next`） | 被选择的那个阶段继续占位，新运行单取下一个空位 |
| 撤回批准或草稿 | 与停止相同，等操作者选择 |
| 提前交后面的阶段 | 依次得到 1、2、3；重做第一个时得到 1，后面的不动 |
| 运行单的新版本、换运行单、恢复后退回待审 | 不变，阶段行没有换 |
| 协议没有阶段 | 序号 1，阶段名为空（与名额检查一致，按一个算） |
| 阶段名重复 | 序号不同，名字相同；从不按名字查找 |

### 2. 和 `stages_done` 的关系

两者回答不同的问题：`stages_done` 是“完成了几个”的唯一依据，名额、批准和轮次推进照旧只看它；`protocol_stage` 是“是哪一个”的唯一依据。跳过了哪个不另存：它就是选择记录里 `next` 所指的那个阶段的序号。

两者只在 `next_place` 里相遇：占位的序号必须都已知、互不相同，且个数等于 `stages_done` 加未结束的阶段数。对不上时序号留空，记一条日志警告，**不拒绝提交**。所以记录不一致只会得到“未知”，不会得到错名，也不会挡住任何阶段。不由序号反算 `stages_done`：旧轮次没有完整序号，而且那会改变批准所依据的计数。

### 3. 停止多个阶段后选“下一阶段”

- **只跳过被问到的那一个**，也就是 `awaiting_choice` 指的阶段（最后停止的）。其他停止的阶段让出位置，等于重做。这与现在“每次选择 `stages_done` 加一”一致。
- 例：先停第一个，再撤回第二个，选 `next`：跳过第二个，下一份运行单是第一个阶段。若也想跳过第一个，交一份草稿、撤回，再选 `next`。
- **选择前说清楚后果。** 等待选择时，`GET /wb/rounds/{id}` 多一个 `after_choice`：`redo` 和 `next` 各给出下一份新运行单的 `stage_index` 和 `phase`；不能选、没有空位或未知时为 `null`。确认框据此加一句“下一份新运行单是：第 1 阶段 · vegetative”。
- **选择要说明是对哪个阶段的回答。** `POST /wb/rounds/{id}/choice` 增加可选的 `stage_id`，工作台总是发送。它与当前的 `awaiting_choice` 不同时，`redo`、`next`、`verify` 被拒绝：`state` / `round_choice_stage_changed`，参数 `round_id`、`stage_id`（现在等待的阶段）。例如页面打开后另一个阶段又因等待过期而停止：没有这项检查，旧页面上的“下一阶段”会跳过另一个生长阶段，而且本轮无法撤销。`abort` 从不因此被拒；不带 `stage_id` 的旧请求照旧。

### 4. 显示

- `stage_index` 改为协议阶段的序号，`phase` 是该序号的名字；未知时都为 `null`。另加 `sheet_number`（本轮第几份运行单，总有值）和 `attempt`（同一序号的第几份；序号未知，或之前有未知序号的运行单时为 `null`）。这两个只计算，不存。
- 名字：“第 1 阶段 · vegetative”；`attempt` 大于 1 时加“（第 2 份运行单）”；序号未知时为“本轮第 2 份运行单（阶段未记录）”。新文字放在 `forms.*.js`。
- planner 的上下文：`new_stage.stage_name` 用 `next_place`；`stages` 的每一项也给出 `stage_index` 和 `stage_name`，修改草稿时同样知道是哪个阶段。角色说明加一句：名字为空表示系统不知道，不要猜，要告诉操作者。
- 结果导出：序号已知时文件夹为 `stage-<序号>-<快照>`，README 写序号、阶段名和第几份运行单；未知时为 `run-sheet-<第几份>-<快照>`，并写明阶段未记录。`_add_own` 只在同一实验的运行单都是同一序号时给出序号，否则按未知处理。

### 5. 已有的轮次

迁移追加两步：加列；用一条 SQL 填入确定的序号。判断只用创建顺序和状态，**不用任何时间**：

1. 协议只有一个阶段或没有阶段：都填 1。
2. 其他：第 n 份运行单在 n 不超过阶段总数、且之前创建的运行单没有一份“可能让出过位置”时，填 n。
3. “可能让出过位置”指已停止的阶段，但不包括两种：因中止轮次而停止的（之后不能再交），和轮次此刻正在等待选择的那一个（它停止后还不能交）。
4. 其余留空，以后也不补。不提供手工填写。

旧轮次继续使用时，仍由 `next_place` 判断：占位的序号有一个未知，新运行单也留空。

原始记录、冻结的快照、摘要、运行单和审批都不改。同一快照导出的表格和 Croissant 内容不变。结果导出包里，从未重做的轮次文件夹名不变；重做过的旧轮次，文件夹名和 README 会改正或标为未记录，在更新日志里说明。

回退到旧程序是安全的：多出的列会被忽略；回退期间新建的阶段序号为空，重新升级后仍显示为未记录。

已用原型核对：在模拟环境中随机生成 1500 个轮次（提交、启动、结束、停止、撤回、选择、重启、中止、时钟前后跳），提交时按规则记下序号。只要名额检查放行就总有空位；迁移 SQL 填出的序号和据此算出的下一个序号从未与记下的不同，不确定的留空。

## 设备行为、审批和启动

不涉及。对照[控制与安全模型](../../wiki/zh-CN/Control-and-Safety-Model.md)：

- 执行器、控制服务、写入权、保护规则和恢复都不读这一列。
- 审批绑定的内容（运行单摘要、版本、能力版本、恢复编号）不变，已有审批不会失效；批准和启动的条件不变。
- 运行单的提交条件不变，序号未知不拒绝。唯一新增的拒绝是过期页面上的选择，它不移动轮次，也不影响停止、接管和中止。
- 序号由工作流计算，模型只能读到，不能设定，也没有得到新的工具。

## 与 PR #179 的关系

1. **先合并缩小后的 #179。** 保留 `_takes_new_stage`（只在能提交时才提供 `new_stage`）和它在 `test_new_stage_experiment.py` 的测试。删去 `_next_place`、`_unclear_places`、`_first_free` 和其中的 SQL。过渡期间，轮次里有停止的阶段时 `stage_name` 给空值，不给错名。更新日志只留第一条，再写明重做时暂不给名字。
2. **再合并本分支**（先并入 `main`），用存下的序号恢复名字。
3. `test_new_stage_offer.py` 从 #179 移到本分支作为验收测试。其中三处预期要改：两次停止后一次 `next`（先第一个，后第二个）得到 `vegetative` 而不是空；随后重做的那份保持自己的名字；缺少运行单提交时间不再影响名字。

原先要移进 store 的那段 SQL 随倒推一起消失，不需要再移。

## 要改的文件

代码：

- `src/growbridge/workflow/stage_places.py`（新：`next_place`、迁移 SQL）
- `src/growbridge/workflow/store.py`（两个迁移步骤、`update_stage` 不收这一列；现为 765 行，保持在 800 以内）
- `src/growbridge/workflow/store_rows.py`
- `src/growbridge/workflow/service_design.py`
- `src/growbridge/workflow/service_rounds.py`
- `src/growbridge/workflow/naming.py`
- `src/growbridge/workflow/denials.py`
- `src/growbridge/denial_codes.py`
- `src/growbridge/agents/context.py`
- `src/growbridge/agents/roles.py`
- `src/growbridge/workbench/rounds.py`
- `src/growbridge/export/readiness.py`
- `src/growbridge/export/bundle.py`
- `src/growbridge/export/readme.py`

`workbench/api.py`、`reads.py`、`environment.py` 通过 `STAGE_NAME_KEYS` 得到新字段，不用改。

页面和文字（`en.js`、`zh.js` 不改）：

- `src/growbridge/web/workbench/ui/names.js`
- `src/growbridge/web/workbench/pages/round.js`
- `src/growbridge/web/workbench/i18n/forms.en.js`、`forms.zh.js`
- `src/growbridge/web/workbench/i18n/denials.en.js`、`denials.zh.js`

测试：

- `tests/workflow/test_stage_places.py`（新）
- `tests/workflow/test_stage_places_migration.py`（新）
- `tests/workflow/test_workflow_round_choices.py`
- `tests/workflow/test_workflow_denial_reasons.py`
- `tests/agents/test_new_stage_offer.py`（从 #179 移来）
- `tests/agents/test_new_stage_experiment.py`
- `tests/workbench/test_workbench_names.py`
- `tests/workbench/test_workbench_rounds.py`
- `tests/export/test_export_bundle.py`、`test_export_readiness.py`、`test_export_texts.py`
- `tests/web/names.test.mjs`、`research-pages.test.mjs`、`leaks.test.mjs`
- `tests/web/fixtures/message-codes.json`、`round.json`、`round-pending.json`

文档：

- `docs/wiki/en/` 和 `docs/wiki/zh-CN/` 各四页：`API-Reference.md`、`Run-a-Research-Round.md`、`Workflow-and-State-Machines.md`、`Denial-Codes-and-Events.md`
- `changelog.d/feat-stage-place.md`

## 测试（先写）

工作流，用模拟控制服务：

1. 上面“序号”表的每一行：重做（连续多次）、跳过、撤回、提前提交后重做、新版本、恢复后退回待审、无阶段协议、重复的阶段名。
2. 停止和提交之间时钟回拨，序号仍正确。
3. 停止两个阶段，两种先后、`redo` 和 `next` 各一次：被跳过的是 `awaiting_choice` 那个，下一个序号正确，且与 `after_choice` 预告的一致。
4. 固定种子的随机操作序列：每一步后，占位序号互不相同，个数等于 `stages_done` 加未结束的阶段数；名额检查放行时总有空位。
5. 直接改库使计数对不上：提交成功，序号为空，有警告；批准和启动不受影响。
6. `update_stage` 拒绝改 `protocol_stage`。
7. `stage_id` 不符时 `redo`、`next`、`verify` 被拒，轮次和选择记录不变；`abort` 可用；不带 `stage_id` 照旧。

迁移，从本次之前的表结构建库再升级：

8. 没有停止过、停止后重做、正在等待选择、中止的轮次、单阶段协议、超过阶段总数、协议缺失：确定的填入，其余为空。
9. 随机序列：填入的序号从不与提交时记下的不同。再次打开数据库不重复执行；其他列、运行单和审批逐字不变。

显示和导出：

10. 停止并重做后，轮次页、阶段页、待办、环境页和 planner 的上下文都给出同一个阶段名；`attempt` 为 2。序号未知时不出现阶段名。
11. 模型令牌读阶段时仍没有这些名字字段。
12. 导出：重做的阶段文件夹和 README 为第 1 阶段；同一实验的两份运行单不混淆；未知的写明未记录；从未重做的轮次文件夹名不变，表格逐字节不变。
13. 页面：两种语言的名字、确认框里的预告（有和没有）、选择时发送 `stage_id`。

另外运行 `tests/docs/` 和拒绝原因的登记测试。本设计不增加 `await`，不依赖 asyncio 的时序或取消；选择的检查和写入之间没有等待，3.11 上由现有 CI 覆盖即可。

## 不包括

- 数据集导出不加阶段列：那会改变数据集的表结构，应另做一项。
- 不让操作者手工指定或补填序号，也不让运行单声明自己的阶段。
- planner 起草期间，操作者若停止并重做更早的阶段，草稿内容可能与存下的序号不符。运行单仍在待审，页面显示存下的阶段名，由操作者在批准前核对；自动核对应另做一项。
- 不改变能否先启动后面的阶段，也不修正旧轮次的 `stages_done`。

## 决定

1. 每个阶段行存一个从 1 起的协议阶段序号，由工作流在提交的事务里写一次，之后不改。
2. 新运行单取最小的空位；未结束、正常结束和被跳过的阶段占位，其他停止的让出。
3. `stages_done` 管数量，序号管是哪一个，互不推算；对不上时序号为空，不拒绝提交。
4. 一次 `next` 只跳过 `awaiting_choice` 指的阶段；其他停止的阶段等于重做。跳过不另存。
5. 等待选择时，轮次的回答给出每种选择之后的下一个阶段，确认框照此说明。
6. 选择可带 `stage_id`，工作台总是发送；不符时拒绝 `round_choice_stage_changed`，`abort` 除外。
7. 旧轮次只填能由创建顺序确定的序号，不用时间，其余永远为空。
8. `stage_index` 改为协议阶段的序号；另有只计算的 `sheet_number` 和 `attempt`。
9. 导出按序号命名文件夹并写明阶段名；未知时按第几份运行单命名。表格不变。
10. #179 缩小后先合并；倒推阶段名的部分由本设计取代。
11. 设备行为、审批和启动不变；模型只能读序号。
