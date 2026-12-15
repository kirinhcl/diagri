# 引导的一页草稿 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 用户写完研究问题后，服务器调用一次模型起草假设、作物、处理、测量、分析和规模，用户在一页上审阅、修改、保存；模型不可用时同一页照第 1 块的样子手填。

**Architecture:** `guide/` 加五个模块：`draft_tool.py`（`draft` 工具结构和每块的校验）、`draft_prompt.py`（系统提示词和用户消息）、`advisor.py`（一次同步调用：预算、超时、计费）、`sheet.py`（从事件推算每块显示的值、草稿是否过期）、`services.py`（`GuideServices`）。`workbench/guide_draft.py` 加 `draft`、`accept`、`lookup` 三条路由，由 `add_guide_routes` 挂载。草稿只写 `suggested` 事件；`chosen` 只由操作员的 `choose` 和 `accept` 写。页面换成一页：`pages/guide-sheet.js`。

**Tech Stack:** Python 3 / FastAPI / pydantic / `httpx` / SQLite；`ModelClient`（`agents/llm.py`）、`CallBudget`（`agents/budget.py`）；原生 JS 工作台；pytest；`node --test`。

**Spec:** [`docs/superpowers/specs/2026-11-30-guide-one-page-draft-design.md`](../specs/2026-11-30-guide-one-page-draft-design.md)，它修订 [`2026-11-27-ai-guided-setup-design.md`](../specs/2026-11-27-ai-guided-setup-design.md)。本计划替代 [`2026-11-29-guided-setup-model.md`](2026-11-29-guided-setup-model.md) 的任务 3–10；那份计划的任务 1–2 已经提交在本分支上（`0ce5594`、`baf6023`、`3ca734d`），这里直接使用。

## Global Constraints

**分支与提交**
- 在 `feat/guided-setup-model` 上继续，worktree 是 `.claude/worktrees/guided-setup-skeleton`。
- 第一个提交加入本计划和 2026-11-30 的设计，并在旧计划 `2026-11-29-guided-setup-model.md` 标题下加一行："任务 3–10 已由 `2026-11-30-guide-one-page-draft.md` 替代。"
- 提交信息用 `<type>: <description>`，结尾带 `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`。

**模型只出草稿**
- 模型永远不写 `chosen`。`chosen` 只由 `choose` 和 `accept` 两条路由写，两者都以操作员身份。
- 模型身份调用新路由一律被拒，原因 `model_no_controls`。现有的 `Operator` 依赖已经做到，要加测试锁定。

**物种编号**
- 编号只来自本部署作物表（`CROPS` 加 `guide_crops`）或 NCBI 的回答。模型给的任何字段都不会成为编号、种子或分配。
- 发给 NCBI 的只有学名。请求照 `guide/ncbi.py`：带 `tool=growbridge`，配了 `ncbi_email` 才带 email，两次请求间隔至少 0.34 秒。

**模型调用**
- `guide` 不进 `agents/roles.py` 的 `ROLES`，也不进调度器。
- 顺序照 `run_agent`：先 `budget.reserve(project_id, calls=1)`，再 `client.create(...)`，然后 `role_price(role).cost(...)`，最后 `budget.charge(...)`。
- 单次上限 90 秒；默认 `RoleModel(effort="low", max_tokens=8192)`；不自动重试。

**工具结构**
- 不带 `strict`（提交 42598a5：严格模式拒绝 DiAGRI 的结构）。
- 数值上下限可以写进结构给模型看；目录 ID 和作物名不进 `enum`，结构要每次逐字节相同。
- 服务器用 pydantic 校验每一块。解析模型原始输入的模型用 `ConfigDict(frozen=True, extra="ignore")`，所以模型多给的字段（如 `crop_taxon`、`randomization_seed`、`allocations`）直接被丢掉。

**上下文**
- 只给这些：研究问题、已填的假设、`lang`、目录里未弃用的因子和测量变量、作物表的标签和学名（不给编号）、两种方法、两种布局、默认阈值、上限、用户已定的块。
- 不给别的项目的任何东西。

**退化**
- 模型没开、预算不足、超时、输出不合格时，页面照常可用，各块按 `chosen` 显示或为空。
- 预算的三个原因复用现有拒绝码文案：`budget_not_set`、`budget_calls_exhausted`、`budget_cost_exhausted`。

**事件格式**（第 1 块的格式不变，只加字段）

`draft_id` 是 `"d-" + secrets.token_hex(6)`。下面三种都是 `suggested` 事件，前三个键相同：

```python
# 调用记录，step = "question"
{"draft": "d-0a1b2c3d4e5f", "based_on": 7, "question": "高光照下生菜冠层长得更快吗？",
 "call": {"ok": True, "reason": None, "model": "claude-opus-5-5", "stop_reason": "tool_use",
          "input_tokens": 1800, "output_tokens": 900, "cost": 0.04, "ms": 21000,
          "superseded": False, "raw": None, "error": None}}
# 一块，step = 那一步（question 块只带假设）
{"draft": "d-0a1b2c3d4e5f", "based_on": 7, "question": "高光照下生菜冠层长得更快吗？",
 "block": {"answer": {...} | None, "reason": "...", "gap": None, "dropped": None,
           "unverified": [], "kept": False, "option_ids": []}}
```

- `chosen` 多一个可选键 `"suggestion": {"draft": "d-…", "seq": 12, "fields": ["hypothesis"]}`。
- 作物查询照旧记成作物步的 `offered` 事件：`{"options": [...], "lookup": {"terms", "asked_at", "hits", "dropped"}}`；连不上时 `{"options": [], "lookup": {"terms", "asked_at", "error": "unavailable"}}`。`draft.lookup_hits` 读的就是它。

**登记与文档**
- 新的拒绝原因登记三处：`denial_codes.py`；`env PYTHONPATH=src python scripts/export_message_codes.py` 更新 `tests/web/fixtures/message-codes.json`；`i18n/denials.{en,zh}.js` 加文案。
- 新路由写进 `docs/wiki/{en,zh-CN}/API-Reference.md`：路由总数 74 → 77，"八条引导路由" → "十一条"。哪个任务加路由，哪个任务改数字。

**代码规模**
- 文件不超过 800 行。`workbench/api.py` 现在 785 行，这一块在里面净增 0 行。`runtime.py` 由 `tests/test_runtime_size.py` 限在 800 行内。
- 函数少于 50 行。数据用不可变的 `growbridge.archive.models.Model`。
- i18n 中英键一一对应（`tests/web/i18n.test.mjs`）。

**每个任务结束前跑**
- `env PYTHONPATH=src pytest -q`
- `ruff check src tests && ruff format --check src tests`
- `node --test tests/web/*.test.mjs`
- 改过的 JS 文件跑 `node --check`

## Review Focus

1. **模型超过 90 秒不回。** 期望：记一条失败的调用记录，页面说明"超时"并给"重新起草"，设备时钟不被卡住。测试：Task 3 `test_slow_model_times_out_without_blocking`。
2. **用户连点两次"起草"，两份起草同时在跑。** 期望：只看 `based_on` 最大的那份（相同时看 `seq` 大的），另一份整份不显示。测试：Task 4 `test_the_newest_of_two_overlapping_drafts_wins`。
3. **研究问题和目录无关（营养液、鲜重）。** 期望：处理块、测量块是缺口，不是拿 `light`、`canopy_area_growth` 凑。服务器能管的是：提示词明确要求缺口，缺口原样保留。测试：Task 1 `test_a_gap_stays_a_gap`、Task 2 `test_prompt_asks_for_a_gap_rather_than_a_wrong_entry`。
4. **NCBI 连不上。** 期望：起草照常完成，其余各块照填，作物块显示"没能核实物种：<学名>"。测试：Task 6 `test_unreachable_ncbi_leaves_the_crop_unverified`。
5. **新项目没设预算就点"起草"。** 期望：不调用模型，调用记录写 `budget_not_set`，页面用现有文案。测试：Task 3 `test_no_budget_means_no_call`、Task 6 `test_budget_not_set_is_recorded`。

---

## 文件结构

| 文件 | 职责 |
| --- | --- |
| `src/growbridge/guide/draft_tool.py` | `draft` 工具结构；把模型原始输入读成每块的 `DraftBlock` 和一个 `CropDraft` |
| `src/growbridge/guide/draft_prompt.py` | 系统提示词；组装用户消息 |
| `src/growbridge/guide/advisor.py` | `GuideAdvisor`：一次调用的预算、超时、计费，取出工具调用 |
| `src/growbridge/guide/sheet.py` | 草稿事件的写法；最新草稿、是否过期、每块显示的值、用户已定的块 |
| `src/growbridge/guide/services.py` | `GuideServices` 和由配置建它的 `guide_services` |
| `src/growbridge/workbench/guide_draft.py` | `draft`、`accept`、`lookup` 三条路由；作物的解析 |
| `src/growbridge/web/workbench/pages/guide-sheet.js` | 一页草稿：问题、起草状态、各块、原处编辑、检查、保存 |
| 修改：`workbench/guide.py`、`workbench/api.py`、`runtime.py`、`cli.py`、`config.py`、`denial_codes.py`、`web/workbench/pages/{guide,guide-steps,guide-review}.js`、`web/workbench/pages.css`、`i18n/guide.{en,zh}.js`、`i18n/denials.{en,zh}.js`、`tests/workbench/workbench_support.py`、`tests/web/fixtures/*`、wiki 四页 | 接线 |

---

### Task 1: `draft` 工具和每块的校验

**Files:**
- Create: `src/growbridge/guide/draft_tool.py`
- Test: `tests/guide/test_guide_draft_tool.py`

**Interfaces:**
- Consumes：`parse_answer`、`answer_problems`、`StepId`、`MAX_UNITS`（`guide/steps.py`）；`DEFAULT_ANALYSIS`、`DEFAULT_EXPERIMENTAL_UNIT`（`guide/options.py`）；`Catalog`
- Produces:
  - `TOOL_NAME = "draft"`；`DRAFT_TOOL: dict[str, Any]`（键 `name`、`description`、`input_schema`，没有 `strict`）
  - `GAP_CHARS = 200`、`REASON_CHARS = 500`、`DROPPED_CHARS = 500`
  - `class DraftBlock(Model)`：`answer: dict[str, Any] | None = None`、`reason: str = ""`、`gap: str | None = None`、`dropped: str | None = None`、`unverified: tuple[str, ...] = ()`、`kept: bool = False`、`option_ids: tuple[str, ...] = ()`
  - `class CropDraft(Model)`：`scientific_names: tuple[str, ...]`、`cultivar: str = ""`、`batch: str = ""`、`reason: str = ""`
  - `DRAFTED: tuple[StepId, ...] = ("question", "treatments", "measures", "analysis", "scale")`
  - `read_draft(raw: Mapping[str, Any], *, question: str, hypothesis: str, kept: frozenset[StepId], catalog: Catalog, declared_before: frozenset[str]) -> tuple[dict[StepId, DraftBlock], CropDraft | None]`：`raw` 不是对象时抛 `ValueError`；`DRAFTED` 的每一步都有一块

**工具输入的形状**（`input_schema` 照此写，各块都可为 `null`）：

```text
hypothesis: str
crop: {scientific_names: [str] (1–3), cultivar: str, batch: str, reason: str}
treatments: {treatments: [{id, name, description, factors: {<factor id>: number}}], control_treatment_id, reason}
            或 {gap: {wanted: str, reason: str}}
measures:   {variables: [str], primary_endpoint: str, reason} 或 {gap: {wanted, reason}}
analysis:   {method: "paired_block" | "two_group", target_effect: number, exclusion_rules: [str], reason}
scale:      {layout: "series" | "tents", blocks: int | null, rounds: int | null, unit_count: int | null, stages: [str], reason}
```

**每块怎么读：**
- `kept` 里的步骤：`DraftBlock(kept=True)`，不看模型给了什么。
- `question`：`hypothesis` 参数不为空时也是 `kept`；否则答案是 `{"question": question, "hypothesis": <模型的假设>}`。
- `scale`：单位由代码起名。`series` 是 `("tent-1",)`；`tents` 是 `tent-1` 到 `tent-<unit_count>`（`unit_count` 缺省为 1，大于 `MAX_UNITS` 就丢弃）。`experimental_unit` 用 `DEFAULT_EXPERIMENTAL_UNIT`。
- `analysis`：两个阈值用 `DEFAULT_ANALYSIS`。
- 有 `gap`：`DraftBlock(gap=wanted[:GAP_CHARS], reason=...)`，没有答案。
- 其余：组成答案后过 `parse_answer`，再过 `answer_problems(step, parsed, catalog, declared_before)`。抛 `ValueError` 或有问题：`DraftBlock(dropped=<原因>[:DROPPED_CHARS])`。
- 合格：`DraftBlock(answer=parsed.model_dump(mode="json"), reason=reason[:REASON_CHARS])`。
- `crop` 缺失或解析失败：返回 `None`（作物块由 Task 6 处理）。

- [ ] **Step 1: 写失败的测试**

```python
def test_a_full_draft_reads_into_five_blocks_and_a_crop(catalog):
    blocks, crop = read_draft(FULL, question="Q?", hypothesis="", kept=frozenset(),
                              catalog=catalog, declared_before=frozenset())
    assert set(blocks) == set(DRAFTED)
    assert blocks["question"].answer == {"question": "Q?", "hypothesis": "H."}
    assert blocks["treatments"].answer["control_treatment_id"] == "low"
    assert blocks["scale"].answer["units"] == ["tent-1"]
    assert blocks["analysis"].answer["max_missing_fraction"] == 0.2
    assert crop == CropDraft(scientific_names=("Lactuca sativa",), batch="B1", reason="r")
```

`FULL` 是一份 `light` 两档（`low` 对照 / `high`）、`canopy_area_growth` 为主要终点、`paired_block`、`series` 6 个区组的合格输入，放在测试文件顶部。还要写：
- `test_a_gap_stays_a_gap`：`treatments = {"gap": {"wanted": "营养液 EC", "reason": "r"}}` → `gap == "营养液 EC"`、`answer is None`
- `test_an_unknown_factor_is_dropped_not_a_gap`：因子 `"nutrient_ec"` → `dropped` 不为空、`gap is None`
- `test_one_bad_block_leaves_the_others`：`scale.blocks = 10_000` → 只有 `scale` 被丢弃，其余四块有答案
- `test_kept_steps_are_not_read`：`kept={"measures"}` → `blocks["measures"] == DraftBlock(kept=True)`
- `test_a_written_hypothesis_is_kept`：`hypothesis="mine"` → `blocks["question"].kept`
- `test_fields_the_model_must_not_give_are_ignored`：`scale` 里加 `randomization_seed`、`allocations`，`crop` 里加 `crop_taxon` → 结果与 `FULL` 相同
- `test_tents_get_numbered_units`：`layout="tents", rounds=3, unit_count=2` → `units == ["tent-1", "tent-2"]`
- `test_texts_are_cut_to_their_limits`：300 字的 `wanted` → 长度 200
- `test_a_draft_that_is_not_an_object_raises`：`read_draft([], ...)` → `ValueError`
- `test_the_tool_is_fixed_and_not_strict`：`json.dumps(DRAFT_TOOL, sort_keys=True)` 两次相同；`"strict" not in DRAFT_TOOL`；序列化后的文本不含任何目录 ID（`"light"`、`"canopy_area_growth"`）

- [ ] **Step 2: 跑测试，确认失败**

Run: `env PYTHONPATH=src pytest tests/guide/test_guide_draft_tool.py -v`
Expected: FAIL（`ModuleNotFoundError: growbridge.guide.draft_tool`）

- [ ] **Step 3: 在 `src/growbridge/guide/draft_tool.py` 实现 `DRAFT_TOOL`、`DraftBlock`、`CropDraft`、`read_draft`**

原始输入用 `extra="ignore"` 的 pydantic 模型读（见 Global Constraints），每块一个读函数，一块抛错只影响自己。

- [ ] **Step 4: 跑测试，确认通过**

Run: `env PYTHONPATH=src pytest tests/guide/test_guide_draft_tool.py -v`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add src/growbridge/guide/draft_tool.py tests/guide/test_guide_draft_tool.py
git commit -m "feat: guide reads a model draft block by block against the catalog"
```

---

### Task 2: 起草的提示词和用户消息

**Files:**
- Create: `src/growbridge/guide/draft_prompt.py`
- Test: `tests/guide/test_guide_draft_prompt.py`

**Interfaces:**
- Consumes：`TOOL_NAME`（Task 1）；`Catalog`、`Variable`（`label_en`、`label_zh`、`kind`、`quantity`、`unit`、`method`、`min`、`max`、`deprecated`）；`Crop`（`label_en`、`label_zh`、`scientific_name`）；`MAX_BLOCKS`、`MAX_ROUNDS`、`MAX_UNITS`、`MAX_TREATMENTS`、`MAX_STAGES`；`DEFAULT_ANALYSIS`
- Produces:
  - `SYSTEM_PROMPT: str`
  - `draft_message(*, question: str, hypothesis: str, lang: Literal["en", "zh"], catalog: Catalog, crops: Sequence[Crop], kept: Mapping[StepId, dict[str, Any]]) -> str`：`json.dumps(..., ensure_ascii=False, sort_keys=True)`，顶层键恰好是 `question`、`hypothesis`、`lang`、`factors`、`measures`、`crops`、`methods`、`layouts`、`defaults`、`limits`、`kept`

`SYSTEM_PROMPT` 要写明这几条（措辞由实现者定）：
- 你为温室实验起草研究协议，调用一次 `draft` 工具，不写别的。
- 处理因子和测量变量只能用消息里给的 ID；没有意思相符的，就在那一块给 `gap`，写明缺什么；不要拿意思不同的条目凑。
- 主要终点必须是人工测量（`kind = "manual"`）的变量。
- 物种只给学名（NCBI 的拼法），最多 3 个；不要给任何编号、随机种子或分配。
- `kept` 里的块是研究者定的，照它们来起草其余各块，不要改。
- 每块一句理由，用 `lang` 的语言。

- [ ] **Step 1: 写失败的测试**

```python
def test_message_carries_the_catalog_and_crops_without_taxon_ids(catalog):
    text = draft_message(question="Q?", hypothesis="", lang="zh", catalog=catalog,
                         crops=CROPS, kept={})
    body = json.loads(text)
    assert [f["id"] for f in body["factors"]] == ["light"]
    assert "canopy_area_growth" in [m["id"] for m in body["measures"]]
    assert "NCBITaxon" not in text
    assert {"label_en", "label_zh", "scientific_name"} == set(body["crops"][0])
```

还要写：
- `test_deprecated_variables_are_not_offered`：目录里加一个 `deprecated=True` 的人工变量（用 `catalog.toml` 的测试写法）→ 不在 `measures` 里
- `test_kept_answers_are_passed_on`：`kept={"treatments": {...}}` → `body["kept"]["treatments"]` 原样
- `test_the_message_is_stable`：同样的参数两次结果相同
- `test_prompt_asks_for_a_gap_rather_than_a_wrong_entry`：`SYSTEM_PROMPT` 同时含 `"gap"` 和 `TOOL_NAME`

- [ ] **Step 2: 跑测试，确认失败**

Run: `env PYTHONPATH=src pytest tests/guide/test_guide_draft_prompt.py -v`
Expected: FAIL

- [ ] **Step 3: 在 `src/growbridge/guide/draft_prompt.py` 实现 `SYSTEM_PROMPT` 和 `draft_message`**

`limits` 写 `{"blocks": MAX_BLOCKS, "rounds": MAX_ROUNDS, "units": MAX_UNITS, "treatments": MAX_TREATMENTS, "stages": MAX_STAGES}`。

- [ ] **Step 4: 跑测试，确认通过**

Run: `env PYTHONPATH=src pytest tests/guide/test_guide_draft_prompt.py -v`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add src/growbridge/guide/draft_prompt.py tests/guide/test_guide_draft_prompt.py
git commit -m "feat: guide prompt gives the model the catalog and asks for gaps"
```

---

### Task 3: 一次同步模型调用

**Files:**
- Create: `src/growbridge/guide/advisor.py`
- Test: `tests/guide/test_guide_advisor.py`

**Interfaces:**
- Consumes：`ModelClient`（`agents/llm.py:79`，`async create(*, model, system, messages, tools, max_tokens, effort) -> ModelReply`）；`CallBudget.reserve` / `charge`（`agents/budget.py`）；`role_price`（`agents/dispatch.py`）；`RoleModel`（`config.py`）；`Denied`（`ports.py`）；`SYSTEM_PROMPT`（Task 2）；`TOOL_NAME`（Task 1）
- Produces:
  - `GUIDE_CALL_SECONDS = 90.0`
  - `GUIDE_ROLE = RoleModel(effort="low", max_tokens=8192)`
  - `REASON_TIMEOUT = "guide_model_timeout"`、`REASON_ERROR = "guide_model_error"`、`REASON_INVALID = "guide_model_invalid"`
  - `class Asked(Model)`：`ok: bool`、`reason: str | None = None`、`tool_input: dict[str, Any] | None = None`、`model: str`、`stop_reason: str = ""`、`input_tokens: int = 0`、`output_tokens: int = 0`、`cost: float = 0.0`、`ms: int = 0`
  - `class GuideAdvisor`：`__init__(self, client: ModelClient, budget: CallBudget, role: RoleModel = GUIDE_ROLE, *, timeout: float = GUIDE_CALL_SECONDS)`，四个参数存为同名属性；`async def ask(self, project_id: str, user: str, tool: dict[str, Any]) -> Asked`

`ask` 的顺序：
1. `budget.reserve(project_id, calls=1)`。抛 `Denied` 时返回 `ok=False`、`reason=denied.reason or denied.code`，不调用模型。
2. `await asyncio.wait_for(client.create(model=role.model, system=SYSTEM_PROMPT, messages=[{"role": "user", "content": user}], tools=[tool], max_tokens=role.max_tokens, effort=role.effort), timeout)`。超时返回 `REASON_TIMEOUT`；其他异常只 `log.warning` 异常类型名，返回 `REASON_ERROR`。
3. `role_price(role).cost(...)` 后 `budget.charge(project_id, cost)`。
4. 回答里恰好一个名为 `TOOL_NAME` 的工具调用：`ok=True` 和它的 `input`；否则 `REASON_INVALID`（已计费，`stop_reason` 照记）。
5. `ms` 从第 2 步开始计。

从 `agents.dispatch` 导入 `role_price` 若造成循环导入，就把它移到 `agents/llm.py` 的 `TokenPrice` 旁边，`dispatch` 再从那里导入。

- [ ] **Step 1: 写失败的测试**

预算用 `CallBudget(Database(tmp_path / "a.db"), clock)`（照 `tests/tasks/test_tasks_budget.py`）；客户端用 `growbridge.sim.llm` 的 `ScriptedClient`、`tool_reply`、`text_reply`。

```python
async def test_a_call_reserves_and_charges(budget):
    budget.set("p1", Budget(max_calls=5, max_cost=1.0))
    client = ScriptedClient([tool_reply(ToolCall(id="t1", name="draft", input={"hypothesis": "H."}))])
    asked = await GuideAdvisor(client, budget).ask("p1", "{}", DRAFT_TOOL)
    assert asked.ok and asked.tool_input == {"hypothesis": "H."}
    assert client.requests[0]["effort"] == "low" and client.requests[0]["max_tokens"] == 8192
    assert client.requests[0]["tools"] == [DRAFT_TOOL]
    assert budget.usage("p1").calls == 1  # 用 BudgetUsage 的实际字段名
```

还要写：
- `test_no_budget_means_no_call`：`reason == "budget_not_set"`，`client.requests == []`
- `test_exhausted_budget_means_no_call`：`reason == "budget_calls_exhausted"`
- `test_slow_model_times_out_without_blocking`：`create` 里 `await asyncio.sleep(5)`，`timeout=0.05` → `reason == "guide_model_timeout"`，用时少于 1 秒
- `test_client_error_is_a_reason`：照 `tests/dispatch/test_dispatch_run.py` 的 `FailingClient` → `reason == "guide_model_error"`
- `test_reply_without_the_tool_call_is_invalid_and_charged`：`text_reply("hi")` → `reason == "guide_model_invalid"`，预算记了一次
- `test_configured_role_is_used`：`RoleModel(effort="medium")` → 请求里 `effort == "medium"`

- [ ] **Step 2: 跑测试，确认失败**

Run: `env PYTHONPATH=src pytest tests/guide/test_guide_advisor.py -v`
Expected: FAIL

- [ ] **Step 3: 在 `src/growbridge/guide/advisor.py` 实现 `GuideAdvisor.ask`**

- [ ] **Step 4: 跑测试，确认通过**

Run: `env PYTHONPATH=src pytest tests/guide/test_guide_advisor.py -v`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add src/growbridge/guide/advisor.py tests/guide/test_guide_advisor.py
git commit -m "feat: guide asks the model once within the project budget"
```

---

### Task 4: 每块显示的值

**Files:**
- Create: `src/growbridge/guide/sheet.py`
- Test: `tests/guide/test_guide_sheet.py`

**Interfaces:**
- Consumes：`GuideEvent`、`EventKind`；`Chosen`、`Source`、`latest_chosen`、`step_states`（`guide/draft.py`）；`ANSWERED`、`DEPENDS_ON`、`StepId`；`DraftBlock`（Task 1）
- Produces:
  - `class DraftHead(Model)`：`draft_id: str`、`based_on: int`、`question: str`
  - `def new_head(events: Sequence[GuideEvent], question: str) -> DraftHead`：`draft_id = "d-" + secrets.token_hex(6)`，`based_on` 是 `events[-1].seq`（没有事件为 0）
  - `def draft_events(head: DraftHead, call: Mapping[str, Any], blocks: Mapping[StepId, DraftBlock]) -> list[tuple[str, EventKind, dict[str, Any]]]`：先调用记录（`question` 步），再按 `ANSWERED` 顺序每块一条；形状见 Global Constraints
  - `class DraftInfo(Model)`：`draft_id: str`、`based_on: int`、`question: str`、`seq: int`、`at: float`、`ok: bool`、`reason: str | None`、`superseded: bool`、`stale: bool`
  - `def latest_draft(events: Sequence[GuideEvent]) -> DraftInfo | None`：没被 `superseded` 的调用记录里，`(based_on, seq)` 最大的那条；`stale` 是"最新的 `question` 答案里 `question` 字段 ≠ 草稿的 `question`"
  - `class Shown(Model)`：`step: StepId`、`answer: dict[str, Any] | None = None`、`source: Source | None = None`、`origin: Literal["draft", "chosen"] | None = None`、`seq: int | None = None`、`option_ids: tuple[str, ...] = ()`、`reason: str = ""`、`gap: str | None = None`、`dropped: str | None = None`、`unverified: tuple[str, ...] = ()`、`stale: bool = False`、`needs_review: bool = False`、`suggestion: dict[str, Any] | None = None`
  - `def shown_blocks(events: Sequence[GuideEvent]) -> tuple[Shown, ...]`：按 `ANSWERED` 顺序
  - `def shown_answers(events: Sequence[GuideEvent]) -> dict[StepId, Chosen]`：有答案的块转成 `Chosen`（草稿块的 `source` 是 `"model"`，`question` 块是 `"own"`；`seq` 是那条 `suggested` 事件的 `seq`）
  - `def kept_steps(events: Sequence[GuideEvent]) -> frozenset[StepId]`：最新 `chosen` 的来源是 `own` 或 `system` 的步骤，不含 `question`

**`shown_blocks` 的规则**（只看 `latest_draft` 那一份；它 `ok` 为假时各块都按 `chosen`）：
- 这一块的草稿有 `answer`，并且这一块没有 `chosen` 或最新 `chosen.seq <= based_on`：显示草稿，`origin="draft"`、`source="model"`、`suggestion={"draft", "seq", "fields": sorted(answer)}`、`stale=info.stale`。
- `question` 块特殊：显示 `{"question": <chosen 的问题>, "hypothesis": <草稿的假设>}`，`source="own"`，`suggestion.fields == ["hypothesis"]`。
- 否则有 `chosen` 就显示它（`origin="chosen"`，来源照 `chosen`），没有就空着；草稿这一块的 `gap`、`dropped`、`unverified` 照样附上。
- `needs_review`：`chosen` 块照 `step_states`；草稿块在 `DEPENDS_ON` 的某一步有 `seq > based_on` 的 `chosen` 时为真。

- [ ] **Step 1: 写失败的测试**

事件用 `GuideEvent(...)` 直接造，写一个小工厂 `ev(seq, step, kind, payload)`。

```python
def test_a_draft_shows_over_a_choice_made_before_it_started():
    events = [chosen(1, "question", {"question": "Q?", "hypothesis": ""}, "own"),
              chosen(2, "measures", MEASURES, "carried"),
              *draft(3, based_on=2, question="Q?", blocks={"measures": OTHER_MEASURES})]
    shown = {s.step: s for s in shown_blocks(events)}
    assert shown["measures"].answer == OTHER_MEASURES and shown["measures"].origin == "draft"
    assert shown["measures"].source == "model"
```

还要写：
- `test_a_choice_made_while_drafting_is_not_covered`：`based_on=2`，`measures` 的 `chosen` 在 `seq=4`，草稿写在 `seq=5` → 显示 `chosen`
- `test_a_changed_question_makes_the_draft_stale`：草稿后 `question` 改了文字 → `latest_draft(...).stale`，草稿块 `stale` 为真
- `test_a_changed_hypothesis_alone_is_not_stale`
- `test_the_newest_of_two_overlapping_drafts_wins`：两份草稿 `based_on` 分别为 2 和 3，写入顺序相反 → 只显示 `based_on=3` 那份的块
- `test_a_newer_draft_replaces_an_older_one_entirely`：旧草稿有 `scale`，新草稿 `scale` 被丢弃 → `scale` 显示 `chosen` 或空，不显示旧草稿的
- `test_a_gap_shows_the_earlier_choice_with_the_note`
- `test_a_failed_draft_shows_the_choices`
- `test_a_superseded_draft_is_ignored`
- `test_the_question_block_takes_the_hypothesis_from_the_draft`：`source == "own"`、`suggestion["fields"] == ["hypothesis"]`
- `test_a_dependency_chosen_after_the_draft_marks_it_for_review`：`treatments` 的 `chosen` 在 `based_on` 之后 → `analysis`、`scale` 的草稿块 `needs_review`
- `test_kept_steps_are_own_or_system_choices`：`carried` 和 `model` 不算，`question` 不算
- `test_shown_answers_turn_draft_blocks_into_model_choices`
- `test_draft_events_round_trip`：`draft_events(...)` 写出的 payload 经 `GuideEvent` 读回，`latest_draft` 和 `shown_blocks` 得到原来的值

- [ ] **Step 2: 跑测试，确认失败**

Run: `env PYTHONPATH=src pytest tests/guide/test_guide_sheet.py -v`
Expected: FAIL

- [ ] **Step 3: 在 `src/growbridge/guide/sheet.py` 实现上面的函数**

- [ ] **Step 4: 跑测试，确认通过**

Run: `env PYTHONPATH=src pytest tests/guide -v`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add src/growbridge/guide/sheet.py tests/guide/test_guide_sheet.py
git commit -m "feat: guide works out what each block shows from choices and the latest draft"
```

---

### Task 5: `GuideServices`，选择路由认得草稿和 NCBI 选项

**Files:**
- Create: `src/growbridge/guide/services.py`
- Modify: `src/growbridge/workbench/guide.py`
- Modify: `src/growbridge/workbench/api.py`（`guide=` 的类型和挂载那一行，净增 0 行）
- Modify: `tests/workbench/workbench_support.py`（`guide=GuideServices(self.guide)`）
- Test: `tests/workbench/test_workbench_guide_choose.py`

**Interfaces:**
- Consumes：`lookup_hits`、`GuideStore.add_crop` / `added_crops`、`taxon_option`、`crop_label`（已在本分支）；`GuideAdvisor`（Task 3）；`NcbiTaxonomy`（已在本分支）
- Produces:
  - `guide/services.py`：`class GuideServices(NamedTuple)`：`store: GuideStore`、`advisor: GuideAdvisor | None = None`、`taxonomy: NcbiTaxonomy | None = None`（建法在 Task 8）
  - `workbench/guide.py`：
    - `add_guide_routes(router, operator, workflow, services: GuideServices, access=None)`
    - `_Guide.__init__(self, workflow, services: GuideServices, access)`：存 `self.services`，`self.guide = services.store` 不变
    - `_Guide.offered(self, session, step, events) -> StepOptions`：`options_for(step, catalog, seed, CROPS + store.added_crops())`，作物步再加上 `lookup_hits(events)` 里还没出现的 ID 的 `taxon_option`；`step_options` 路由和 `choose` 都改用它
    - `class DraftRef(Body)`：`draft: Ident`、`seq: int = Field(ge=1)`
    - `ChooseIn.suggestion: DraftRef | None = None`
  - `workbench/api.py`：`create_workbench(..., guide: GuideServices | None = None, ...)`，`Workbench` 同样改

**`choose` 的变化：**
- 带了 `suggestion`：那个 `seq` 必须是本会话、本步、`payload["draft"] == ref.draft`、`payload["block"]["answer"]` 不为空的 `suggested` 事件，否则 `_invalid(step, "that draft was not made for this step")`。
- `fields` = 答案里和草稿答案相同的键，排好序（`question` 步不算 `question` 键）。
- 来源：不是 `question` 步、并且答案和草稿答案完全相同 → `"model"`；否则有 `option_ids` → `"system"`；否则 `"own"`。带了 `suggestion` 时 `chosen` 加 `"suggestion": {"draft", "seq", "fields"}`。
- 作物步选的是 `lookup_hits` 里的 ID、并且它还不在作物表里：`with self.guide.db.transaction():` 里先 `append_many`，再 `add_crop(taxon=hit.curie, scientific_name=hit.scientific_name, label=crop_label(hit), rank=hit.rank, checked_on=<查询事件 at 的 UTC 日期 ISO>, actor=actor.id)`。

- [ ] **Step 1: 写失败的测试**

沿用 `tests/workbench/test_workbench_guide.py` 的 `new_project`、`start`、`choose`。草稿事件用 `bench.guide.append_many(sid, draft_events(head, CALL_OK, blocks), "op")` 写进去。

```python
def test_confirming_a_drafted_block_unchanged_records_model(bench, operator, sid):
    n = seq_of_block(bench, sid, "measures")
    body = {"answer": MEASURES, "suggestion": {"draft": HEAD.draft_id, "seq": n}}
    view = bench.post(operator, f"{GUIDE}/{sid}/steps/measures/choose", body).json()
    chosen = last_event(bench, sid, "chosen").payload
    assert chosen["source"] == "model"
    assert chosen["suggestion"] == {"draft": HEAD.draft_id, "seq": n,
                                    "fields": ["primary_endpoint", "variables"]}
```

还要写：
- `test_an_edited_drafted_block_is_own_and_names_the_kept_fields`：改了主要终点 → `source == "own"`、`fields == ["variables"]`
- `test_a_hypothesis_from_the_draft_is_named_but_the_question_stays_own`
- `test_a_draft_ref_of_another_step_is_refused`：422 `guide_answer_invalid`，事件数不变
- `test_a_lookup_option_can_be_chosen_and_joins_the_crop_table`：选 `ncbi-1759395` → `source == "system"`；`bench.guide.added_crops()` 有它，`checked_on` 是事件那天；新会话的作物选项里也有它
- `test_a_lookup_option_from_another_session_is_refused`：422，作物表不变
- `test_step_options_include_this_sessions_lookups`
- 第 1 块的 `tests/workbench/test_workbench_guide.py` 原样通过

- [ ] **Step 2: 跑测试，确认失败**

Run: `env PYTHONPATH=src pytest tests/workbench/test_workbench_guide_choose.py -v`
Expected: FAIL

- [ ] **Step 3: 按 Interfaces 实现**

- [ ] **Step 4: 跑测试，确认通过**

Run: `env PYTHONPATH=src pytest tests/workbench tests/guide -q`
Expected: PASS；`wc -l src/growbridge/workbench/api.py` 仍是 785

- [ ] **Step 5: 提交**

```bash
git add src/growbridge/guide/services.py src/growbridge/workbench/guide.py src/growbridge/workbench/api.py tests/workbench
git commit -m "feat: guide choices record drafted values and NCBI-checked crops"
```

---

### Task 6: `draft` 路由，视图和复核按显示的值

**Files:**
- Create: `src/growbridge/workbench/guide_draft.py`
- Modify: `src/growbridge/workbench/guide.py`（`view` 加 `sheet`；`review` 改用 `shown_answers`；`add_guide_routes` 末尾调用 `add_guide_draft_routes`）
- Modify: `src/growbridge/denial_codes.py`、`src/growbridge/web/workbench/i18n/denials.{en,zh}.js`、`tests/web/fixtures/message-codes.json`
- Modify: `docs/wiki/{en,zh-CN}/API-Reference.md`（74 → 75）
- Test: `tests/workbench/test_workbench_guide_draft.py`

**Interfaces:**
- Consumes：Task 1–5 的全部；`Crop`、`CROPS`；`TaxonomyUnavailable`、`Lookup`
- Produces:
  - `add_guide_draft_routes(router: APIRouter, operator: Dependency, run: "_Guide") -> None`（`_Guide` 只在 `TYPE_CHECKING` 下导入）
  - `POST /wb/guide/sessions/{session_id}/draft`，无请求体，回答会话视图
  - `async def resolve_crop(draft: CropDraft | None, *, crops: Sequence[Crop], taxonomy: NcbiTaxonomy | None, asked_at: float) -> tuple[DraftBlock, dict[str, Any] | None]`：返回作物块和要记的 `offered` 载荷（没有查询时为 `None`）
  - 会话视图加 `"sheet": {"model": bool, "lookup": bool, "draft": DraftInfo | None, "blocks": [Shown]}`（`model_dump(mode="json")`）
  - 拒绝原因 `_register("state", ("guide_model_off", ()), action=False)`

**`resolve_crop`：**
1. `draft` 为 `None`：`DraftBlock(dropped="the draft has no crop")`，不查询。
2. 按学名（不分大小写）在 `crops` 里找：找到就是 `answer={"crop": c.label_en, "crop_taxon": c.taxon, "cultivar", "batch"}`、`option_ids=(c.key,)`，不查询。
3. 否则 `taxonomy` 为 `None`：`DraftBlock(unverified=scientific_names)`。
4. 否则 `await taxonomy.lookup(scientific_names)`。`hits` 的第一个：`answer={"crop": crop_label(hit), "crop_taxon": hit.curie, "cultivar", "batch"}`、`option_ids=(f"ncbi-{hit.taxid}",)`；没有命中：`unverified=scientific_names`。载荷照 Global Constraints。
5. 抛 `TaxonomyUnavailable` 或 `httpx.HTTPError`：`unverified=scientific_names`，载荷是 `error` 那种。

**`draft` 怎么处理：**
1. `run.session(..., write=True)`。`services.advisor` 为 `None` → `Denied("state", reason="guide_model_off")`。没有 `question` 的 `chosen` → `_invalid("question", "write the research question first")`。
2. `head = new_head(events, question)`；`kept = kept_steps(events)`；`kept_answers = {s: latest_chosen(events)[s].answer for s in kept}`。
3. `asked = await advisor.ask(pid, draft_message(..., crops=CROPS + store.added_crops(), kept=kept_answers), DRAFT_TOOL)`。
4. 重新读事件。有 `seq > head.based_on` 的 `saved`：只写调用记录，`superseded=True`。
5. `asked.ok` 为假：只写调用记录。
6. `read_draft(...)` 抛 `ValueError`：调用记录 `ok=False`、`reason="guide_model_invalid"`、`raw=asked.tool_input`、`error` 取前 500 字。
7. 否则 `resolve_crop(...)`，作物块按块校验（`answer_problems("crop", ...)`，不过就 `dropped`）；`kept` 里有 `crop` 时作物块是 `DraftBlock(kept=True)` 且不查询。
8. 一次 `append_many`：查询的 `offered`（若有）、`draft_events(head, call, blocks)`。返回视图。

- [ ] **Step 1: 写失败的测试**

测试台：`GuideServices(bench.guide, advisor=GuideAdvisor(ScriptedClient([...]), bench.budget), taxonomy=NcbiTaxonomy(transport=MockTransport(...), sleep=no_wait))`；预算用 `bench.budget.set(pid, Budget(...))`。

```python
def test_a_draft_fills_every_block_from_one_call(bench, operator, sid):
    choose(bench, operator, sid, "question", {"question": "Q?", "hypothesis": ""})
    view = bench.post(operator, f"{GUIDE}/{sid}/draft", {}).json()
    blocks = {b["step"]: b for b in view["sheet"]["blocks"]}
    assert all(blocks[s]["origin"] == "draft" for s in ANSWERED)
    assert blocks["crop"]["answer"]["crop_taxon"] == "NCBITaxon:4236"
    assert view["sheet"]["draft"]["ok"] is True
    assert len(scripted.requests) == 1 and bench.budget.usage(pid).calls == 1
```

还要写：
- `test_drafting_needs_the_question_first`：422
- `test_drafting_without_a_model_is_refused`：409 `guide_model_off`
- `test_budget_not_set_is_recorded`：200，`draft.ok` 为假、`reason == "budget_not_set"`，客户端没收到请求
- `test_an_invalid_tool_input_is_recorded_with_its_raw_text`
- `test_a_crop_in_the_table_is_not_looked_up`：transport 收到 0 个请求
- `test_a_crop_found_in_ncbi_is_offered_and_drafted`：`option_ids == ["ncbi-1759395"]`；作物步的选项里有它
- `test_unreachable_ncbi_leaves_the_crop_unverified`：transport 抛 `httpx.ConnectError` → 作物块 `unverified == ["Lactuca sativa var. longifolia"]`，其余块有答案
- `test_kept_blocks_are_passed_and_not_redrafted`：先 `choose` 一个 `own` 的 `measures` → 用户消息的 `kept` 里有它，`measures` 块显示 `chosen`
- `test_a_draft_that_lands_after_a_save_is_superseded`：客户端在 `create` 里先经 `bench` 保存协议并记 `saved` → 各块没写，调用记录 `superseded`
- `test_review_follows_the_shown_values`：起草后不接受，`GET review` 的协议就是草稿组成的，`ready` 为真
- `test_model_identity_cannot_draft`：409 `model_no_controls`
- `test_another_operator_cannot_draft`：409 `guide_not_owner`
- `test_the_user_message_has_nothing_of_another_project`：另一个项目先保存一个协议（问题文字 `"OTHER"`）→ 用户消息里没有 `"OTHER"`

- [ ] **Step 2: 跑测试，确认失败**

Run: `env PYTHONPATH=src pytest tests/workbench/test_workbench_guide_draft.py -v`
Expected: FAIL

- [ ] **Step 3: 实现路由；登记 `guide_model_off`；重新导出拒绝码；加文案；改 wiki 路由数**

文案：`guide_model_off` zh"这个部署没有开启模型，请直接填写各块"，en"This deployment has no model; fill in the blocks yourself"。

- [ ] **Step 4: 跑测试，确认通过**

Run: `env PYTHONPATH=src pytest -q && node --test tests/web/*.test.mjs`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add src/growbridge/workbench src/growbridge/denial_codes.py src/growbridge/web/workbench/i18n/denials.*.js tests docs/wiki
git commit -m "feat: guide drafts every block from the research question in one call"
```

---

### Task 7: `accept` 和 `lookup` 路由，端到端

**Files:**
- Modify: `src/growbridge/workbench/guide_draft.py`
- Modify: `src/growbridge/denial_codes.py`、`i18n/denials.{en,zh}.js`、`tests/web/fixtures/message-codes.json`
- Modify: `docs/wiki/{en,zh-CN}/API-Reference.md`（75 → 77，"八条引导路由" → "十一条"）
- Test: `tests/workbench/test_workbench_guide_accept.py`

**Interfaces:**
- Consumes：Task 4–6
- Produces:
  - `POST /wb/guide/sessions/{session_id}/accept`，无请求体，回答会话视图
  - `class LookupIn(Body)`：`names: tuple[str, ...] = Field(min_length=1, max_length=MAX_NAMES)`
  - `POST /wb/guide/sessions/{session_id}/lookup` 回答 `{"seq": int, "options": [Option], "dropped": [DroppedTaxon], "error": str | None}`
  - 拒绝原因：`("guide_draft_stale", ())`、`("guide_lookup_off", ())`，都是 `state`、`action=False`

**`accept`：**
1. `run.session(..., write=True)`；`blocks = shown_blocks(events)`；只看 `origin == "draft"` 的块。
2. 其中有 `stale` 的 → `Denied("state", reason="guide_draft_stale")`，什么都不写。
3. 每块照 `choose` 校验：`run._checked(step, answer, declared)`，`option_ids` 必须在 `run.offered(...)` 里。有一块不过 → `_invalid(step, ...)`，什么都不写。
4. 一个事务里：每块一条 `chosen`，`{"answer", "source", "option_ids", "suggestion"}`，`source` 是 `"model"`（`question` 是 `"own"`），`suggestion` 取 `Shown.suggestion`；作物的 `option_ids` 是 `ncbi-<taxid>` 并且不在作物表里 → `add_crop`（参数同 Task 5）。
5. 没有草稿块：什么都不写，照常返回视图。

**`lookup`：** 照旧计划任务 7：`run.session(write=True)`；`taxonomy` 为 `None` → `guide_lookup_off`；`asked_at = store.clock.now()`；结果记成作物步的 `offered` 事件（载荷见 Global Constraints），回答里 `seq` 是那条事件的序号；连不上时 `error == "guide_lookup_unavailable"`。

- [ ] **Step 1: 写失败的测试**

```python
def test_accepting_writes_the_drafted_blocks_as_model_choices(bench, operator, sid):
    drafted(bench, operator, sid)  # question + draft，假模型给 FULL
    view = bench.post(operator, f"{GUIDE}/{sid}/accept", {}).json()
    chosen = latest_chosen(bench.guide.events(sid))
    assert {s: c.source for s, c in chosen.items()} == {
        "question": "own", "crop": "model", "treatments": "model",
        "measures": "model", "analysis": "model", "scale": "model"}
    assert all(b["origin"] == "chosen" for b in view["sheet"]["blocks"])
```

还要写：
- `test_a_stale_draft_cannot_be_accepted`：改了问题后 accept → 409 `guide_draft_stale`，`chosen` 数不变
- `test_one_block_that_no_longer_checks_writes_nothing`：草稿后把目录里的主要终点改成弃用（monkeypatch 目录）→ 422，什么都没写
- `test_accepting_an_ncbi_crop_adds_it_to_the_crop_table`
- `test_blocks_the_user_chose_are_left_as_they_are`：先 `choose` 一个 `own` 的 `analysis` → accept 后它仍是 `own`，没有新事件
- `test_accepting_twice_writes_nothing_the_second_time`
- `test_lookup_works_without_a_model`、`test_lookup_unreachable_falls_back_to_manual`、`test_lookup_off_is_refused`
- `test_model_identity_cannot_accept_or_lookup`
- `test_drafted_accepted_and_saved_matches_a_hand_filled_protocol`（设计 §5.4 的保证）：
  - 问题 → 起草（假模型给 `FULL`）→ `GET review`，记下协议 P1
  - accept → `GET review`，协议 P2；`P1 == P2`（接受不改变协议）
  - `POST /wb/protocols` 存 P2 → `saved`；`saved.edited == []`，`saved.digest` 等于保存回答里的摘要
  - "同样的值手填，摘要相同"由第 1 块的 `test_a_complete_draft_reviews_ready_and_saves_through_the_normal_route` 锁定：accept 和 `choose` 走同一个 `_checked`，组成走同一个 `compose`

- [ ] **Step 2: 跑测试，确认失败**

Run: `env PYTHONPATH=src pytest tests/workbench/test_workbench_guide_accept.py -v`
Expected: FAIL

- [ ] **Step 3: 实现两条路由；登记两个原因；重新导出；加文案；改 wiki 路由数**

文案：
- `guide_draft_stale`：zh"研究问题改过了，这份草稿是按旧问题写的。请重新起草，或者逐块确认。"，en"The research question changed after this draft. Draft again, or confirm each block."
- `guide_lookup_off`：zh"这个部署关闭了物种在线查询，请手填编号"，en"This deployment does not look species up; enter the ID yourself"

- [ ] **Step 4: 跑测试，确认通过**

Run: `env PYTHONPATH=src pytest -q && node --test tests/web/*.test.mjs`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add src/growbridge/workbench src/growbridge/denial_codes.py src/growbridge/web/workbench/i18n/denials.*.js tests docs/wiki
git commit -m "feat: guide accepts a reviewed draft and looks species up by hand"
```

---

### Task 8: 部署接线

照旧计划任务 8，只有两处不同：`GUIDE_ROLE` 是 Task 3 的值；配置参考写 90 秒和 8192。

**Files:**
- Modify: `src/growbridge/config.py`、`src/growbridge/guide/services.py`、`src/growbridge/runtime.py:287-293`、`src/growbridge/cli.py:156-166`
- Modify: `docs/wiki/{en,zh-CN}/Configuration-Reference.md`（`roles.guide` 的默认值、90 秒上限、`ncbi_lookup`、`ncbi_email`）
- Test: `tests/guide/test_guide_services.py`、`tests/test_cli_guide_client.py`

**Interfaces:**
- Consumes：`GuideServices`（Task 5）、`GuideAdvisor`、`GUIDE_ROLE`（Task 3）、`NcbiTaxonomy`
- Produces:
  - `Settings.ncbi_lookup: bool = True`
  - `Settings.ncbi_email: str | None = Field(default=None, pattern=r"^[^@\s]+@[^@\s]+$")`
  - `guide_services(store: GuideStore, settings: Settings, budget: CallBudget, client: ModelClient | None) -> GuideServices`：有客户端时 `advisor = GuideAdvisor(client, budget, settings.roles.get("guide", GUIDE_ROLE))`；`settings.ncbi_lookup` 为真时 `taxonomy = NcbiTaxonomy(email=settings.ncbi_email)`
  - `Runtime.workbench(self, role_tokens=None, client: ModelClient | None = None) -> APIRouter`：`extra["guide"] = guide_services(self.guide, self.settings, self.budget, client) if self.guide else None`
  - `cli._serve_auto_research`：`client = model_client_or_none(runtime) if settings.roles else None` 移到 `install_input_guard(runtime)` 之后、`runtime.workbench(...)` 之前；`runtime.workbench(role_tokens_from_env(os.environ), client=client)`；删掉后面建客户端那一行，`_agents_forever` 用同一个 `client`

**注意：** 主工作区（`diagri_main`）里 `config.py` 和配置参考两页有拆分部署的未提交改动，它们不在本 worktree，也不属于本任务。只在本 worktree 里改。

- [ ] **Step 1: 写失败的测试**

- `test_guide_services_follow_the_settings`：没有客户端 → `advisor is None`；没配 `roles.guide` → `advisor.role == GUIDE_ROLE`；配了 → 用配的；`ncbi_lookup=False` → `taxonomy is None`；配了 `ncbi_email` → 请求带 email（MockTransport）
- `test_dispatcher_ignores_the_guide_role`：`make_dispatcher` 的角色里没有 `guide`
- `test_serve_builds_the_client_before_the_workbench`（照 `tests/compute/test_compute_serve.py:35-66`）：假 runtime 的 `workbench(role_tokens, client=None)` 记下 `client` 后抛 `StopHere`；`model_client_or_none` 返回哨兵 → 收到哨兵；`roles` 为空 → 收到 `None`

- [ ] **Step 2: 跑测试，确认失败**

Run: `env PYTHONPATH=src pytest tests/guide/test_guide_services.py tests/test_cli_guide_client.py -v`
Expected: FAIL

- [ ] **Step 3: 按 Interfaces 实现，改配置参考两页**

- [ ] **Step 4: 跑测试，确认通过**

Run: `env PYTHONPATH=src pytest -q`
Expected: PASS；`wc -l src/growbridge/runtime.py` 不超过 800

- [ ] **Step 5: 提交**

```bash
git add src/growbridge/config.py src/growbridge/guide/services.py src/growbridge/runtime.py src/growbridge/cli.py tests docs/wiki
git commit -m "feat: the workbench gets the model client and the guide its settings"
```

---

### Task 9: 一页草稿：各块、起草状态、原处修改

**Files:**
- Create: `src/growbridge/web/workbench/pages/guide-sheet.js`
- Modify: `src/growbridge/web/workbench/pages/guide.js`（去掉步骤栏和右侧草稿栏；没保存或保存后又有改动时显示一页草稿，否则显示第 8 步）
- Modify: `src/growbridge/web/workbench/pages/guide-steps.js`（`stepCard` 加可选参数 `suggestion`）
- Modify: `src/growbridge/web/workbench/pages.css`、`i18n/guide.{en,zh}.js`
- Modify: `tests/web/guide-page.test.mjs`、`tests/web/fixtures/guide-session.json`
- Test: `tests/web/guide-sheet.test.mjs`

**Interfaces:**
- Consumes：会话视图的 `sheet`（Task 6）；`POST …/draft`、`POST …/steps/{step}/choose`（带 `suggestion`）；`stepCard`、`summaryOf`（从 `guide.js` 移到 `guide-sheet.js` 并导出）、`roundStep`、`savedUnchanged`
- Produces（`guide-sheet.js`）:
  - `export function withShown(session)`：返回会话的副本，`steps[i].chosen.answer` 换成同一步 `sheet.blocks` 的 `answer`（没有就保留原样），给 `stepCard` 预填用
  - `export function blockCard(ctx, { block, onEdit })`：一块；`class="guide-block"`、`data-step`；来源标签 `pill pill-source-<source>`（文案 `guide.source.<source>`）；`reason`（只在 `origin === "draft"` 时）；`gap`、`dropped`、`unverified`、`needs_review`、`stale` 的说明；按钮"改"（有答案）或"自己填"（没有）
  - `export function draftStatus(ctx, { sheet, waiting, onDraft })`：等待中 / 失败（原因用拒绝码文案，`guide_model_*` 用本页文案）/ 过期 / 被保存盖过；`sheet.model` 为真时有"起草"或"重新起草"按钮
  - `export async function sheetPage(ctx, { session, base, onView, onSaved })` → `{ element, redraw(view) }`
- `stepCard(ctx, { session, step, options, onChosen, suggestion = null })`：`suggestion` 不为空时，`choose` 的请求体带上它

**页面行为：**
- 还没有 `question` 的 `chosen`：问题编辑器展开在顶部；模型开着时提交按钮文案是"起草"，`choose` 成功后自动 `POST …/draft`。
- `POST …/draft` 进行中：各块显示"AI 正在起草…"，问题块和"改"仍可用；回来后用回答的视图重画。
- 点"改"：先 `GET …/steps/{step}` 取选项，再在这块原处放 `stepCard(ctx, { session: withShown(session), step, options, onChosen, suggestion })`；`suggestion` 是这块 `origin === "draft"` 时的 `{draft, seq}`；`onChosen` 用新视图重画整页。
- 模型没开：没有"起草"按钮，不出现"AI"字样。

新 i18n 键（中英都要）：`guide.sheet.draft`（起草）、`guide.sheet.redraft`（重新起草）、`guide.sheet.waiting`（AI 正在起草…）、`guide.sheet.failed`（AI 这次没能起草：{reason}）、`guide.sheet.stale`（研究问题改过了，这份草稿是按旧问题起草的）、`guide.sheet.superseded`、`guide.sheet.edit`（改）、`guide.sheet.fill`（自己填）、`guide.sheet.gap`（目录里没有"{wanted}"，需要先提议一个新条目）、`guide.sheet.dropped`（AI 没能起草这一块，请自己填）、`guide.sheet.unverified`（没能核实物种：{names}）、`guide.sheet.reason`（理由）、`guide.source.model`（AI 起草）、`guide.model.guide_model_timeout`、`guide.model.guide_model_error`、`guide.model.guide_model_invalid`。

- [ ] **Step 1: 写失败的测试**

`tests/web/fixtures/guide-session.json` 加一份带 `sheet` 的视图（六块：五块草稿、一块缺口）。

```js
test("every drafted block shows its value, the AI mark and its reason", async () => {
  const { element } = await openSheet({ view: DRAFTED });
  const crop = block(element, "crop");
  assert.match(text(crop), /Lactuca sativa/);
  assert.equal(crop.querySelector(".pill").textContent, "AI 起草");
  assert.match(text(crop), /理由/);
});
```

还要写：
- `"a gap says what the catalog lacks and offers to fill it in"`
- `"an unverified crop names the names that were tried"`
- `"while drafting every block says so and the question can still be changed"`
- `"a failed draft says why and offers to draft again"`（`reason: "budget_not_set"` 用现有拒绝码文案）
- `"a stale draft says the question changed"`
- `"editing a drafted block opens the step prefilled and sends the draft reference"`：请求体有 `suggestion: { draft, seq }`，编辑器里的值是草稿的
- `"editing a chosen block sends no draft reference"`
- `"the question is asked first, and submitting it drafts"`：两次请求依次是 `…/steps/question/choose`、`…/draft`
- `"without a model there is no draft button and no text says AI"`（替换 `guide-page.test.mjs` 里那条"no text of the page says AI"）
- 删掉 `guide-page.test.mjs` 里步骤栏和草稿栏的测试（"the rail shows nine steps…"、"the current step is the first pending one…"、"the draft panel marks…"、"a finished step opens again…"）；各步编辑器的测试保留，改成经 `stepCard` 直接打开

- [ ] **Step 2: 跑测试，确认失败**

Run: `node --test tests/web/guide-sheet.test.mjs tests/web/guide-page.test.mjs`
Expected: FAIL

- [ ] **Step 3: 实现 `guide-sheet.js`，改 `guide.js`、`guide-steps.js`，加样式和文案**

- [ ] **Step 4: 跑测试，确认通过**

Run: `node --check src/growbridge/web/workbench/pages/guide-sheet.js src/growbridge/web/workbench/pages/guide.js src/growbridge/web/workbench/pages/guide-steps.js && node --test tests/web/*.test.mjs`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add src/growbridge/web/workbench tests/web
git commit -m "feat: guide shows the whole draft on one page, each block editable in place"
```

---

### Task 10: 检查、保存、完整协议表单、wiki

**Files:**
- Modify: `src/growbridge/web/workbench/pages/guide-sheet.js`
- Modify: `src/growbridge/web/workbench/pages/guide-review.js`（`reviewStep` 加可选参数 `beforeSave`）
- Modify: `i18n/guide.{en,zh}.js`、`pages.css`
- Modify: `docs/wiki/{en,zh-CN}/Guided-Setup.md`
- Test: `tests/web/guide-sheet.test.mjs`、`tests/web/guide-review.test.mjs`

**Interfaces:**
- Consumes：`GET …/review`（Task 6）、`POST …/accept`（Task 7）、`reviewStep`、`savedReview`
- Produces:
  - `reviewStep(ctx, { session, project, onSaved, onOpenStep, beforeSave = null })`：表单提交时先 `await beforeSave()`（不为空时），再照旧 `POST /protocols` 和 `POST …/saved`
  - `export async function checksAndSave(ctx, { session, base, project, onSaved, onOpenStep })`：一页底部的检查和保存

**`checksAndSave`：**
- 调 `reviewStep(ctx, { ..., beforeSave: () => ctx.api.post(`${base}/accept`, {}, { action }) })`，把它放进一个 `<details class="guide-full-form">`（摘要文案 `guide.sheet.fullForm`：查看完整协议表单），默认收起。缺块和问题照 `reviewStep` 现有的样子显示在折叠外面（把这两段从折叠里提出来，或另调一次 `GET …/review`，由实现者定）。
- 折叠外有一个"保存协议"按钮（`guide.sheet.save`），点它就提交折叠里的那张协议表单（`form.requestSubmit()`），所以只有一条保存路径，摘要与手填相同。
- 有块是过期草稿，或复核没有 `ready`：按钮不可点，旁边写原因（`guide.sheet.blockedStale`、`guide.sheet.blockedChecks`）。
- `accept` 返回 409 `guide_draft_stale` 时显示拒绝文案，不再往下保存。

- [ ] **Step 1: 写失败的测试**

```js
test("saving accepts the draft, saves the protocol and records it, in that order", async () => {
  const { element, calls } = await openSheet({ view: DRAFTED, review: READY });
  click(element.querySelector(".guide-save"));
  await settle();
  assert.deepEqual(calls.map((c) => `${c.method} ${c.path}`), [
    "POST /guide/sessions/s1/accept", "POST /protocols", "POST /guide/sessions/s1/saved"]);
});
```

还要写：
- `"the save button waits for every check"`：`ready: false` → 按钮不可点，写明原因
- `"a stale draft cannot be saved until it is drafted again or confirmed"`
- `"the full protocol form is folded away and saves the same way"`：展开后提交，请求顺序同上
- `"a refused accept stops the save and says why"`
- `guide-review.test.mjs`：`"beforeSave runs before the protocol is posted"`；没有 `beforeSave` 时照旧

- [ ] **Step 2: 跑测试，确认失败**

Run: `node --test tests/web/guide-sheet.test.mjs tests/web/guide-review.test.mjs`
Expected: FAIL

- [ ] **Step 3: 实现；改写 wiki《引导建立协议》中英两页**

wiki 写这些：写问题 → 起草 → 一页审阅（标记、理由、缺口、过期）→ 保存；来源四种怎么记；模型没开时的样子；目录缺口要等目录提议功能。

- [ ] **Step 4: 跑测试，确认通过**

Run: `node --check src/growbridge/web/workbench/pages/guide-sheet.js src/growbridge/web/workbench/pages/guide-review.js && node --test tests/web/*.test.mjs && env PYTHONPATH=src pytest -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add src/growbridge/web/workbench tests/web docs/wiki
git commit -m "feat: one save button accepts the draft and saves through the protocol form"
```
