# 多帐篷并行时的样本量（设计）

**日期：** 2026-12-24 · **状态：** 团队设计（T-0053） · **分支：** `feat/side-by-side-sizing`（从 `origin/main` 5b71d0fb 开）

**后续：** 数量的算法已由[数量接近下限时，按精确检验算区组数和轮数](2026-12-24-exact-round-count-design.md)更新：两种布局用同一个函数，`estimate_rounds` 已删除，算例以新文为准。

## 为什么

引导里 AI 只给标准差，代码用 `estimate_sample_size` 数出区组数或轮数。多帐篷并行（`tents`）时有三处不对：

- 提示词要的是“整轮之间的差异”。并行时处理在同一轮里比较，整轮的高低会抵消，真正起作用的是同一轮里帐篷之间的差异。
- `two_group` 算出的数当轮数用，可能小到分析永远得不出结论。
- 没有说明每个处理有多顶帐篷时怎么算。

## 统计结论

记 N 顶帐篷、T 个处理，每轮每个处理 k = N/T 顶。

**实验单位和重复。** 实验单位是“一轮里的一顶帐篷”，两种布局都一样。但并行时，同一轮同一处理的 k 顶帐篷共用这一轮的批次、季节和操作，不是 k 个独立重复。报告也是这样算的：`unit_table` 先把它们平均成一个值，`paired_block_estimate` 再对每轮的差值做符号翻转检验。**所以证据的份数是轮数，与 k 无关。**

**能不能除以 k。** 设一顶对一顶的轮内差值方差是 `sd² = 2σ_rt² + 2σ_e²`。σ_rt 是处理效应在各轮之间的变化，σ_e 是帐篷之间的随机差异。k 顶平均后，方差是 `2σ_rt² + 2σ_e²/k`。

- 只有 σ_rt = 0（处理效应每轮完全相同）时，轮数除以 k 才对。没有数据能事先保证这一点。
- 否则除以 k 会夸大证据。不除则总是安全：k 顶平均的方差不会大于 `sd²`。

模拟（配对，效应 0.8，sd 1，目标效能 0.8；不除是 15 轮。“误报”指把每顶帐篷当独立重复时的假阳性率，应为 0.05）：

| k | σ_rt 占 sd² 的份额 | 不除：15 轮的效能 | 除以 k 后的轮数和效能 | 误报 |
| --- | --- | --- | --- | --- |
| 2 | 0 | 0.99 | 8 轮，0.78 | 0.05 |
| 2 | 0.5 | 0.92 | 8 轮，0.59 | 0.11 |
| 4 | 0.5 | 0.96 | 6 轮，0.37 | 0.23 |
| 4 | 0.9 | 0.85 | 6 轮，0.26 | 0.34 |

**采用的规则：标准差按“每个处理一顶帐篷”定义，算出的数直接就是轮数，不除以 k。** 多出的帐篷只提高效能，不减少轮数。代价是 σ_rt 很小时会多做几轮。

**各方法数的是什么：**

| 布局 | 方法 | `sd` 是什么的标准差 | 结果 |
| --- | --- | --- | --- |
| 连续 | `paired_block` | 区组内两个处理的差值 | 区组数（不变） |
| 连续 | `two_group` | 同一处理下，各轮的值 | 每组单位数 = 区组数（不变） |
| 并行 | `paired_block` | 同一轮里，两个处理各一顶帐篷的差值，在各轮之间 | 轮数 = `estimate_sample_size(effect, sd)` |
| 并行 | `two_group` | 同一处理的一顶帐篷，在各轮之间的值 | 轮数 = `estimate_sample_size(effect, √2·sd)`，按配对算 |

并行加 `two_group` 要换算，因为报告实际按轮配对检验。两个独立值之差的标准差是 √2·sd；同一轮的值正相关时只会更小，所以这是保守的上限。现在的算法在效应 2、sd 1 时给 4 轮，而 4 轮的最小 p 值是 0.125，永远不可能得出结论；换算后是 6 轮。

**多于两个处理：** 每个处理各自和对照比较，轮数与 T 无关。不做多重比较校正，和现在的报告一致，wiki 写明。

## 用户看到的变化

- 并行布局的草稿按上表算轮数。配对方法的公式不变，变的是向 AI 要的标准差；两组比较的轮数会略多。
- 规模块“按 AI 估计的标准差……算出”后面，并行布局多一句说明（见“文字”）。
- 编辑器的估算按钮在并行布局用同一规则，并说明该填哪种标准差。超限提示用该布局的真实上限：区组 100、轮 200。现在并行布局也按 100 拦。
- 设备行为不变。模型仍然只给 `sd` 和依据，不数轮数，也不保存协议。

## 做法

1. **`planning/design.py`** 新增纯函数 `estimate_rounds(effect, sd, alpha=0.05, power=0.8, design="paired_block") -> int`，按上表的并行两行计算；文档字符串写明 `sd` 的定义和不除以 k 的理由。`estimate_sample_size` 不改。
2. **`guide/draft_tool.py`** 的 `_sizing`：`tents` 用 `estimate_rounds`，`series` 照旧。`ScaleSizing.sd` 仍记 AI 给的原值，不记乘过 √2 的值。**不加新字段：** `Model` 禁止多余字段，加了以后退回旧版本就读不了新草稿；页面需要的布局在 `answer.layout` 里。
3. **提示词（`guide/draft_prompt.py`）和工具的 `sd` 说明** 按上表分布局写定义，并写明三点：
   - 总是按每个处理一顶帐篷估计，`unit_count` 更大也不要缩小；
   - 并行时，只知道整轮之间的差异、不知道同轮帐篷之间的差异，配对方法就给 null；
   - 只知道株间差异时给 null（保留）。
4. **`GET /wb/guide/sample-size`** 加可选参数 `layout`（`series` 或 `tents`，默认 `series`）。`tents` 用 `estimate_rounds`。回答加 `limit`（100 或 200），`over_limit` 按它判断。不带 `layout` 的旧调用，`n` 和 `over_limit` 不变。
5. **`guide-steps.js`** 的估算带上当前布局。请求发出时记下布局，回答回来时布局已经换了就丢弃，不填进另一个输入框。切换布局时更新标准差提示和按钮文字，并清掉上一次的估算说明。
6. **`guide-sheet.js`** 的 `sizingLine`：`answer.layout === "tents"` 且不是先导时，在标准差那句之后、依据之前加说明。

### 边界情况

- **`unit_count` 为 null：** 仍按一顶帐篷。处理数已知时（至少 2 个），照旧丢弃这一块并建议连续轮次；代码不替用户假设有几顶帐篷。处理数未知时照旧不检查；轮数与 k 无关，所以不会因此算错。
- **帐篷数不是处理数的倍数：** 照旧丢弃，原因不变。
- **上限：** 轮数超过 200、区组超过 100 时照旧丢弃，不截断。帐篷数乘轮数超过 2000 条分配时，仍由组成协议那一步拦下。
- **先导：** 仍是 2 轮，不随 k 变，也不加并行说明，因为它没有用标准差计算。

### 其他用到的地方

- `compose` 和 `randomize_tents` 只使用轮数，每轮一个区组，不改。报告分析已经按轮平均和配对，不改。
- 完整协议表单没有估算，不改。
- 计划 Agent 的 `estimate_sample_size` 工具不知道布局，这次不改；wiki 写明它对 `two_group` 给的是每组单位数，不是并行的轮数。
- **已经保存的协议和草稿不重算。** 旧草稿的 `sizing` 和轮数原样显示。新说明对旧草稿也成立，因为旧算法同样没有除以 k。只有重新起草或再按一次估算才用新规则。

## 文字

都在 `i18n/guide.zh.js` 和 `i18n/guide.en.js`；不动 `codes`、`messages`、`denials`。

| 键 | 中文 | 英文 |
| --- | --- | --- |
| `guide.sheet.sizedTents`（新） | 每一轮只算一次重复：同一轮里同一处理有几顶帐篷，也不会减少轮数。 | Each round counts as one replicate: having several tents per treatment in a round does not reduce the number of rounds. |
| `guide.scale.sdHintTentsPaired`（新） | 同一轮里，两个处理各取一顶帐篷，主要终点之差在各轮之间的标准差。每个处理有多顶帐篷时也填一顶的。 | Of the difference in the main outcome between one tent of each of two treatments in the same round, from round to round. Use the value for one tent even with several per treatment. |
| `guide.scale.sdHintTentsGroups`（新） | 同一处理的一顶帐篷，主要终点在各轮之间的标准差。每个处理有多顶帐篷时也填一顶的。 | Of the main outcome of one tent under the same treatment, from round to round. Use the value for one tent even with several per treatment. |
| `guide.scale.estimateRounds`（新） | 估算轮数 | Estimate the number of rounds |
| `guide.scale.overLimit`（改） | 估算的数量超过引导的上限（{limit}），请检查效应和标准差是否用同一单位。 | The estimate is above the guide's limit ({limit}); check that the effect and the SD use the same unit. |

## 要改的文件（开发者认领）

- `src/growbridge/planning/design.py`
- `src/growbridge/guide/draft_tool.py`、`src/growbridge/guide/draft_prompt.py`
- `src/growbridge/workbench/guide.py`
- `src/growbridge/web/workbench/pages/guide-steps.js`、`guide-sheet.js`
- `src/growbridge/web/workbench/i18n/guide.zh.js`、`guide.en.js`
- `tests/planning/test_planning_design.py`、`tests/guide/test_guide_draft_tool.py`、`tests/guide/test_guide_draft_prompt.py`、`tests/workbench/test_workbench_guide.py`、`tests/web/guide-page.test.mjs`、`tests/web/guide-sheet.test.mjs`
- `docs/wiki/en/` 和 `docs/wiki/zh-CN/` 的 `Research-Methodology.md`（样本量一节）、`Guided-Setup.md`（规模的说明和上限）、`API-Reference.md`（`sample-size` 一行）
- `docs/superpowers/specs/2026-11-30-guide-one-page-draft-design.md`（第 5 条加一句，指向本文）
- `changelog.d/feat-side-by-side-sizing.md`

## 测试

先写测试。都是纯计算、假模型或网页测试，不连设备，也不依赖 asyncio 时序。

**算例（`estimate_rounds`，alpha 0.05，效能 0.8）：**

| 方法 | 效应 | sd | 轮数 | 对照 |
| --- | --- | --- | --- | --- |
| 配对 | 0.5 | 1 | 34 | |
| 配对 | 0.8 | 1 | 15 | |
| 配对 | 0.15 | 0.05 | 6 | 下限 |
| 配对 | 1 | 4.9 | 191 | 并行可以，连续超限 |
| 配对 | 1 | 5.1 | 207 | 并行也超限 |
| 两组 | 0.5 | 1 | 65 | 旧算法 63 |
| 两组 | 1 | 1 | 18 | 旧算法 16 |
| 两组 | 2 | 1 | 6 | 旧算法 4 |

- **设计：** 上表。另加一个固定种子的模拟，直接用 `paired_block_estimate`：效应 1.2、sd 1、8 轮，k 取 1、2、4，σ_rt 份额取 0、0.5、1，每格 600 次，效能都不低于 0.75（试算最低 0.80，全部约 1 秒）。再验证 4 轮时 p 值不可能低于 0.125。
- **起草：** 2 个处理配 2 顶和 4 顶帐篷、3 个处理配 3 顶和 6 顶，效应 0.5、sd 1 时都是 34 轮；`two_group`、效应 1 时，并行 18 轮，连续仍是 16 个区组；`sizing.sd` 是 AI 的原值；191 轮保留，207 轮丢弃并写明上限 200；`unit_count` 为 null 和 3 顶配 2 个处理时丢弃；没有标准差时 4 顶帐篷也是 2 轮。
- **提示词和工具：** 含并行的两种定义、“一顶帐篷”和“不缩小”，株间差异仍给 null。
- **接口：** 不带 `layout` 时 `n` 不变；`tents` 等于 `estimate_rounds`；sd 4.9 时连续超限、并行不超限；`limit` 正确；`layout` 为其他值时 422。
- **网页：** 请求带布局；并行时填轮数；提示和按钮随布局、方法变化；超限文字显示 100 或 200；等待时换布局不会填错框；并行草稿有新说明，连续草稿和先导没有。

## 不做

- 不让 AI 分别估计 σ_rt 和 σ_e，也不给“帐篷相互独立”的选项。
- 不改连续布局的 `two_group`、报告的统计方法、重复数检查和标签规则。
- 不做多重比较校正，不改 `estimate_sample_size` 的近似公式。

## 决定

1. 并行布局的证据份数是轮数；同轮同处理的多顶帐篷取平均，不算额外重复。
2. 轮数不除以每个处理的帐篷数；标准差一律按每个处理一顶帐篷定义。
3. 并行加 `two_group` 按报告实际使用的轮配对检验算，标准差乘 √2，最少 6 轮。
4. `sizing` 不加字段，记 AI 的原值；已保存的内容不重算。
5. 估算接口加可选的 `layout` 和回答里的 `limit`，默认行为不变；并行的上限是 200 轮。
6. `unit_count` 为 null 时仍按一顶帐篷，不替用户假设帐篷数。
7. 每个处理各自和对照比较，轮数不随处理数变化。
