# 目录提议（第 4a 块：测量变量，确认即生效）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 一页草稿的测量块碰到目录缺口时，AI 同时起草缺的人工测量变量；研究者提议、管理员确认后，条目在本部署立即可用，并能被训练导出标出、以后用 `growbridge catalog fold` 并进随包目录。

**Architecture:** `vocab/` 加四个模块：`merge.py`（随包目录 + 本地条目 → 合并目录）、`proposal_checks.py`（提议条目的检查，复用 `catalog.py` 的规则）、`proposals.py`（提议、审阅、撤回三张只追加的表）、`desk.py`（`CatalogDesk`：带检查的提议、确认、驳回、撤回，确认后把新目录装进 `workflow.catalog`），外加 `fold.py`（并入随包目录的纯函数）。`WorkflowService` 建账本、合并目录、持有 `catalog_desk`；三处启动时存下目录的地方改成每次读。路由在新的 `workbench/catalog.py`；页面加 `pages/catalog-entry.js`（共用的条目表单和状态）和 `pages/catalog.js`（`#/catalog`）。

**Tech Stack:** Python 3.11+ / FastAPI / pydantic / SQLite（`archive.db.Database`）；argparse CLI；原生 JS 工作台；pytest；`node --test`。

**Spec:** [`docs/superpowers/specs/2026-12-08-catalog-proposals-design.md`](../specs/2026-12-08-catalog-proposals-design.md)（已批准 2026-12-08），它修订 [`2026-11-27-ai-guided-setup-design.md`](../specs/2026-11-27-ai-guided-setup-design.md) 的 §2、§5.0、§5.6、§9。

## Global Constraints

**分支与提交**
- 在 `claude/intelligent-mahavira-4909a9` 上做，worktree 是 `.claude/worktrees/zealous-poitras-a2a4a6`。设计已提交（`c6ade1a`）；第一个任务的提交带上本计划。
- 提交信息用 `<type>: <description>`，结尾带 `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`。不推送、不开 PR，除非研究者说。

**跑测试**
- worktree 里一律 `PYTHONPATH=src ../../../.venv/bin/python -m pytest …`（共享 `.venv` 指向主检出的 `src/`），不用 `-n`（没有 xdist）。
- 页面测试：`node --test tests/web/`。
- CI 跑 Python 3.11 和 3.13：`uv run --isolated --no-project --python 3.11 --with pytest --with pytest-asyncio --with-editable . python -m pytest -q`。
- lint：`../../../.venv/bin/ruff check --no-cache src tests scripts` 和 `../../../.venv/bin/ruff format --no-cache --check src tests scripts`（行宽 100）。

**目录的保证**
- 没有（未发布的）本地条目时，`merged_catalog` 返回传进来的同一个 `Catalog` 对象：摘要、`snapshot_record` 和今天逐字节相同。
- 本地条目只追加：账本里没有 `UPDATE`、没有 `DELETE`；审阅和撤回 `INSERT OR IGNORE`，第一条留下。
- 定义字段 `DEFINING_FIELDS = ("id", "kind", "quantity", "unit", "method", "min", "max")` 一旦确认不再改变。
- 这一块只收 `kind = "manual"`。`factor` 的问题码是 `factor_deferred`，`sensor` 是 `kind_not_allowed`，由服务器拒绝，不只是页面不给按钮。
- 启动永远不因本地条目失败；随包目录本身不合格时照旧抛 `CatalogError`。

**谁能做**
- 模型身份不能提议、不能确认、不能驳回、不能撤回（现有 `operator`/`fresh` 依赖经 `require_operator` 拒绝，原因 `model_no_controls`）。
- 确认、驳回：`fresh` + `scope.admin_only(access, actor)`（`access is None` 时放行）。撤回：提议人本人或管理员，否则 `admin_only`。

**数值**
- `MAX_DRAFTED_ENTRIES = 3`；`LABEL_CHARS = 80`；`METHOD_CHARS = 500`；`UNIT_CHARS = 32`。
- 提议 ID 前缀：`new_id("cprop")`。
- `drafted_by` 只取 `"model:guide"` 或 `None`。

**大小**
- `runtime.py` 现在 797 行，上限 800（`tests/test_runtime_size.py`）：本计划在 `runtime.py` 里不加净行数。
- 每个改到路由、拒绝码、CLI 的任务，在同一个任务里更新中英文 wiki 的表和计数（`tests/docs/` 会检查）。

**持久化的模型**
- `archive.models.Model` 是 `frozen=True, extra="forbid"`。`DraftBlock`、`Shown` 的新字段必须有默认值，旧的引导事件才能照常回放。

## Review Focus

1. **同一个提议被确认两次**（双击、两个标签页）：第二次得到 `catalog_proposal_not_pending`（`state = "confirmed"`），目录里只有一份。测试在任务 5。
2. **两个待确认的提议用同一个 ID，先后确认**：第二个得到 `catalog_id_taken`，`workflow.catalog` 不变，第二个仍是待确认。测试在任务 4。
3. **本功能上线前写下的引导事件**（块里没有 `entries`、`entries_dropped`）：会话照常显示。测试在任务 6。
4. **从没跑过新代码的旧数据库**（没有 `catalog_proposals` 的表）上导出训练数据：没有本地条目，导出成功，数据库里也没有多出表。测试在任务 3 和任务 7。
5. **提议的 ID 是传感器别名（`temp`）、带大写或中文**：问题落在 `id` 字段上，而不是笼统的"条目无效"。测试在任务 2。

---

### Task 1: 合并目录

**Files:**
- Modify: `src/growbridge/vocab/catalog.py`（`_check_entries` 改名公开、`Catalog` 加 `local_ids`、`snapshot_record` 加 `local`）
- Modify: `src/growbridge/vocab/__init__.py`（导出新名字）
- Create: `src/growbridge/vocab/merge.py`
- Test: `tests/vocab/test_catalog_merge.py`

**Interfaces:**
- Produces:
  - `catalog.check_entries(variables: Sequence[Variable]) -> None`（原 `_check_entries`，行为和报错文字不变；`load_catalog` 改调它）。
  - `Catalog.__init__(..., *, unit_refs=None, local_ids: frozenset[str] = frozenset())`，新属性 `local_ids`（加进 `__slots__`）。
  - `Catalog.snapshot_record(names)`：用到的变量里有 `local_ids` 的，结果多一个 `"local": sorted(ids)`；没有就不加这个键。
  - `merge.CatalogConflict(Model)`：`variable_id: str`、`clash: Literal["id", "alias", "invalid"]`、`local_digest: str`（本地条目的 `defining_digest()`）、`packaged_digest: str | None`（同 ID 随包条目的定义摘要；`alias`、`invalid` 时为 None）、`detail: str = ""`。
  - `merge.MergeResult`（`@dataclass(frozen=True)`）：`catalog: Catalog`、`conflicts: tuple[CatalogConflict, ...]`、`released: frozenset[str]`。
  - `merge.merged_catalog(base: Catalog, local: Sequence[Variable]) -> MergeResult`。

- [ ] **Step 1: 写失败的测试** `tests/vocab/test_catalog_merge.py`

```python
SPAD = Variable(id="leaf_spad", kind="manual", label_en="Leaf SPAD", label_zh="叶片 SPAD",
                quantity="score", unit="1", method="SPAD-502, three readings", min=0, max=80)

def test_no_local_entries_returns_the_same_catalog():
    base = packaged_catalog()
    merged = merged_catalog(base, ())
    assert merged.catalog is base and merged.conflicts == () and merged.released == frozenset()

def test_a_released_entry_is_skipped_and_the_catalog_is_unchanged():
    base = packaged_catalog()
    merged = merged_catalog(base, (base.get("canopy_area_growth"),))
    assert merged.catalog is base and merged.released == {"canopy_area_growth"}

def test_a_local_entry_joins_with_its_own_digest():
    base = packaged_catalog()
    merged = merged_catalog(base, (SPAD,)).catalog
    assert merged.get("leaf_spad") == SPAD and merged.local_ids == {"leaf_spad"}
    assert merged.version == base.version and merged.digest != base.digest
    assert merged.digest == merged_catalog(base, (SPAD,)).catalog.digest  # deterministic

def test_same_id_other_definition_keeps_the_local_entry():
    base = packaged_catalog()
    other = base.get("canopy_area_growth").model_copy(update={"method": "by hand"})
    result = merged_catalog(base, (other,))
    assert result.catalog.get("canopy_area_growth").method == "by hand"
    assert [(c.variable_id, c.clash) for c in result.conflicts] == [("canopy_area_growth", "id")]

def test_a_local_id_equal_to_a_packaged_alias_drops_that_alias():
    base = packaged_catalog()
    temp = SPAD.model_copy(update={"id": "temp"})
    result = merged_catalog(base, (temp,))
    assert result.catalog.resolve("temp").id == "temp"
    assert "temp" not in result.catalog.get("air_temperature").aliases
    assert [(c.variable_id, c.clash) for c in result.conflicts] == [("temp", "alias")]

def test_an_entry_that_breaks_a_catalog_rule_is_left_out():
    bad = SPAD.model_copy(update={"id": "leaf_x", "quantity": "colour"})
    result = merged_catalog(packaged_catalog(), (SPAD, bad))
    assert result.catalog.get("leaf_x") is None and result.catalog.get("leaf_spad") == SPAD
    assert [(c.variable_id, c.clash) for c in result.conflicts] == [("leaf_x", "invalid")]

def test_snapshot_record_names_local_entries_only_when_used():
    merged = merged_catalog(packaged_catalog(), (SPAD,)).catalog
    assert merged.snapshot_record(["leaf_spad", "temp"])["local"] == ["leaf_spad"]
    assert "local" not in merged.snapshot_record(["temp"])
    assert "local" not in packaged_catalog().snapshot_record(["temp"])
```

- [ ] **Step 2: 跑测试，确认失败**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/vocab/test_catalog_merge.py -q`
Expected: FAIL（`ImportError: cannot import name 'merged_catalog'`）

- [ ] **Step 3: 实现**

`merged_catalog` 的算法（签名和测试定不下来的部分）：

```text
kept = []; conflicts = []; released = set(); variables = dict(base 的 id → Variable)
按 local 的顺序逐个处理 entry：
  packaged = base.get(entry.id)
  if packaged 且定义摘要相同: released.add; continue
  if packaged（定义不同）: 从 variables 去掉它；记 conflict(clash="id", packaged_digest=...)
  elif entry.id 是某个随包条目的别名: 把那个条目换成去掉这个别名的副本；记 conflict(clash="alias")
  试 check_entries([*variables.values(), *kept, entry])：
    通过 → kept.append(entry)
    CatalogError → 撤销这一步对 variables 的改动；记 conflict(clash="invalid", detail=str(err))，
                   并把这一条之前为它记的 id/alias 冲突去掉
if not kept: return MergeResult(base, tuple(conflicts), frozenset(released))
digest = sha256(f"{base.digest}\n{canonical_json([v.model_dump(mode='json') for v in sorted(kept, key=id)])}")
catalog = Catalog(base.version, digest, base.unit_aliases, 按 id 排序的全部条目,
                  unit_refs=base.unit_refs, local_ids=frozenset(v.id for v in kept))
```

`canonical_json` 来自 `growbridge.archive.ids`。不要直接复制 `load_catalog` 的检查：只调 `check_entries`。

- [ ] **Step 4: 跑测试，确认通过；再跑目录的旧测试**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/vocab -q`
Expected: PASS（含 `test_vocab_lock.py`、`test_vocab_catalog.py`）

- [ ] **Step 5: 提交**

```bash
git add docs/superpowers/plans/2026-12-08-catalog-proposals.md src/growbridge/vocab tests/vocab/test_catalog_merge.py
git commit -m "feat: merge confirmed local entries into the packaged catalog"
```

---

### Task 2: 提议条目的检查

**Files:**
- Modify: `src/growbridge/vocab/catalog.py`（`_check_variable` 拆出逐条的规则）
- Create: `src/growbridge/vocab/proposal_checks.py`
- Test: `tests/vocab/test_proposal_checks.py`

**Interfaces:**
- Consumes: 任务 1 的 `Catalog`。
- Produces:
  - `catalog.EntryProblem(Model)`：`field: str`、`code: str`、`message: str`。
  - `catalog.variable_problems(variable: Variable, ids: Collection[str]) -> tuple[EntryProblem, ...]`：`_check_variable` 的逐条版本；`_check_variable` 改为在有问题时用第一条的 `message` 抛 `CatalogError(f"{id}: {message}")`，报错文字和现在完全一样。问题码：`quantity_unknown`（field `quantity`）、`method_required`（`method`）、`aliases_not_sensor`（`aliases`）、`replaced_by_*`（`replaced_by`）、`min_above_max`（`max`）、`ref_unknown`（`refs`）。
  - `proposal_checks.ENTRY_FIELDS = ("id", "kind", "label_en", "label_zh", "quantity", "unit", "method", "min", "max")`；`PROPOSABLE_KINDS = frozenset({"manual"})`；`LABEL_CHARS = 80`、`METHOD_CHARS = 500`、`UNIT_CHARS = 32`。
  - `proposal_checks.proposal_problems(fields: Mapping[str, Any], catalog: Catalog, taken: Collection[str] = ()) -> tuple[EntryProblem, ...]`：只看 `ENTRY_FIELDS` 里的键，其余忽略；文本先去首尾空白。`taken` 是已确认提议的 ID。
  - `proposal_checks.proposed_entry(fields: Mapping[str, Any]) -> Variable`：去空白后建 `Variable`；只在 `proposal_problems` 为空后调用。

问题码（每条带字段名，页面据此把说明放到字段下面）：`required`、`id_format`（不合 `ID_PATTERN`）、`id_taken`（等于目录里的 ID 或别名，或在 `taken` 里）、`kind_not_allowed`、`factor_deferred`、`too_long`、`not_a_number`、`unit_spaces`、`unit_alias`（message 里写规范写法，如 `use Cel`），加上 `variable_problems` 的码。

- [ ] **Step 1: 写失败的测试** `tests/vocab/test_proposal_checks.py`

```python
OK = {"id": "leaf_spad", "kind": "manual", "label_en": "Leaf SPAD", "label_zh": "叶片 SPAD",
      "quantity": "score", "unit": "1", "method": "SPAD-502, three readings", "min": 0, "max": 80}

def codes(fields, taken=()):
    return {(p.field, p.code) for p in proposal_problems(fields, packaged_catalog(), taken)}

def test_a_good_manual_entry_has_no_problems():
    assert codes(OK) == set()
    assert proposed_entry({**OK, "label_en": "  Leaf SPAD "}).label_en == "Leaf SPAD"

@pytest.mark.parametrize(("change", "expected"), [
    ({"kind": "factor"}, ("kind", "factor_deferred")),
    ({"kind": "sensor"}, ("kind", "kind_not_allowed")),
    ({"id": "Leaf_SPAD"}, ("id", "id_format")),
    ({"id": "叶绿素"}, ("id", "id_format")),
    ({"id": "temp"}, ("id", "id_taken")),            # a sensor alias
    ({"id": "canopy_area_growth"}, ("id", "id_taken")),
    ({"quantity": "colour"}, ("quantity", "quantity_unknown")),
    ({"method": "  "}, ("method", "method_required")),
    ({"min": 90}, ("max", "min_above_max")),
    ({"min": "low"}, ("min", "not_a_number")),
    ({"unit": "cm 2"}, ("unit", "unit_spaces")),
    ({"unit": "C"}, ("unit", "unit_alias")),
    ({"label_zh": ""}, ("label_zh", "required")),
    ({"label_en": "x" * 81}, ("label_en", "too_long")),
    ({"method": "m" * 501}, ("method", "too_long")),
    ({"unit": "u" * 33}, ("unit", "too_long")),
])
def test_each_problem_names_its_field(change, expected):
    assert expected in codes({**OK, **change})

def test_an_id_a_confirmed_proposal_holds_is_taken():
    assert ("id", "id_taken") in codes(OK, taken={"leaf_spad"})

def test_load_catalog_messages_are_unchanged():
    with pytest.raises(CatalogError, match="x_var: a manual entry needs a method"):
        load_catalog(TOML_WITH_A_MANUAL_ENTRY_AND_NO_METHOD)
```

（`TOML_WITH_A_MANUAL_ENTRY_AND_NO_METHOD`：`version = 1` 加一个 `id = "x_var"`、`kind = "manual"`、无 `method` 的条目。）

- [ ] **Step 2: 跑测试，确认失败**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/vocab/test_proposal_checks.py -q`
Expected: FAIL（`ModuleNotFoundError: growbridge.vocab.proposal_checks`）

- [ ] **Step 3: 实现** `variable_problems`、`proposal_problems`、`proposed_entry`

`proposal_problems` 先查必填和长度，`kind`、`id`、单位这几项自己查；能建成 `Variable` 时，其余规则交给 `variable_problems(candidate, ids=目录 ID)`，不另写一份。`min`/`max` 用 `float()` 能转的就算数（`None` 和空串算没填）。

- [ ] **Step 4: 跑测试，确认通过**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/vocab -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add src/growbridge/vocab tests/vocab/test_proposal_checks.py
git commit -m "feat: check a proposed catalog entry field by field with the catalog's own rules"
```

---

### Task 3: 提议账本

**Files:**
- Create: `src/growbridge/vocab/proposals.py`
- Test: `tests/vocab/test_catalog_proposals.py`

**Interfaces:**
- Consumes: `archive.db.Database`、`archive.clock.Clock`、`archive.ids.new_id`、`canonical_json`；任务 1 的 `Variable`。
- Produces:
  - `NAMESPACE = "catalog_proposals"`；`STEPS`：设计 §5.4 的三张表，列名照抄（`catalog_proposals(id, seq, entry, proposed_by, drafted_by, guide_session_id, draft_id, project_id, at)`、`catalog_proposal_reviews(proposal_id PK, decision CHECK, reviewer, note, at)`、`catalog_proposal_withdrawals(proposal_id PK, actor, reason, at)`）。
  - `ProposalOrigin(Model)`：`drafted_by: Literal["model:guide"] | None = None`、`guide_session_id: str | None = None`、`draft_id: str | None = None`、`project_id: str | None = None`。
  - `CatalogProposal(Model)`：`id`、`seq: int`、`entry: Variable`、`proposed_by: str`、`origin: ProposalOrigin`、`at: float`。
  - `ProposalReview(Model)`：`proposal_id`、`decision: Literal["confirmed", "rejected"]`、`reviewer`、`note: str = ""`、`at`。`ProposalWithdrawal(Model)`：`proposal_id`、`actor`、`reason`、`at`。
  - `ProposalRecord(Model)`：`proposal`、`review: ProposalReview | None`、`withdrawal: ProposalWithdrawal | None`，属性 `state -> Literal["pending", "confirmed", "rejected", "withdrawn"]`（撤回优先，然后审阅，否则待确认，同 `evidence_ledger.RelationRecord.state`）。
  - `CatalogProposals(db, clock)`：`propose(entry: Variable, proposed_by: str, origin: ProposalOrigin = ProposalOrigin()) -> ProposalRecord`；`review(proposal_id, decision, reviewer, note="") -> ProposalRecord`；`withdraw(proposal_id, actor, reason) -> ProposalRecord`；`record(proposal_id) -> ProposalRecord | None`；`records() -> tuple[ProposalRecord, ...]`（按 `seq`）；`confirmed_entries() -> tuple[Variable, ...]`（已确认未撤回，按 `seq`）。`review`/`withdraw` 对不存在的 ID 抛 `KeyError`；不做状态判断（那是任务 4 的事），只保证第一条留下。
  - `read_confirmed_entries(db: Database) -> tuple[Variable, ...]`：不迁移；`sqlite_master` 里没有 `catalog_proposals` 表就返回 `()`。

- [ ] **Step 1: 写失败的测试** `tests/vocab/test_catalog_proposals.py`（用 `tests/conftest.py` 的 `db`、`clock` fixture）

```python
def test_a_proposal_starts_pending_and_keeps_its_origin(db, clock):
    ledger = CatalogProposals(db, clock)
    origin = ProposalOrigin(drafted_by="model:guide", guide_session_id="g1", draft_id="d-1", project_id="p1")
    record = ledger.propose(SPAD, "operator:alice", origin)
    assert record.state == "pending" and record.proposal.id.startswith("cprop_")
    assert ledger.record(record.proposal.id).proposal.origin == origin
    assert ledger.record(record.proposal.id).proposal.entry == SPAD

def test_the_first_review_stays(db, clock):
    ledger = CatalogProposals(db, clock)
    pid = ledger.propose(SPAD, "operator:alice").proposal.id
    ledger.review(pid, "confirmed", "operator:root", "ok")
    assert ledger.review(pid, "rejected", "operator:root").review.decision == "confirmed"

def test_withdrawal_wins_over_a_review_in_the_state(db, clock):
    ledger = CatalogProposals(db, clock)
    pid = ledger.propose(SPAD, "operator:alice").proposal.id
    assert ledger.withdraw(pid, "operator:alice", "typo").state == "withdrawn"

def test_confirmed_entries_follow_proposal_order_and_skip_the_rest(db, clock):
    ledger = CatalogProposals(db, clock)
    a = ledger.propose(SPAD, "operator:alice").proposal.id
    b = ledger.propose(SPAD.model_copy(update={"id": "leaf_n"}), "operator:alice").proposal.id
    ledger.propose(SPAD.model_copy(update={"id": "leaf_x"}), "operator:alice")
    ledger.review(b, "confirmed", "operator:root"); ledger.review(a, "confirmed", "operator:root")
    assert [v.id for v in ledger.confirmed_entries()] == ["leaf_spad", "leaf_n"]
    assert read_confirmed_entries(db) == ledger.confirmed_entries()

def test_the_ledger_never_updates_or_deletes():
    source = inspect.getsource(proposals_module)
    assert "UPDATE" not in source and "DELETE" not in source

def test_reading_an_old_database_creates_nothing(tmp_path):
    db = Database(tmp_path / "workflow.sqlite3")
    assert read_confirmed_entries(db) == ()
    assert db.one("SELECT name FROM sqlite_master WHERE name = 'catalog_proposals'") is None
```

- [ ] **Step 2: 跑测试，确认失败**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/vocab/test_catalog_proposals.py -q`
Expected: FAIL（`ModuleNotFoundError`）

- [ ] **Step 3: 实现** `proposals.py`，照 `archive/evidence_ledger.py` 的写法（`seq` 在事务里取 `MAX(seq)+1`；`entry` 存 `canonical_json(entry.model_dump(mode="json"))`）。

- [ ] **Step 4: 跑测试，确认通过**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/vocab -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add src/growbridge/vocab/proposals.py tests/vocab/test_catalog_proposals.py
git commit -m "feat: append-only ledger for catalog proposals, reviews and withdrawals"
```

---

### Task 4: 目录台与确认即生效

**Files:**
- Create: `src/growbridge/vocab/desk.py`
- Modify: `src/growbridge/workflow/service.py:128-140`（建账本、合并目录、`catalog_desk`）
- Modify: `src/growbridge/workbench/evidence.py:107-109,128,192,207,231`（目录每次读）
- Modify: `src/growbridge/research/holdout.py:66,91,94,103,152-162,178,274-283`（接受返回目录的函数）
- Modify: `src/growbridge/runtime.py:667,698`（`flow.catalog` → `lambda: flow.catalog`，行数不变）
- Test: `tests/vocab/test_catalog_desk.py`、`tests/workflow/test_workflow_live_catalog.py`

**Interfaces:**
- Consumes: 任务 1 `merged_catalog`、`MergeResult`；任务 2 `proposal_problems`、`proposed_entry`；任务 3 `CatalogProposals`、`ProposalOrigin`、`ProposalRecord`。
- Produces:
  - `desk.ProposalRefused(Exception)`：`reason: str`、`message: str`、`params: dict[str, Any]`（同 `archive/evidence_relations.RelationRefused`）。原因：`catalog_proposal_invalid`（params `{"problems": [EntryProblem 的 dict, ...]}`）、`catalog_id_taken`（`{"variable_id"}`）、`catalog_proposal_not_pending`（`{"proposal_id", "state"}`）、`record_not_found`（`{"record_kind": "catalog_proposal", "record_id"}`）。
  - `desk.ShownState = Literal["pending", "confirmed", "released", "conflict", "rejected", "withdrawn"]`。
  - `desk.CatalogDesk(proposals: CatalogProposals, base: Catalog, install: Callable[[Catalog], None])`，公开属性 `proposals`、`base`；事务用 `proposals.db.transaction()`（`CatalogProposals.db` 公开）：
    - `merged() -> MergeResult`（`base` + `proposals.confirmed_entries()`）
    - `propose(fields: Mapping[str, Any], proposed_by: str, origin: ProposalOrigin, current: Catalog) -> ProposalRecord`
    - `confirm(proposal_id: str, reviewer: str, note: str = "") -> ProposalRecord`
    - `reject(proposal_id: str, reviewer: str, note: str = "") -> ProposalRecord`
    - `withdraw(proposal_id: str, actor: str, reason: str) -> ProposalRecord`
    - `shown_state(record: ProposalRecord, merge: MergeResult) -> ShownState`（已确认的：在 `merge.released` → `released`；在 `merge.conflicts` → `conflict`；否则 `confirmed`）
  - `WorkflowService` 新属性：`catalog_proposals: CatalogProposals`、`base_catalog: Catalog`（`catalog or packaged_catalog()`）、`catalog_desk: CatalogDesk`；`catalog` 是 `merged_catalog(base_catalog, catalog_proposals.confirmed_entries()).catalog`。每个冲突用 `logging.getLogger(__name__).warning` 记一条（ID、`clash`、两边定义摘要）。
  - `EvidenceRoutes(archive, catalog: Callable[[], Catalog], access=None)`；`add_evidence_routes` 传 `lambda: workflow.catalog`。
  - `project_outcomes(matching, owners_of, catalog: Catalog | Callable[[], Catalog] | None = None)` 和 `HoldoutRegistry(db, clock, outcomes=None, catalog: Catalog | Callable[[], Catalog] | None = None)`：传 `Catalog` 的旧调用不变；`.catalog` 成为每次求值的属性。

`confirm` 的顺序（设计 §5.5）：取记录（没有 → `record_not_found`）；不是 `pending` → `catalog_proposal_not_pending`；对条目重跑 `proposal_problems(entry 的字段, base, taken=已确认 ID)`（`id_taken` → `catalog_id_taken`，其他 → `catalog_proposal_invalid`）；`with db.transaction()`：写审阅，`merged()`，这个 ID 不在 `merged.catalog.local_ids` 就抛（事务回滚）；事务外调用 `install(merged.catalog)`。`reject` 和 `withdraw` 只对 `pending` 有效。

- [ ] **Step 1: 写失败的测试**

`tests/vocab/test_catalog_desk.py`：

```python
def desk(db, clock, installed):
    return CatalogDesk(CatalogProposals(db, clock), packaged_catalog(), installed.append)

def test_confirm_installs_a_catalog_with_the_entry(db, clock):
    installed = []; d = desk(db, clock, installed)
    pid = d.propose(OK, "operator:alice", ProposalOrigin(), packaged_catalog()).proposal.id
    assert d.confirm(pid, "operator:root").state == "confirmed"
    assert installed[-1].get("leaf_spad").method == OK["method"]

def test_a_bad_proposal_is_refused_with_its_problems(db, clock):
    with pytest.raises(ProposalRefused) as refused:
        desk(db, clock, []).propose({**OK, "kind": "factor"}, "operator:alice", ProposalOrigin(), packaged_catalog())
    assert refused.value.reason == "catalog_proposal_invalid"
    assert refused.value.params["problems"][0]["code"] == "factor_deferred"

def test_the_second_confirm_of_the_same_id_is_refused_and_changes_nothing(db, clock):  # Review Focus 2
    installed = []; d = desk(db, clock, installed)
    first = d.propose(OK, "operator:alice", ProposalOrigin(), packaged_catalog()).proposal.id
    second = d.propose({**OK, "method": "other"}, "operator:bob", ProposalOrigin(), packaged_catalog()).proposal.id
    d.confirm(first, "operator:root")
    with pytest.raises(ProposalRefused) as refused:
        d.confirm(second, "operator:root")
    assert refused.value.reason == "catalog_id_taken" and len(installed) == 1
    assert d.proposals.record(second).state == "pending"

def test_only_pending_proposals_can_be_reviewed_or_withdrawn(db, clock):
    d = desk(db, clock, [])
    pid = d.propose(OK, "operator:alice", ProposalOrigin(), packaged_catalog()).proposal.id
    d.withdraw(pid, "operator:alice", "typo")
    with pytest.raises(ProposalRefused) as refused:
        d.confirm(pid, "operator:root")
    assert refused.value.params == {"proposal_id": pid, "state": "withdrawn"}
```

`tests/workflow/test_workflow_live_catalog.py`（用现有 `WorkflowService` 测试的建法和 `tests/vocab_support.py` 的 `TEST_CATALOG`）：

```python
def test_a_confirmed_entry_is_known_everywhere_at_once(...):
    flow = <WorkflowService with TEST_CATALOG>
    evidence = EvidenceRoutes(archive, lambda: flow.catalog)
    holdouts = HoldoutRegistry(db, clock, None, lambda: flow.catalog)
    pid = flow.catalog_desk.propose(OK, "operator:alice", ProposalOrigin(), flow.catalog).proposal.id
    flow.catalog_desk.confirm(pid, "operator:root")
    assert flow.catalog.get("leaf_spad") is not None
    assert check_protocol(protocol_declaring("leaf_spad"), flow.catalog, frozenset()) == []
    assert holdouts.catalog.canonical("leaf_spad") == "leaf_spad"
    assert evidence.catalog().get("leaf_spad") is not None

def test_a_restart_rebuilds_the_merged_catalog(...):
    # confirm in one WorkflowService, build a second on the same db: it has the entry
def test_a_conflict_does_not_stop_the_service(...):
    # 账本里放一个和 TEST_CATALOG 里某条同 ID 不同定义的已确认条目（直接用 CatalogProposals 写）；
    # 新建 WorkflowService 不抛异常，catalog 用本地定义，日志里有一条 WARNING（caplog）
def test_without_local_entries_the_catalog_is_the_base_object(...):
    # WorkflowService(..., catalog=TEST_CATALOG).catalog is TEST_CATALOG
```

- [ ] **Step 2: 跑测试，确认失败**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/vocab/test_catalog_desk.py tests/workflow/test_workflow_live_catalog.py -q`
Expected: FAIL（`ModuleNotFoundError: growbridge.vocab.desk`）

- [ ] **Step 3: 实现** `desk.py`、`WorkflowService` 的三个新属性（`install` 用 `lambda c: setattr(self, "catalog", c)`）、`EvidenceRoutes`/`holdout.py` 的读法、`runtime.py` 两处 lambda。

- [ ] **Step 4: 跑测试，确认通过；再跑受影响的旧测试和大小测试**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/vocab tests/workflow tests/research tests/workbench/test_workbench_evidence*.py tests/dataset tests/dispatch tests/test_runtime_size.py -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add src/growbridge/vocab/desk.py src/growbridge/workflow/service.py src/growbridge/workbench/evidence.py src/growbridge/research/holdout.py src/growbridge/runtime.py tests/vocab/test_catalog_desk.py tests/workflow/test_workflow_live_catalog.py
git commit -m "feat: a confirmed catalog entry takes effect at once in every catalog user"
```

---

### Task 5: 目录路由、拒绝码、收件箱

**Files:**
- Create: `src/growbridge/workbench/catalog.py`
- Modify: `src/growbridge/workbench/api.py`（在 `add_evidence_relation_routes` 那一行旁边挂 `add_catalog_routes`）
- Modify: `src/growbridge/workbench/reads.py`（`_inbox_routes` 加 `_catalog_items`）
- Modify: `src/growbridge/denial_codes.py`（新原因的粗码用已有的 `param`、`state`，wiki 的拒绝码表不变）
- Modify: `src/growbridge/web/workbench/i18n/denials.en.js`、`denials.zh.js`；重新生成 `tests/web/fixtures/message-codes.json`
- Modify: `docs/wiki/en/API-Reference.md`、`docs/wiki/zh-CN/API-Reference.md`（工作台路由表和计数）
- Test: `tests/workbench/test_workbench_catalog.py`

**Interfaces:**
- Consumes: 任务 4 的 `CatalogDesk`、`ProposalRefused`、`WorkflowService.catalog_desk/base_catalog/catalog_proposals`；`GuideStore.session(session_id)`（`guide/store.py`）。
- Produces:
  - `add_catalog_routes(router: APIRouter, operator: Dependency, fresh: Dependency, workflow: WorkflowService, guide: GuideStore, access: Access | None = None) -> None`。
  - `proposal_view(record: ProposalRecord, state: ShownState, actor: Actor, access: Access | None) -> dict`：`{"id", "entry", "proposed_by", "drafted_by", "at", "state", "review", "withdrawal", "can_review", "can_withdraw", "guide_session_id", "project_id"}`。`can_review`：`access is None or Access.is_admin(actor)`，且 `state == "pending"`。`can_withdraw`：`state == "pending"` 且（提议人本人或管理员）。`guide_session_id`、`project_id` 只对管理员、单用户模式和提议人本人给出，其他人为 `None`。
  - 路由：

| 路由 | 依赖 | 体 | 回 |
| --- | --- | --- | --- |
| `GET /catalog` | `operator` | — | `{"packaged": [Variable dump...], "quantities": sorted(QUANTITIES), "proposals": [proposal_view...]}`，待确认的在前，其余按 `seq` 倒序 |
| `POST /catalog/proposals` | `operator` | `ProposalIn(Body)`：`ENTRY_FIELDS` 各字段（`kind` 默认 `"manual"`，`min`/`max` 可为 null）、`from_draft: bool = False`、`guide_session_id: str \| None`、`draft_id: str \| None` | `proposal_view` |
| `POST /catalog/proposals/{proposal_id}/review` | `fresh` + `admin_only` | `ReviewIn(Body)`：`decision: Literal["confirmed","rejected"]`、`note: Note = ""` | `proposal_view` |
| `POST /catalog/proposals/{proposal_id}/withdraw` | `operator`（提议人或管理员，否则 `admin_only`） | `WithdrawIn(Body)`：`reason: Reason` | `proposal_view` |

  带 `guide_session_id` 的提议：会话不存在 → `denials.unknown("guide_session", id)`；`project_id` 取会话的；按 `guard_project(access, actor, project_id, …)` 判可见。`drafted_by = "model:guide"` 当且仅当 `from_draft` 且有会话。`ProposalRefused` 照 `evidence_relations.as_denied` 的做法转成 `Denied(DENIAL_CODES[reason].of, message, reason=..., params=...)`。
  - 登记（`denial_codes.py`）：`_register("param", ("catalog_proposal_invalid", ("problems",)))`、`_register("state", ("catalog_id_taken", ("variable_id",)), ("catalog_proposal_not_pending", ("proposal_id", "state")))`；`action=True` 的照现有同类原因决定。（设计 §5.10 的 `catalog_factor_deferred` 归进 `catalog_proposal_invalid` 的问题码 `factor_deferred`：一个表单一种拒绝。）
  - 收件箱：`kind = "catalog_proposal"`，每个待确认提议一条，`_item("catalog_proposal", proposal.id, proposal.origin.project_id, None, proposal.at, {"variable_id": ..., "label_en": ..., "label_zh": ...})`；只在 `view.owner is None`（管理员或单用户）时给。

- [ ] **Step 1: 写失败的测试** `tests/workbench/test_workbench_catalog.py`（`Bench` 来自 `tests/workbench/workbench_support.py`）

```python
OK = {...同任务 2 的 OK，不含 kind...}

def test_single_user_proposes_and_confirms(tmp_path):
    bench = Bench(tmp_path); alice = bench.lan
    made = bench.post(alice, "/catalog/proposals", OK).json()
    assert made["state"] == "pending" and made["can_review"] is True
    done = bench.post(alice, f"/catalog/proposals/{made['id']}/review", {"decision": "confirmed"}).json()
    assert done["state"] == "confirmed"
    assert bench.workflow.catalog.get("leaf_spad") is not None

def test_confirm_needs_a_fresh_sign_in(tmp_path):
    bench = Bench(tmp_path); alice = bench.lan
    pid = bench.post(alice, "/catalog/proposals", OK).json()["id"]
    bench.clock.advance(301)
    reply = bench.post(alice, f"/catalog/proposals/{pid}/review", {"decision": "confirmed"})
    assert reply.json()["detail"]["code"] == "reauth_required"

def test_multi_user_only_an_admin_confirms(tmp_path):
    bench = Bench(tmp_path, multi_user=True)
    root, alice = bench.user("root", "admin"), bench.user("alice")
    pid = bench.post(alice, "/catalog/proposals", OK).json()["id"]
    assert bench.post(alice, f"/catalog/proposals/{pid}/review", {"decision": "confirmed"}).json()["detail"]["code"] == "admin_only"
    assert bench.post(root, f"/catalog/proposals/{pid}/review", {"decision": "confirmed"}).status_code == 200

def test_a_model_cannot_propose_or_confirm(tmp_path):
    bench = Bench(tmp_path)
    reply = bench.post(bench.lan, "/catalog/proposals", OK, headers=Bench.model("planner"))
    assert reply.json()["detail"]["reason"] == "model_no_controls"

def test_confirming_twice_is_refused_the_second_time(tmp_path):        # Review Focus 1
    ... second review → detail.reason == "catalog_proposal_not_pending", params.state == "confirmed"

def test_a_factor_is_refused_with_a_field_problem(tmp_path):
    reply = bench.post(alice, "/catalog/proposals", {**OK, "kind": "factor"})
    assert reply.json()["detail"]["reason"] == "catalog_proposal_invalid"
    assert reply.json()["detail"]["params"]["problems"][0]["field"] == "kind"

def test_only_the_proposer_or_an_admin_withdraws(tmp_path): ...
def test_a_proposal_from_a_guide_session_records_its_origin(tmp_path): ...  # drafted_by, project_id
def test_another_user_does_not_see_the_session_of_a_proposal(tmp_path): ...  # guide_session_id is None
def test_pending_proposals_reach_the_admin_inbox_only(tmp_path): ...      # kind catalog_proposal
```

（实际的 fixture 和断言写法以 `tests/workbench/workbench_support.py` 为准：`bench.workflow` 的名字、拒绝体里是 `code` 还是 `reason`，照现有同类测试。）

- [ ] **Step 2: 跑测试，确认失败**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/workbench/test_workbench_catalog.py -q`
Expected: FAIL（404）

- [ ] **Step 3: 实现路由、登记、收件箱；补中英文拒绝文案；重新生成消息码**

Run: `PYTHONPATH=src ../../../.venv/bin/python scripts/export_message_codes.py`
Expected: `tests/web/fixtures/message-codes.json` 多出三个原因

- [ ] **Step 4: 更新 API-Reference 中英文的工作台路由表（4 条新路由）和计数**

- [ ] **Step 5: 跑测试，确认通过**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/workbench tests/docs -q && node --test tests/web/`
Expected: PASS（含 `test_message_codes.py`、`test_denial_codes.py`、`test_docs_routes.py`、`messages.test.mjs`）

- [ ] **Step 6: 提交**

```bash
git add src/growbridge/workbench src/growbridge/denial_codes.py src/growbridge/web/workbench/i18n tests/web/fixtures/message-codes.json docs/wiki tests/workbench/test_workbench_catalog.py
git commit -m "feat: workbench routes to propose, confirm, reject and withdraw catalog entries"
```

---

### Task 6: 起草带条目，会话视图带提议

**Files:**
- Modify: `src/growbridge/guide/draft_tool.py`（测量块缺口的结构、`_Gap`、`_gap_block`、`_measures`、`DraftBlock`）
- Modify: `src/growbridge/guide/draft_prompt.py`（`SYSTEM_PROMPT` 加一条）
- Modify: `src/growbridge/guide/sheet.py`（`Shown` 两个字段，`shown_blocks` 照抄）
- Modify: `src/growbridge/workbench/guide.py`（`_sheet()` 加 `"proposals"`）
- Test: `tests/guide/test_guide_draft_tool.py`、`tests/guide/test_guide_draft_prompt.py`、`tests/guide/test_guide_sheet.py`、`tests/workbench/test_workbench_guide_draft.py`

**Interfaces:**
- Consumes: 任务 2 `proposal_problems`、`ENTRY_FIELDS`；任务 5 `proposal_view`。
- Produces:
  - `MAX_DRAFTED_ENTRIES = 3`（`draft_tool.py`）。
  - 测量块的缺口结构 `_MEASURES_GAP`：`gap` 的属性 `wanted`、`reason`、`entries`（`array`，`maxItems: 3`，每项 `id`、`label_en`、`label_zh`、`quantity`（`enum: sorted(QUANTITIES)`）、`unit`、`method`、`min`、`max`（`["number", "null"]`）；必填 `id, label_en, label_zh, quantity, unit, method`）。处理块仍用原来的 `_GAP`。
  - `_Gap.entries: tuple[dict[str, Any], ...] = ()`。
  - `DraftBlock.entries: tuple[dict[str, Any], ...] = ()`、`DraftBlock.entries_dropped: tuple[dict[str, str], ...] = ()`（每条 `{"id", "problem"}`）。
  - `_gap_block(gap: _Gap, catalog: Catalog | None = None) -> DraftBlock`：给了 `catalog`（只有测量块给）才看 `entries`；每项补 `kind = "manual"` 后跑 `proposal_problems(..., catalog)`，合格的按 `ENTRY_FIELDS` 留下（去空白），不合格的进 `entries_dropped`（`problem` 是第一条问题的 `field: code`）；同一个缺口里重复的 ID 第二个丢弃（`problem = "id: duplicate"`）；超过 3 个的丢弃（`problem = "too_many"`）。
  - `Shown.entries`、`Shown.entries_dropped`（同类型、同默认值）。
  - 会话视图 `sheet["proposals"]`：这个会话（`origin.guide_session_id == session_id`）提出的提议，`proposal_view` 列表。

提示词加的规则（英文原文，测试按子串断言）：
`- When the measures block is a gap, also draft each missing manual variable under the gap's \`entries\` (at most 3): an \`id\` of lower-case letters, digits and underscores; \`label_en\` and \`label_zh\`; a \`quantity\` from the list; a \`unit\` written in UCUM (for example \`cm\`, \`g\`, \`1\`, \`[ppm]\`); a \`method\` precise enough for another person to repeat; \`min\` and \`max\` when the value has bounds. Never draft a treatment factor.`

- [ ] **Step 1: 写失败的测试**

```python
# tests/guide/test_guide_draft_tool.py
GOOD = {"id": "leaf_spad", "label_en": "Leaf SPAD", "label_zh": "叶片 SPAD", "quantity": "score",
        "unit": "1", "method": "SPAD-502, three readings", "min": 0, "max": 80}

def test_a_measures_gap_carries_its_checked_entries(catalog):
    raw = variant(measures={"gap": {"wanted": "叶绿素", "reason": "r", "entries": [GOOD]}})
    blocks, _ = read(raw, catalog)
    assert blocks["measures"].gap == "叶绿素" and blocks["measures"].entries[0]["id"] == "leaf_spad"
    assert blocks["measures"].entries[0]["kind"] == "manual"

def test_a_bad_entry_is_dropped_alone(catalog):
    raw = variant(measures={"gap": {"wanted": "w", "reason": "r",
                                    "entries": [GOOD, {**GOOD, "id": "Bad Id"}, {**GOOD}]}})
    block = read(raw, catalog)[0]["measures"]
    assert [e["id"] for e in block.entries] == ["leaf_spad"]
    assert [d["problem"] for d in block.entries_dropped] == ["id: id_format", "id: duplicate"]

def test_a_treatments_gap_has_no_entries(catalog):
    raw = variant(treatments={"gap": {"wanted": "EC", "reason": "r", "entries": [GOOD]}})
    assert read(raw, catalog)[0]["treatments"].entries == ()

def test_the_measures_gap_schema_lists_quantities_not_catalog_ids():
    text = json.dumps(DRAFT_TOOL)
    assert '"score"' in text and "canopy_area_growth" not in text

# tests/guide/test_guide_draft_prompt.py
def test_prompt_asks_for_drafted_entries_and_no_factors():
    assert "also draft each missing manual variable under the gap's `entries`" in SYSTEM_PROMPT
    assert "Never draft a treatment factor." in SYSTEM_PROMPT

# tests/guide/test_guide_sheet.py
def test_an_old_gap_event_without_entries_still_shows():                 # Review Focus 3
    # 一个 suggested 事件，block 是 {"gap": "EC", "reason": "r", ...旧字段...}，没有 entries 键
    assert shown["measures"].gap == "EC" and shown["measures"].entries == ()

def test_entries_reach_the_shown_block(): ...

# tests/workbench/test_workbench_guide_draft.py
def test_the_session_view_lists_proposals_made_from_it(...): ...  # 经 POST /catalog/proposals 带 guide_session_id
```

- [ ] **Step 2: 跑测试，确认失败**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/guide tests/workbench/test_workbench_guide_draft.py -q`
Expected: FAIL（`DraftBlock` 没有 `entries`）

- [ ] **Step 3: 实现** 结构、`_gap_block`、提示词规则、`Shown` 字段、`_sheet()` 的 `proposals`。

- [ ] **Step 4: 跑测试，确认通过**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/guide tests/workbench -q`
Expected: PASS（`test_the_tool_is_fixed_and_not_strict` 仍过）

- [ ] **Step 5: 提交**

```bash
git add src/growbridge/guide src/growbridge/workbench/guide.py tests/guide tests/workbench/test_workbench_guide_draft.py
git commit -m "feat: a measures gap in the draft carries checked catalog entry drafts"
```

---

### Task 7: 训练导出标出本地条目

**Files:**
- Modify: `src/growbridge/dataset/command.py:226-239`（`_inputs` 用合并目录）
- Modify: `src/growbridge/dataset/rows_design.py:26-49`（`local` 列）
- Modify: `src/growbridge/dataset/schema.py`（`variables.csv` 的 `TABLES` 加 `_b("local", ...)`）
- Modify: `src/growbridge/dataset/croissant.py:150-164`（两个属性）
- Regenerate: `tests/dataset/golden/*`（`PYTHONPATH=src ../../../.venv/bin/python tests/dataset_support.py`）
- Modify: `tests/dataset/test_dataset_schema.py`（列清单加 `local`）
- Modify: `docs/wiki/en/Training-Dataset-Export.md`、`docs/wiki/zh-CN/Training-Dataset-Export.md`
- Test: `tests/dataset/test_dataset_local_entries.py`

**Interfaces:**
- Consumes: 任务 1 `merged_catalog`、`Catalog.local_ids`；任务 3 `read_confirmed_entries`。
- Produces:
  - `_inputs`：`catalog = merged_catalog(packaged_catalog(), read_confirmed_entries(dbs["workflow"])).catalog`，传给 `HoldoutRegistry(...)` 和 `assemble_inputs(..., catalog=catalog)`。`command.packaged_catalog` 的名字保留（`test_dataset_command.py:55` 打它的补丁）。
  - `variables.csv` 最后一列 `local`：`entry.id in current.local_ids`。描述："true when this variable is defined only in this deployment's local catalog, not in a released catalog.toml"。
  - croissant 属性：`current_catalog_digest`（`inputs.catalog.digest`）、`local_variable_ids`（`variables.csv` 里 `local` 为真的 ID，排序的 JSON 列表；没有时 `[]`）。

- [ ] **Step 1: 写失败的测试** `tests/dataset/test_dataset_local_entries.py`

```python
def test_a_round_measuring_a_local_variable_exports_and_marks_it(tmp_path, main_with):
    # 照 build_fixture 建数据，再在 workflow 库里放一个已确认的 leaf_spad，并加一条 leaf_spad 的人工测量
    ...
    rows = read_csv(out / "variables.csv")
    assert {r["variable_id"]: r["local"] for r in rows}["leaf_spad"] == "true"
    props = {p["name"]: p["value"] for p in croissant(out)["additionalProperty"]}
    assert props["local_variable_ids"] == ["leaf_spad"]
    assert props["current_catalog_digest"] != packaged_catalog().digest

def test_an_old_database_exports_with_no_local_entries(tmp_path, main_with):   # Review Focus 4
    # 没有 catalog_proposals 表的 workflow 库：导出成功，local_variable_ids == []，
    # 导出后 workflow 库里仍没有 catalog_proposals 表
```

（布尔列和属性键的实际写法——`"true"` 还是 `True`、`additionalProperty` 的键名——以现有 `mapped` 列和 `_properties` 为准。）

- [ ] **Step 2: 跑测试，确认失败**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/dataset/test_dataset_local_entries.py -q`
Expected: FAIL（`ExportRefused` 或缺 `local` 列）

- [ ] **Step 3: 实现**；重新生成 golden，检查 diff 只有新列和两个新属性

Run: `PYTHONPATH=src ../../../.venv/bin/python tests/dataset_support.py && git diff --stat tests/dataset/golden`
Expected: 只有 `variables.csv`（多一列 `local`，全为 false）和 `croissant.json`（多两个属性和一个字段）改变

- [ ] **Step 4: 更新训练导出 wiki 中英文：`local` 列、两个新属性**

- [ ] **Step 5: 跑测试，确认通过**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/dataset tests/docs -q`
Expected: PASS

- [ ] **Step 6: 提交**

```bash
git add src/growbridge/dataset tests/dataset docs/wiki
git commit -m "feat: the training export uses the merged catalog and marks local variables"
```

---

### Task 8: `growbridge catalog fold`

**Files:**
- Create: `src/growbridge/vocab/fold.py`
- Modify: `src/growbridge/cli.py`（`build_parser` 加 `catalog fold`，`main` 分派）
- Modify: `docs/wiki/en/CLI-Reference.md`、`docs/wiki/zh-CN/CLI-Reference.md`（子命令表、参数、计数）
- Modify: `docs/wiki/en/Variable-Catalog.md`、`docs/wiki/zh-CN/Variable-Catalog.md`（本地条目、确认即生效、冲突、并入、导出的 `local` 列）
- Test: `tests/vocab/test_catalog_fold.py`

**Interfaces:**
- Consumes: 任务 1 `merged_catalog`/`CatalogConflict`/`load_catalog`；任务 3 `read_confirmed_entries`。
- Produces:
  - `fold.FoldResult`（`@dataclass(frozen=True)`）：`toml_text: str`、`lock: dict[str, Any]`、`folded: tuple[str, ...]`、`skipped: tuple[CatalogConflict, ...]`。
  - `fold.fold_entries(toml_text: str, lock: Mapping[str, Any], entries: Sequence[Variable]) -> FoldResult`：纯函数。已在那份目录里、定义相同的 → 不算并入也不算跳过；同 ID 或别名、定义不同 → `skipped`；其余按顺序追加（字段顺序同现有条目：`id, kind, label_en, label_zh, quantity, unit, method, min, max, refs = []`；`None` 的 `min`/`max` 不写；字符串用 `json.dumps(..., ensure_ascii=False)` 写成 TOML 基本字符串），`version` 加 1，锁文件加 `versions[str(新版本)] = sha256(新文本)` 和每个新条目的 `entries[id] = defining_digest()`。没有可并入的就原样返回。写完用 `load_catalog` 和 `lock_problems` 自检，不过就抛 `CatalogError`。
  - `fold.lock_problems(catalog: Catalog, lock: Mapping[str, Any]) -> tuple[str, ...]`：`test_vocab_lock.py` 前两条断言的同一规则（版本摘要对得上、版本摘要不重复、每个条目的定义摘要对得上、锁里的条目没被删）。
  - CLI：`growbridge catalog fold --vocab-dir PATH`。用 `read_confirmed_entries(Database(private_dir(settings.data_dir) / "workflow.sqlite3"))`（不迁移），读写 `PATH/catalog.toml` 和 `PATH/catalog.lock.json`；`folded` 为空不写文件。输出每个并入和跳过的 ID，最后一行（英文）：`Do not change the defining fields (id, kind, quantity, unit, method, min, max) of a folded entry before committing; labels and refs may change.` 有跳过时退出码 1，否则 0。

- [ ] **Step 1: 写失败的测试** `tests/vocab/test_catalog_fold.py`

```python
def test_folded_files_pass_the_catalog_and_lock_rules():
    result = fold_entries(packaged_text(), LOCK, (SPAD,))
    catalog = load_catalog(result.toml_text)
    assert catalog.version == packaged_catalog().version + 1 and catalog.get("leaf_spad") == SPAD
    assert lock_problems(catalog, result.lock) == () and result.folded == ("leaf_spad",)

def test_the_packaged_files_have_no_lock_problems():
    assert lock_problems(packaged_catalog(), LOCK) == ()

def test_a_conflicting_entry_is_skipped_and_the_rest_folded():
    other = packaged_catalog().get("canopy_area_growth").model_copy(update={"method": "x"})
    result = fold_entries(packaged_text(), LOCK, (other, SPAD))
    assert result.folded == ("leaf_spad",) and [c.variable_id for c in result.skipped] == ["canopy_area_growth"]

def test_an_entry_already_released_is_neither_folded_nor_skipped():
    result = fold_entries(packaged_text(), LOCK, (packaged_catalog().get("canopy_area_growth"),))
    assert result.folded == () and result.skipped == () and result.toml_text == packaged_text()

def test_the_cli_writes_both_files(tmp_path, main_with): ...       # 已确认条目在 workflow 库里；vocab 目录是复制的
def test_the_cli_writes_nothing_when_all_are_skipped(tmp_path, main_with): ...
```

（`LOCK = json.loads(Path(growbridge.vocab.__file__).with_name("catalog.lock.json").read_text())`；`main_with` 照 `tests/dataset/test_dataset_command.py:396` 的做法。）

- [ ] **Step 2: 跑测试，确认失败**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/vocab/test_catalog_fold.py -q`
Expected: FAIL（`ModuleNotFoundError: growbridge.vocab.fold`）

- [ ] **Step 3: 实现 `fold.py` 和 CLI**

- [ ] **Step 4: 更新 CLI-Reference（子命令 `catalog fold`、参数 `--vocab-dir`、计数）和 Variable-Catalog 中英文**

- [ ] **Step 5: 跑测试，确认通过**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/vocab tests/docs -q`
Expected: PASS

- [ ] **Step 6: 提交**

```bash
git add src/growbridge/vocab/fold.py src/growbridge/cli.py docs/wiki tests/vocab/test_catalog_fold.py
git commit -m "feat: growbridge catalog fold writes confirmed local entries into catalog.toml and its lock"
```

---

### Task 9: 页面

**Files:**
- Create: `src/growbridge/web/workbench/pages/catalog-entry.js`（共用：条目摘要、提议表单、提议状态和按钮）
- Create: `src/growbridge/web/workbench/pages/catalog.js`（`#/catalog`）
- Create: `src/growbridge/web/workbench/i18n/vocab.en.js`、`vocab.zh.js`（并进 `en.js`、`zh.js`，同 `guide.*.js` 的做法）
- Modify: `src/growbridge/web/workbench/pages/guide-sheet.js:73-101`（测量缺口的条目和按钮、处理缺口的说明）
- Modify: `src/growbridge/web/workbench/router.js`（`PAGES` 加 `"catalog"`）、`ui/layout.js`（`NAV`、`ICONS`）
- Modify: `src/growbridge/web/workbench/pages/inbox.js`（`KIND_ORDER`、`inboxTarget` → `#/catalog`、`DESCRIBERS.catalog_proposal`）、`i18n/codes.{en,zh}.js`（`inbox.kind.catalog_proposal`）
- Modify: `tests/web/shell.test.mjs:181`（`DESCRIBERS` 键加 `catalog_proposal`）、`tests/web/support/render-page.mjs`（`ROUTES` 加 `GET /catalog`）
- Create: `tests/web/fixtures/catalog-page.json`、`tests/web/catalog-page.test.mjs`
- Modify: `tests/web/guide-sheet.test.mjs`
- Modify: `docs/wiki/en/Guided-Setup.md`、`docs/wiki/zh-CN/Guided-Setup.md`

**Interfaces:**
- Consumes: 任务 5 的路由和 `proposal_view`（含 `GET /catalog` 的 `quantities`）；任务 6 的 `block.entries`、`block.entries_dropped`、`sheet.proposals`。
- Produces（`catalog-entry.js`）：
  - `entrySummary(ctx, entry) -> Node`：ID、中英文名、物理量、单位、范围、方法。
  - `entryForm(ctx, { initial, quantities, onSubmit }) -> Node`：字段同 `ENTRY_FIELDS`（`kind` 不显示，固定 `manual`）；物理量是下拉；提交前整条预览；服务器 `catalog_proposal_invalid` 的 `problems` 按 `field` 显示在对应字段下。
  - `proposalStatus(ctx, proposal, { onChange }) -> Node`：状态标签（待确认、已生效、已发布、冲突、已驳回、已撤回）；`can_review` 时"确认""驳回"（`ctx.api.post(…/review, …, { action })`，`reauth_required` 由 `api.js` 现有流程处理），"确认"旁边写"确认后定义不能再改" / "Once confirmed, the definition can never change"；`can_withdraw` 时"撤回"。按钮在请求进行中不可点。

引导页：
- 测量块有 `gap`：在 `guide.sheet.gap` 那行下面列出 `block.entries`（每个 `entrySummary` + "提议"），`entries_dropped` 一行说明丢了几个；"自己填一个"打开空表单。提议时带 `from_draft: true`（从草稿条目来的）、`guide_session_id`、`draft_id`。物理量下拉的选项取 `GET /catalog` 的 `quantities`，打开表单时才取。
- 这个会话的 `sheet.proposals` 按 ID 显示 `proposalStatus`；有 `confirmed` 或 `released` 的，测量块显示"重新起草测量"（现有重新起草）和"自己选"（现有 `onEdit`）。
- 处理块有 `gap`：多一行 `guide.sheet.factor_wait`："新的处理因子要等'人工施加的处理'上线后才能提议" / "New treatment factors can be proposed once manually applied treatments are available"，没有按钮。

目录页：待确认的在前；每条 `entrySummary` + `proposalStatus` + 提议人、是否 AI 起草、确认人和时间；有 `guide_session_id` 才显示会话链接；"自己填一个"；随包条目只读列在下面。

- [ ] **Step 1: 写失败的测试**

```js
// tests/web/guide-sheet.test.mjs
test("a measures gap lists drafted entries with a propose button", async () => { ... });
test("proposing a drafted entry posts it with from_draft and the session", async () => {
  // 点"提议"→ 表单预填 → 提交；api.calls 里有 POST /catalog/proposals，body.from_draft === true
});
test("a field problem from the server shows under that field", async () => {
  // answers["/catalog/proposals"] 抛 catalog_proposal_invalid，problems [{field:"unit",code:"unit_alias",...}]
});
test("a treatments gap explains that factors must wait", async () => { ... });
test("a confirmed proposal offers redraft and pick", async () => { ... });

// tests/web/catalog-page.test.mjs
test("pending proposals come first and only can_review shows confirm", async () => { ... });
test("withdraw shows only when can_withdraw", async () => { ... });
test("the session link shows only when guide_session_id is given", async () => { ... });
```

- [ ] **Step 2: 跑测试，确认失败**

Run: `node --test tests/web/`
Expected: FAIL（新测试）

- [ ] **Step 3: 实现** 三个页面文件、路由、导航、收件箱、i18n（中英文键一一对应）

- [ ] **Step 4: 更新 Guided-Setup 中英文：缺口处的提议和确认、目录页**

- [ ] **Step 5: 跑测试，确认通过**

Run: `node --test tests/web/ && PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/docs tests/workbench -q`
Expected: PASS（含 `i18n.test.mjs`、`shell.test.mjs`、`catalog.test.mjs`）

- [ ] **Step 6: 提交**

```bash
git add src/growbridge/web tests/web docs/wiki
git commit -m "feat: propose, confirm and follow catalog entries from the guide and the catalog page"
```

---

### Task 10: 全量验证

- [ ] **Step 1: lint**

Run: `../../../.venv/bin/ruff check --no-cache src tests scripts && ../../../.venv/bin/ruff format --no-cache --check src tests scripts`
Expected: 无问题

- [ ] **Step 2: 全量 pytest（本地）**

Run: `PYTHONPATH=src ../../../.venv/bin/python -m pytest -q`
Expected: 全过（约 3 分钟）

- [ ] **Step 3: Python 3.11（CI 的最低版本）**

Run: `uv run --isolated --no-project --python 3.11 --with pytest --with pytest-asyncio --with-editable . python -m pytest -q`
Expected: 全过

- [ ] **Step 4: 页面测试**

Run: `node --test tests/web/`
Expected: 全过

- [ ] **Step 5: 对照设计逐条核对**：§2 每条反目标都有测试或理由；§5.10 的路由都在；wiki 中英文都改了。有遗漏就补一个提交。
