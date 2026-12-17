# Design Rulebook Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A fixed, versioned, source-cited design rulebook that the planner reads on every task, that tags design and run-sheet findings with rule ids, that records which rulebook version checked each saved protocol and run sheet, and that the console shows to the people who write protocols and review run sheets.

**Architecture:** A packaged `planning/rulebook.toml` (append-only, pinned by `rulebook.lock.json`, loaded like `vocab/catalog.toml`) feeds three consumers: the planner's task context, a `with_rules` pass that tags findings where they become JSON, and an append-only `design_checks` record written by the workflow service at protocol save, run-sheet submission and approval. The console gets a read-only rulebook page and shows rule ids, texts and review checklists next to findings. A manual script measures how much the planner's run sheets differ across runs, before and after.

**Tech Stack:** Python 3.11+ standard library (`tomllib`, `hashlib`, SQLite through the project's `Database`), pydantic models already in the project, FastAPI routes under `/wb`, vanilla ES modules for the console, `node:test` for console tests.

**Spec:** `docs/superpowers/specs/2026-11-19-design-rulebook-design.md` (Chinese; §N below refers to it). Candidate sources and the researcher's decisions: `docs/superpowers/notes/2026-11-19-design-guideline-candidates.md`.

## Global Constraints

- New rule checks are hints only. `with_rules` adds rule ids and never changes `blocking`; no existing finding changes level (spec §7, §15).
- The safety layer is untouched: protection rules, pump interlock, the control service's write gate and alerts keep their decisions (spec §2).
- The model sees `text_en` only; `text_zh` is for the console (spec §6, §15). Only the planner role gets the rulebook in its context.
- No source text is copied into the repository (it is public). Rule texts are paraphrases; sources carry citation and locator only (spec §2).
- Only rules the researcher confirmed enter `rulebook.toml`; allowed source ids are the confirmed candidate rows: `S01 S02 S03 S04 S05 S06 S07 S09 S11 S12` (candidates note, Decisions).
- `rulebook.toml` is append-only: `id`, `layer`, `text_en`, `sources` of a released rule never change; rules and sources are never removed; any change bumps `version` (spec §5.2).
- Database: new tables go in a new migration namespace `design_checks` on the workflow database; existing steps are never edited (spec §3).
- Files ≤ 800 lines, functions ≤ 30 lines, nesting ≤ 3, ≤ 3 branches per function. `workflow/service.py` (863) and `workflow/store.py` (816) are already over: add at most 8 lines to `service.py` and none to `store.py`; new logic goes in new modules.
- Every console text exists in `en.js` and `zh.js`. Finding codes (snake_case) stay inside `techDetails`; rule ids like `R-001` may be visible (the leak patterns do not match them).
- Before every commit: `PYTHONPATH=src .venv/bin/python -m pytest -q -p no:cacheprovider <paths>`, `node --test tests/web/*.test.mjs`, `.venv/bin/ruff check src tests scripts`, `.venv/bin/ruff format --check src tests scripts`.
- Running the consistency script against a real model makes paid model calls: never run it without an explicit go-ahead.

## Review Focus

- Re-saving an existing protocol version (the idempotent path) must not write a second check record, and the save answer must carry the first check. Pinned in Task 4 and Task 5.
- A finding without a `rules` key (older fixtures, older API answers) must render exactly as before. Pinned in Task 8.
- A finding with a variant (`missing_control.undefined`) must get the rules whose `checked_by` names its group `missing_control`. Pinned in Task 3.
- A replaced rule (`replaced_by` set) must never reach the planner context, a review checklist or a finding's `rules`. Pinned in Tasks 3, 6 and 8.
- When `/wb/rulebook` fails or the rulebook is empty (the placeholder), the rulebook, stage and project pages must render a note, not an error. Pinned in Tasks 7, 8 and 9.

---

### Task 0: Worktree and the design documents

**Files:**
- Create worktree: a worktree under `.claude/worktrees/`, branch `feat/design-rulebook` from `main`
- Move in: `docs/superpowers/specs/2026-11-19-design-rulebook-design.md`, `docs/superpowers/notes/2026-11-19-design-guideline-candidates.md`, this plan

- [ ] **Step 1:** From the main checkout: `git worktree add .claude/worktrees/design-rulebook -b feat/design-rulebook main`.
- [ ] **Step 2:** In the worktree: `python3 -m venv .venv && .venv/bin/python -m pip install -c constraints-tested.txt -e '.[dev,agents]'`.
- [ ] **Step 3:** Copy the three untracked documents from the main checkout into the same paths in the worktree; `cmp` each pair; then delete the copies in the main checkout (they are untracked there).
- [ ] **Step 4:** Run `PYTHONPATH=src .venv/bin/python -m pytest -q -p no:cacheprovider` and `node --test tests/web/*.test.mjs`. Expected: all pass (baseline).
- [ ] **Step 5: Commit**

```bash
git add docs/superpowers/specs/2026-11-19-design-rulebook-design.md docs/superpowers/notes/2026-11-19-design-guideline-candidates.md docs/superpowers/plans/2026-11-19-design-rulebook.md
git commit -m "docs: design rulebook spec, guideline candidates and plan"
```

---

### Task 1: Planner consistency script

**Files:**
- Create: `scripts/eval_planner_consistency.py`
- Test: `tests/test_eval_planner_consistency_script.py`

**Interfaces:**
- Consumes: `build_runtime` (`growbridge.runtime`), `Settings`, `RoleModel` (`growbridge.config`), `make_protocol`, `make_safety` (`growbridge.sim.fixtures`), `FakeClock` (`growbridge.sim.clock`), `SimulatedTransport` (`growbridge.sim.device`), `ResearchTask`, `Budget` (`growbridge.archive.models`), `new_id` (`growbridge.archive.ids`), `AnthropicClient` (`growbridge.agents.llm`). Seed like `scripts/dev_workbench.py` `_seed` but stop after `create_round`: the planner files the sheet. Tests load the script with `importlib.util.spec_from_file_location`, as `tests/test_dev_workbench_script.py` does, and script the model with `ScriptedClient`, `tool_reply`, `text_reply` (`growbridge.sim.llm`).
- Produces (module-level, used only by its own test):
  - `async def draft_once(client_for: Callable[[str, str], ModelClient], role: RoleModel, run: int) -> RunSheet | None` — a fresh `tempfile.TemporaryDirectory()` data dir per run; `client_for(project_id, round_id)` returns the client after seeding; `runtime.budget.set(project_id, Budget(max_calls=role.max_calls, max_cost=5.0))`; one planner task with `trigger_event_id=f"eval-{run}"` and `input_refs=(f"round:{round_id}",)`; `await runtime.dispatcher(client).run_task(task.id)`; returns the round's saved run sheet (via `workflow.store.stages_of_round` and `workflow.store.run_sheet`) or `None`; always `await runtime.stop()`.
  - `def sheet_fields(sheet: RunSheet) -> dict[str, object]` — keys exactly: `timed_actions` (sorted `(channel, at, level)`), `channels` (sorted `(channel, ownership)`), `duration_seconds`, `sampling` (`(interval_seconds, max_gap_seconds)`), `manual_tasks` (sorted `(kind, at)`), `feedback_rules` (count), `care_rules` (count), `end_actions` (sorted `(channel, level)`).
  - `def compare(sheets: Sequence[RunSheet | None]) -> dict` → `{"runs": int, "drafted": int, "fields": {name: {"distinct": int, "spread": float | None}}}`; `spread` is max − min for numeric fields, else `None`.
  - `def settings_of(role: RoleModel) -> dict` → `{"model", "effort", "max_tokens", "max_calls"}`.
  - `def compare_reports(before: dict, after: dict) -> dict` → per field `{"before": distinct, "after": distinct}`; raises `ValueError("settings differ")` when `before["settings"] != after["settings"]`.
  - `def summary_zh(report: dict) -> str`.
  - `def main() -> int` — args `--runs N` (default 5), `--roles FILE.toml` (planner table as in `dev_workbench.load_roles`), `--out FILE.json`, `--yes`, `--compare BEFORE.json AFTER.json`. Without `--yes` it prints `runs × max_calls` as the most model calls it may make and exits 0 without calling a model. Output JSON: `{"settings": settings_of(role), "report": compare(...), "sheets": [sheet_fields(s) or null]}`.

- [ ] **Step 1: Write the failing tests**

```python
def test_identical_sheets_have_one_distinct_value_per_field(script):
    report = script.compare([make_run_sheet(), make_run_sheet()])
    assert report["runs"] == 2 and report["drafted"] == 2
    assert all(field["distinct"] == 1 for field in report["fields"].values())

def test_differing_durations_report_their_spread(script):
    report = script.compare([make_run_sheet(duration_seconds=600), make_run_sheet(duration_seconds=900), None])
    assert report["drafted"] == 2
    assert report["fields"]["duration_seconds"] == {"distinct": 2, "spread": 300.0}

def test_reports_with_different_settings_are_not_compared(script):
    with pytest.raises(ValueError, match="settings differ"):
        script.compare_reports({"settings": {"model": "a"}, "report": {}}, {"settings": {"model": "b"}, "report": {}})

async def test_one_scripted_planner_run_returns_the_sheet_it_saved(script):
    # client_for(project_id, round_id) returns a ScriptedClient that calls save_plan_draft with a sheet
    # for that project and round (stage_id "stage-eval", light 70 as round 1's treatment, like
    # sim.fixtures.treated_run_sheet), then a text_reply.
    sheet = await script.draft_once(client_for, RoleModel(max_calls=4), run=1)
    assert sheet is not None and sheet.stage_id == "stage-eval"

def test_without_yes_it_only_prints_the_call_estimate(script, capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["eval", "--runs", "3"])
    assert script.main() == 0
    assert "60" in capsys.readouterr().out  # 3 runs × default max_calls 20
```

- [ ] **Step 2:** Run `PYTHONPATH=src .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_eval_planner_consistency_script.py`. Expected: FAIL (script missing).
- [ ] **Step 3:** Implement the script with the interfaces above; the module docstring's first line is the argparse description; growbridge imports go inside functions, as in `scripts/dev_workbench.py`.
- [ ] **Step 4:** Run the same tests. Expected: PASS. Then ruff check and format.
- [ ] **Step 5: Commit** — `git add scripts/eval_planner_consistency.py tests/test_eval_planner_consistency_script.py && git commit -m "feat: script measuring how much planner run sheets differ across runs"`.
- [ ] **Step 6 (manual checkpoint, explicit go-ahead required):** The baseline is run by hand: `.venv/bin/python scripts/eval_planner_consistency.py --runs 5 --yes --out docs/superpowers/notes/2026-11-19-planner-consistency-before.json` (with `ANTHROPIC_API_KEY` set in the shell, plus `--roles` if one is used). When the file exists, commit it with `docs: planner consistency baseline before the rulebook`. Do not start Task 6 without this file or a decision to skip the baseline (Task 6 is when the planner first sees the rulebook).

---

### Task 2: Rulebook loader, placeholder rulebook and lock

**Files:**
- Create: `src/growbridge/planning/rulebook.py`, `src/growbridge/planning/rulebook.toml`, `src/growbridge/planning/rulebook.lock.json`, `tests/rulebook_fixtures.py`
- Modify: `pyproject.toml:31` (add `"planning/*.toml",` after `"vocab/*.toml",`)
- Test: `tests/planning/test_planning_rulebook.py`, `tests/planning/test_planning_rulebook_lock.py`

**Interfaces:**
- Produces (`growbridge.planning.rulebook`):
  - Constants: `RULE_ID = re.compile(r"R-\d{3}")`, `SOURCE_ID = re.compile(r"S\d{2}")`, `TEXT_MAX = 400`, `CITATION_MAX = 500`, `LOCATOR_MAX = 200`, `MODEL_TEXT_MAX = 6000` (sum of `text_en` over current rules).
  - `class RulebookError(ValueError)`
  - `class Locator(Model)`: `source: str`, `locator: str`
  - `class Source(Model)`: `id: str`, `citation: str`, `url: str = ""`, `role: Literal["rules", "lookup"]`
  - `class Rule(Model)`: `id: str`, `layer: Literal["protocol", "run_sheet"]`, `enforcement: Literal["code", "review", "guidance"]`, `text_en: str`, `text_zh: str`, `sources: tuple[Locator, ...]`, `checked_by: tuple[str, ...] = ()`, `replaced_by: str | None = None`; `def defining_digest(self) -> str` = `content_digest` (`growbridge.archive.ids`) of `{"id", "layer", "text_en", "sources"}`.
  - `@dataclass(frozen=True) class Rulebook`: `version: int`, `digest: str` (sha256 of the file text), `sources: tuple[Source, ...]`, `rules: tuple[Rule, ...]`; `def current(self) -> tuple[Rule, ...]` (rules without `replaced_by`, in file order); `def rules_for(self, code: str) -> tuple[str, ...]` (ids of current rules whose `checked_by` contains `code`).
  - `def finding_groups() -> frozenset[str]` — `{key.split(".")[0] for key in CODES["finding"]}` (`growbridge.codes`).
  - `def load_rulebook(text: str) -> Rulebook`, `def packaged_text() -> str`, `@functools.cache def packaged_rulebook() -> Rulebook` (same shape as `vocab/catalog.py:193-228`).
- Produces (`tests/rulebook_fixtures.py`, shared by later tasks): `VALID_TEXT` — TOML with sources S04 and S06 and three rules: R-001 (protocol, code, `checked_by = ["missing_control"]`), R-002 (run_sheet, review), R-003 (run_sheet, guidance); `def replaced(text: str, rule_id: str, by: str) -> str` (adds `replaced_by` to that rule); `BOOK = load_rulebook(VALID_TEXT)`; `REPLACED = load_rulebook(replaced(VALID_TEXT, "R-001", by="R-003"))`.
- Placeholder `rulebook.toml`: a comment pointing at the spec and the rule-drafts note, then `version = 1`, no `[[source]]`, no `[[rule]]`. Lock: `{"versions": {"1": "<sha256 of the file>"}, "rules": {}, "sources": []}`.
- Load checks (spec §5.3), each raising `RulebookError` naming the offending id or field: TOML valid; `version` a positive int; ids match the patterns and are unique; every rule has ≥ 1 source; each `source` exists; each `locator` non-empty and ≤ `LOCATOR_MAX`; `enforcement = "code"` needs non-empty `checked_by`, each entry in `finding_groups()`; `replaced_by` names an existing rule, with no cycle; `text_en` and `text_zh` non-empty and ≤ `TEXT_MAX`; citation ≤ `CITATION_MAX`; total `text_en` of current rules ≤ `MODEL_TEXT_MAX`.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_valid_rulebook_loads():
    book = load_rulebook(VALID_TEXT)
    assert book.version == 1 and [r.id for r in book.rules] == ["R-001", "R-002", "R-003"]
    assert book.digest == hashlib.sha256(VALID_TEXT.encode()).hexdigest()

def test_a_variant_code_is_matched_by_its_group():
    assert BOOK.rules_for("missing_control") == ("R-001",)

def test_a_replaced_rule_leaves_current_and_rules_for():
    assert "R-001" not in [r.id for r in REPLACED.current()] and REPLACED.rules_for("missing_control") == ()

@pytest.mark.parametrize(("edit", "match"), [
    (not_toml, "TOML"), (version_zero, "version"), (duplicate_rule, "R-001"),
    (bad_rule_id, "R-1"), (unknown_source, "S99"), (empty_locator, "locator"),
    (code_without_checked_by, "checked_by"), (unregistered_code, "no_such_code"),
    (unknown_replacement, "replaced_by"), (replacement_cycle, "cycle"),
    (long_text, "text"), (too_much_model_text, "6000"),
])
def test_a_broken_rulebook_is_refused(edit, match):
    with pytest.raises(RulebookError, match=match):
        load_rulebook(edit(VALID_TEXT))

def test_the_packaged_rulebook_loads():
    assert packaged_rulebook().version >= 1
```

Each `edit` is a small local function turning `VALID_TEXT` into the broken case its name says. Lock tests follow `tests/vocab/test_vocab_lock.py`: `test_rulebook_version_is_locked`, `test_defining_fields_never_change` (lock `rules[id] == rule.defining_digest()` for every rule), `test_rules_and_sources_are_never_removed` (lock keys and lock source ids ⊆ those in the file), `test_rulebook_is_package_data` (`"planning/*.toml"` in the pyproject package-data list).

- [ ] **Step 2:** Run `PYTHONPATH=src .venv/bin/python -m pytest -q -p no:cacheprovider tests/planning/test_planning_rulebook.py tests/planning/test_planning_rulebook_lock.py`. Expected: FAIL (module missing).
- [ ] **Step 3:** Implement `rulebook.py`, the placeholder TOML, the lock, the fixtures module and the pyproject line.
- [ ] **Step 4:** Run the same tests. Expected: PASS.
- [ ] **Step 5: Commit** — `git commit -m "feat: append-only design rulebook loader with a lock file"`.

---

### Task 3: Rule ids on findings

**Files:**
- Modify: `src/growbridge/ports.py:137-143` (add `rules: tuple[str, ...] = ()` with a one-line comment: ids of the rulebook rules that ask for this check)
- Create: `src/growbridge/planning/rule_links.py`
- Modify: `src/growbridge/workflow/service.py` constructor (`rulebook: Rulebook | None = None` → `self.rulebook = rulebook or packaged_rulebook()`; 2 lines)
- Modify: `src/growbridge/agents/handlers_common.py:83-92` (`findings_json(findings, book: Rulebook | None = None)` tags with `with_rules`, defaulting to `packaged_rulebook()`; its four callers pass `deps.workflow.rulebook`)
- Modify: `src/growbridge/workbench/rounds.py:185` and `src/growbridge/workbench/api.py:499` (dump `with_rules(findings, workflow.rulebook)`)
- Modify: `tests/workbench/workbench_support.py` (`Bench(..., rulebook=None)` passed on to `WorkflowService`)
- Test: `tests/planning/test_planning_rule_links.py`, `tests/workbench/test_workbench_rule_ids.py`

**Interfaces:**
- Consumes: `Rulebook`, `packaged_rulebook` (Task 2); `BOOK`, `REPLACED`, `VALID_TEXT` (`tests/rulebook_fixtures.py`).
- Produces (`growbridge.planning.rule_links`):
  - `def with_rules(findings: Iterable[Finding], book: Rulebook) -> tuple[Finding, ...]` — each finding copied with `rules=book.rules_for(finding.code)`; `blocking`, `variant`, `params`, `message` unchanged.
  - `def rulebook_context(book: Rulebook) -> dict` → `{"version": int, "rules": [{"id", "layer", "enforcement", "text"}]}` over `book.current()`, `text` = `text_en`.
  - `def rulebook_json(book: Rulebook) -> dict` → `{"version", "sha256", "sources": [{"id", "citation", "url", "role"}], "rules": [{"id", "layer", "enforcement", "text_en", "text_zh", "sources": [{"source", "locator"}], "checked_by": [...], "replaced_by"}]}` over all rules.
  - `WorkflowService.rulebook: Rulebook`.

- [ ] **Step 1: Write the failing tests**

```python
def test_with_rules_adds_ids_and_keeps_blocking():
    tagged = with_rules([block("missing_control", "m", variant="undefined", control="c")], BOOK)
    assert tagged[0].rules == ("R-001",) and tagged[0].blocking is True and tagged[0].variant == "undefined"

def test_a_code_no_rule_names_gets_no_rules():
    assert with_rules([hint("seed_mismatch", "m", variant="differs")], BOOK)[0].rules == ()

def test_a_replaced_rule_tags_nothing():
    assert with_rules([block("missing_control", "m", variant="undefined", control="c")], REPLACED)[0].rules == ()

def test_the_model_context_has_current_english_rules_only():
    context = rulebook_context(REPLACED)
    assert [r["id"] for r in context["rules"]] == ["R-002", "R-003"]
    assert context["rules"][0]["text"] == REPLACED.rules[1].text_en and "text_zh" not in context["rules"][0]

def test_rulebook_json_has_both_texts_sources_and_replaced_rules():
    body = rulebook_json(REPLACED)
    assert {r["id"] for r in body["rules"]} == {"R-001", "R-002", "R-003"}
    assert body["rules"][0]["text_zh"] and body["sources"][0]["citation"]

def test_findings_json_tags_with_the_given_rulebook():
    out = findings_json([block("missing_control", "m", variant="undefined", control="c")], BOOK)
    assert out[0]["rules"] == ["R-001"]
```

```python
def test_review_findings_carry_rule_ids(tmp_path):  # tests/workbench/test_workbench_rule_ids.py
    bench = Bench(tmp_path, rulebook=BOOK)
    # log in, seed a pending stage (bench.seed_round, bench.pending), and set
    # bench.workflow.validate = lambda _sheet: [block("missing_control", "m", variant="undefined", control="c")]
    body = client.get(f"/wb/stages/{stage_id}/run-sheet").json()
    assert body["findings"][0]["rules"] == ["R-001"] and body["blocking"] is True
```

(`block`, `hint` are `growbridge.planning.findings.block` / `hint`.)

- [ ] **Step 2:** Run the two new test files. Expected: FAIL.
- [ ] **Step 3:** Implement as listed under Files.
- [ ] **Step 4:** Run the new tests, then the full Python suite (existing equality checks on findings still pass: an untagged finding dumps `rules: []` on both sides). Expected: PASS.
- [ ] **Step 5: Commit** — `git commit -m "feat: findings carry the ids of the rulebook rules behind them"`.

---

### Task 4: Design-check records

**Files:**
- Create: `src/growbridge/workflow/design_checks.py`
- Modify: `src/growbridge/workflow/service.py` (≤ 6 lines: `self.checks = DesignCheckStore(db)`; one `self.checks.record(make_check(...))` line each in `save_protocol`'s new-version branch, in `submit_run_sheet` inside its transaction after the sheet is stored, and in `approve` inside its transaction)
- Test: `tests/workflow/test_workflow_design_checks.py`

**Interfaces:**
- Consumes: `with_rules` (Task 3), `check_experimental_design` (`growbridge.planning.design`), `Database` (`growbridge.archive.db`).
- Produces (`growbridge.workflow.design_checks`):
  - `NAMESPACE = "design_checks"`; `STEPS = ("CREATE TABLE dc_records(id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL, subject_id TEXT NOT NULL, subject_version INTEGER NOT NULL, subject_digest TEXT NOT NULL, rulebook_version INTEGER NOT NULL, rulebook_sha256 TEXT NOT NULL, findings TEXT NOT NULL, at REAL NOT NULL)", "CREATE UNIQUE INDEX dc_records_once ON dc_records(event, subject_id, subject_version) WHERE event != 'run_sheet_approved'")`
  - `Event = Literal["protocol_saved", "run_sheet_submitted", "run_sheet_approved"]`
  - `class DesignCheck(Model)`: `event: Event`, `subject_id: str`, `subject_version: int`, `subject_digest: str`, `rulebook_version: int`, `rulebook_sha256: str`, `findings: tuple[Finding, ...]`, `at: float`
  - `class DesignCheckStore`: `__init__(self, db: Database) -> None` (runs `db.migrate(NAMESPACE, STEPS)`); `record(self, check: DesignCheck) -> bool` (`INSERT OR IGNORE`; returns whether a row was added); `latest(self, event: Event, subject_id: str, subject_version: int) -> DesignCheck | None`; `count(self, event: Event, subject_id: str) -> int`
  - `def make_check(event: Event, subject: ResearchProtocol | RunSheet, findings: Iterable[Finding], book: Rulebook, at: float) -> DesignCheck` (tags findings with `with_rules`)
  - `def check_json(check: DesignCheck | None) -> dict | None` → `{"event", "rulebook_version", "findings": [finding dumps], "at"}`
  - `WorkflowService.checks: DesignCheckStore`

- [ ] **Step 1: Write the failing tests.** Use the `world` fixture in `tests/workflow/conftest.py` (its service is built with `check_treatments=False`). Below, `flow` is the `WorkflowService` that `world` builds and `PROTOCOL_ID` is `make_protocol().id`.

```python
async def test_saving_a_protocol_records_its_design_check(world):
    await world.design()
    check = flow.checks.latest("protocol_saved", PROTOCOL_ID, 1)
    assert check is not None and check.findings == () and check.rulebook_version == packaged_rulebook().version

async def test_resaving_the_same_protocol_version_records_nothing_new(world):
    await world.design()
    flow.save_protocol(flow.store.protocol(PROTOCOL_ID, 1), world.op)
    assert flow.checks.count("protocol_saved", PROTOCOL_ID) == 1

def test_a_protocol_with_blocking_design_findings_is_saved_and_recorded(world):
    # save make_protocol with no allocation for the control treatment
    assert "missing_control" in [f.code for f in flow.checks.latest("protocol_saved", PROTOCOL_ID, 1).findings]

async def test_submitting_a_run_sheet_records_its_check(world):
    # submit world.sheet(...) → latest("run_sheet_submitted", sheet.id, sheet.version).subject_digest == sheet.digest()

async def test_a_refused_draft_records_nothing(world):
    # flow.validate returns a blocking finding → submit refused → count("run_sheet_submitted", sheet.id) == 0

async def test_each_approval_is_recorded(world):
    # approve; validate turns blocking; revalidate voids; validate restored; approve again
    # → count("run_sheet_approved", sheet.id) == 2

async def test_records_carry_rule_ids(tmp_path, clock, control):
    # a WorkflowService built with rulebook=BOOK; save the protocol without a control allocation
    # → the protocol_saved record's missing_control finding has rules == ("R-001",)
```

- [ ] **Step 2:** Run `tests/workflow/test_workflow_design_checks.py`. Expected: FAIL.
- [ ] **Step 3:** Implement `design_checks.py` and the service lines.
- [ ] **Step 4:** Run the new tests, then the full Python suite (the dataset command still counts only the `workflow` steps). Expected: PASS. Check `wc -l src/growbridge/workflow/service.py` ≤ 871.
- [ ] **Step 5: Commit** — `git commit -m "feat: record which rulebook checked each saved protocol and run sheet"`.

---

### Task 5: Workbench answers and the rulebook route

**Files:**
- Modify: `src/growbridge/workbench/rounds.py:261-264` (the save answer adds `"check": check_json(workflow.checks.latest("protocol_saved", saved.id, saved.version))`)
- Modify: `src/growbridge/workflow/listing.py` (`project_detail(store, project_id, checks: DesignCheckStore | None = None)`: each protocol row adds `"check"`, `None` when `checks` is `None`); its workbench caller at `workbench/reads.py:375` passes `workflow.checks`
- Create: `src/growbridge/workbench/rulebook.py` — `def add_rulebook_routes(router: APIRouter, operator: Dependency, book: Rulebook) -> None` with `GET /rulebook` → `rulebook_json(book)`, written like `workbench/evidence.py` `add_evidence_routes`; mounted in `workbench/api.py` next to `add_evidence_routes`, passing `workflow.rulebook`
- Modify: `tests/workbench/test_workbench_rounds.py:153` (the expected answer gains `"check"`)
- Test: `tests/workbench/test_workbench_rulebook.py`

- [ ] **Step 1: Write the failing tests** (fixtures `bench`, `operator` from `tests/workbench/conftest.py`; `post` from `workbench_support`)

```python
def test_operator_reads_the_rulebook(bench, operator):
    assert set(operator.get("/wb/rulebook").json()) == {"version", "sha256", "sources", "rules"}

def test_the_rulebook_needs_a_signed_in_operator(bench_without_login):
    assert bench_without_login.get("/wb/rulebook").status_code in (401, 403)

def test_the_save_answer_carries_the_design_check(bench, operator):
    answer = post(operator, "/wb/protocols", {"protocol": protocol_without_control_allocation}).json()
    assert answer["check"]["event"] == "protocol_saved"
    assert "missing_control" in [f["code"] for f in answer["check"]["findings"]]

def test_resaving_answers_with_the_first_check(bench, operator):
    # save the same protocol twice → both answers' check["at"] are equal

def test_project_protocol_rows_carry_their_check(bench, operator):
    # GET /wb/projects/{id} → protocols[0]["check"]["findings"] == []
```

(`bench_without_login` stands for whatever unauthenticated client the existing workbench auth tests use; use that same client.)

- [ ] **Step 2:** Run the new file and `tests/workbench/test_workbench_rounds.py`. Expected: FAIL.
- [ ] **Step 3:** Implement as listed under Files.
- [ ] **Step 4:** Run the workbench tests, then the full Python suite. Expected: PASS.
- [ ] **Step 5: Commit** — `git commit -m "feat: workbench serves the rulebook and each protocol's design check"`.

---

### Task 6: The planner reads the rulebook

**Files:**
- Modify: `src/growbridge/agents/context.py:94-117` (`project_context` adds `"rulebook": rulebook_context(workflow.rulebook)` when `task.owner_role == MODEL_DRAFTER`, imported from `growbridge.workflow.service`)
- Modify: `src/growbridge/agents/roles.py:85-112` (append to the PLANNER duties, before `{_COMMON_LIMITS}`, exactly:)

```
- Follow the design rules in context.rulebook. If your draft departs from a rule, say in your
  closing words which rule and why. Mark any design choice that no rule covers as "no rule".
```

- Test: `tests/dispatch/test_dispatch_rulebook_context.py` (fixture `env`, `tests/dispatch/conftest.py`; `make_task` from `tests/dispatch_helpers.py`), one new test in `tests/agents/test_agents_roles.py`

- [ ] **Step 1: Write the failing tests**

```python
def test_a_planner_task_context_carries_the_rulebook(env):
    context = project_context(env.workflow, env.control, "UTC", make_task("planner"))
    assert context["rulebook"]["version"] == env.workflow.rulebook.version

def test_other_roles_get_no_rulebook(env):
    for role in ("researcher", "orchestrator", "auditor"):
        assert "rulebook" not in project_context(env.workflow, env.control, "UTC", make_task(role))

def test_the_planner_context_leaves_replaced_rules_out(env):
    env.workflow.rulebook = REPLACED  # or build Env's service with rulebook=REPLACED
    ids = [r["id"] for r in project_context(env.workflow, env.control, "UTC", make_task("planner"))["rulebook"]["rules"]]
    assert "R-001" not in ids

def test_the_planner_prompt_names_the_rulebook():
    assert "context.rulebook" in PLANNER.system and '"no rule"' in PLANNER.system
```

(Use the attribute names `tests/dispatch_env.py` `Env` actually has for its workflow service and control.)

- [ ] **Step 2:** Run both files. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run them, then `tests/agents tests/dispatch`. Expected: PASS (the prompt checks at `test_agents_roles.py:32` and `:78` still hold).
- [ ] **Step 5: Commit** — `git commit -m "feat: the planner gets the design rulebook in its context"`.

---

### Task 7: Console rulebook page

**Files:**
- Create: `src/growbridge/web/workbench/pages/rulebook.js`, `src/growbridge/web/workbench/ui/rules.js`, `tests/web/fixtures/rulebook.json`, `tests/web/rulebook-page.test.mjs`
- Modify: `router.js:2` and `:18` (add `"rulebook"` to `FLAT` and `PAGES`), `ui/layout.js` (`ICONS.rulebook`, a `NAV` entry `{ page: "rulebook" }` after `evidence`), `i18n/en.js`, `i18n/zh.js`, `tests/web/support/render-page.mjs` `ROUTES` (`[/^\/rulebook$/, () => "rulebook.json"]`), `tests/web/leaks.test.mjs` `PAGES_CHECKED`, `tests/web/fixtures/README.md`

**Interfaces:**
- Consumes: `GET /wb/rulebook` (Task 5; shape of `rulebook_json`).
- Produces (`ui/rules.js`, used by Tasks 8 and 9):
  - `export function ruleIndex(book)` → `Map` id → rule (an empty `Map` for `null`)
  - `export function ruleText(ctx, rule)` → `rule.text_zh` when `ctx.lang === "zh"`, else `rule.text_en`
  - `export function ruleLine(ctx, book, id)` → an `li` with the id in `<strong>`, the text, and a `small` line "citation, locator" per source; an id missing from `book` renders the id alone
  - `export function reviewChecklist(ctx, book, layer)` → a titled (`rulebook.checklist`) `ul` of `ruleLine`s for current rules with `enforcement === "review"` in that `layer`, or `null` when there are none
- `pages/rulebook.js`: `export async function render(ctx)` → `{ element }`: `pageHead(t("nav.rulebook"), t("rulebook.lead"))`, a version line, one `section` per layer (`labelOr(ctx.t, "rulebook.layer", layer)`), each current rule a `ruleLine` plus its enforcement label (`labelOr(ctx.t, "rulebook.enforcement", …)`); replaced rules inside a `<details>` titled `rulebook.replaced`; `checked_by` codes only inside `techDetails`; no rules → `note(t("rulebook.empty"))`; a failed fetch → `note(t("rulebook.unavailable"))`.
- New keys (en / zh): `nav.rulebook` "Design rulebook" / "设计规则手册"; `rulebook.lead` "The rules every design is checked against, each with its source." / "每份设计都要对照的规则，每条都注明出处。"; `rulebook.version` "Version {version}" / "第 {version} 版"; `rulebook.empty` "The rulebook has no rules yet." / "手册里还没有规则。"; `rulebook.unavailable` "The rulebook could not be loaded." / "手册暂时读不到。"; `rulebook.layer.protocol` "Protocol" / "协议"; `rulebook.layer.run_sheet` "Run sheet" / "运行单"; `rulebook.enforcement.code` "Checked by code" / "代码检查"; `rulebook.enforcement.review` "Checked at review" / "审阅时核对"; `rulebook.enforcement.guidance` "Guidance" / "只作指引"; `rulebook.replaced` "Replaced rules" / "已被替代的规则"; `rulebook.checklist` "Check these when you review" / "审阅时请逐条核对".
- Fixture `rulebook.json` (synthetic, documented in `fixtures/README.md`): version 2; sources S04 and S06; rules R-001 (protocol, code, `checked_by: ["missing_control"]`), R-002 (run_sheet, review), R-003 (run_sheet, guidance), R-004 (protocol, review, `replaced_by: "R-001"`), R-005 (protocol, review).

- [ ] **Step 1: Write the failing tests** (`node:test`, looping over `["zh", "en"]`)
  - "the rulebook page lists current rules by layer with their sources": `visibleText` has `R-001`, R-001's text in that language and S04's citation; R-004 appears only in `visibleTextIncludingDetails`.
  - "an empty rulebook shows a note": override `{ "rulebook.json": { version: 1, sha256: "x", sources: [], rules: [] } }` → the `rulebook.empty` text.
  - "a rulebook that cannot be loaded shows a note": override `{ "rulebook.json": null }` → the `rulebook.unavailable` text.
  - Add `{ page: "rulebook", params: {} }` to `PAGES_CHECKED` in `leaks.test.mjs`.
- [ ] **Step 2:** Run `node --test tests/web/*.test.mjs`. Expected: FAIL.
- [ ] **Step 3:** Implement the page, helpers, routing, nav, keys and fixture.
- [ ] **Step 4:** Run `node --check` on the new files and `node --test tests/web/*.test.mjs`. Expected: PASS (key parity, leaks, key-builder scan).
- [ ] **Step 5: Commit** — `git commit -m "feat: console page listing the design rulebook"`.

---

### Task 8: Rules beside run-sheet findings

**Files:**
- Modify: `pages/stage-actions.js:158-179` (`findingsList(ctx, findings, book = null)`: under each group, the union of its items' `rules` (a missing key counts as `[]`) as `ruleLine`s under a `stage.review.rules` label; nothing extra when the union is empty)
- Modify: `pages/stage.js` (`loadAll` also GETs `/rulebook`, a failure gives `null`; `reviewView(ctx, review, book = null)` passes `book` to `findingsList` and inserts `reviewChecklist(ctx, book, "run_sheet")` between the findings and `tech`; the `showResult` signature key at `:207` adds `book?.version`)
- Modify: `i18n/en.js`, `i18n/zh.js` (`stage.review.rules` "Rules behind this" / "依据的规则")
- Test: `tests/web/run-sheet-review.test.mjs`

- [ ] **Step 1: Write the failing tests** (both languages)
  - "a finding's rules show with their text": `reviewView(testCtx({ lang }), review, FIXTURES["rulebook.json"])` where `review` is `run-sheet.json` with its first finding given `rules: ["R-001"]` → `visibleText` has `R-001` and its text.
  - "a finding without a rules key renders as before": `run-sheet.json` unchanged gives the same findings text with and without a book.
  - "the review checklist lists run-sheet review rules only": R-002 present; R-001, R-004 and R-005 absent.
  - "no rulebook means no checklist and no error": `reviewView(ctx, review, null)` renders.
- [ ] **Step 2:** Run `node --test tests/web/*.test.mjs`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the console tests and `node --check`. Expected: PASS.
- [ ] **Step 5: Commit** — `git commit -m "feat: run-sheet review shows the rules behind each finding and a review checklist"`.

---

### Task 9: Design checks on the project page

**Files:**
- Modify: `pages/project.js` (`render` also GETs `/rulebook`, failure → `null`; `protocolsTable(ctx, project, book)` gains a column `col.checks`; the protocols section becomes `section(title, protocolsTable(...), reviewChecklist(ctx, book, "protocol"), protocolEditor(...))`)
- Modify: `i18n/en.js`, `i18n/zh.js`: `col.checks` "Design check" / "设计检查"; `project.protocols.checkSummary` "{n} findings" / "{n} 条结论"; `project.protocols.checkClean` "No findings" / "没有问题"; `project.protocols.noCheck` "Not checked" / "未检查"; `project.protocols.checkVersion` "Rulebook version {version}" / "按手册第 {version} 版检查"
- Modify: `tests/web/fixtures/project.json` (the first protocol row gains a `check` with one `missing_control` finding carrying `rules: ["R-001"]`; another row has `check: null`), `tests/web/fixtures/README.md`
- Test: `tests/web/project-page.test.mjs`

**Interfaces:**
- Consumes: protocol rows' `check` (Task 5: `{event, rulebook_version, findings, at}` or `null`), `findingsList(ctx, findings, book)` (Task 8), `reviewChecklist` (Task 7).
- The check cell: `null` → `project.protocols.noCheck`; no findings → `checkClean`; otherwise `checkSummary` plus a `<details>` holding `checkVersion` and `findingsList(ctx, check.findings, book)`.

- [ ] **Step 1: Write the failing tests** (both languages)
  - "a protocol row shows its design check": the summary is visible; `R-001` and its text are inside the details (`visibleTextIncludingDetails`).
  - "a protocol saved before checks existed says it was not checked".
  - "protocol review rules are listed beside the editor": R-005 present, R-004 (replaced) absent.
  - "the project page renders without a rulebook": override `{ "rulebook.json": null }`.
- [ ] **Step 2:** Run `node --test tests/web/*.test.mjs`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the console tests (leaks included). Expected: PASS.
- [ ] **Step 5: Commit** — `git commit -m "feat: project page shows each protocol's design check and protocol review rules"`.

---

### Task 10: First rule drafts (researcher gate, no code)

**Files:**
- Create: `docs/superpowers/notes/2026-11-19-design-rule-drafts.md`

- [ ] **Step 1:** Read the full texts that are free to read (candidate rows 4, 6, 7, 9): the Crop Science page, Porter et al. 2015 on PMC, *Plant Growth Chamber Handbook* chapter 13, the ICCEG 2004 brochure. Ask the researcher before saving any PDF to disk.
- [ ] **Step 2:** Write the drafts note in the format of `2026-11-19-design-guideline-candidates.md`: a How-to-answer section, then one numbered row per draft rule with `id`, `layer`, `enforcement`, `text_en`, `text_zh` (own words, no quotation), `sources` with page or section, and `checked_by` for code rules. Add a table proposing which of the six existing design codes (`unknown_treatment`, `missing_control`, `no_replication`, `unbalanced_block`, `confounded_with_time`, `seed_mismatch`) each rule backs; a code with no readable source stays unmapped until rows 1, 3, 5 and 11 are read.
- [ ] **Step 3:** Hand the note to the researcher and wait for row-by-row answers. Record them in a dated Decisions section.
- [ ] **Step 4: Commit** — `git commit -m "docs: first design rule drafts and the researcher's decisions"`.

---

### Task 11: Rulebook version 2 with the confirmed rules

**Files:**
- Modify: `src/growbridge/planning/rulebook.toml` (`version = 2`; a `[[source]]` for every source a confirmed rule cites, citation copied from the candidates note; the confirmed `[[rule]]`s in the drafts note's order)
- Modify: `src/growbridge/planning/rulebook.lock.json` (version 2 digest, each rule's `defining_digest`, the source ids)
- Test: `tests/planning/test_planning_rulebook_tripwires.py`

- [ ] **Step 1: Write the failing tests**

```python
CONFIRMED_SOURCES = {"S01", "S02", "S03", "S04", "S05", "S06", "S07", "S09", "S11", "S12"}
MAPPED_DESIGN_CODES = {...}  # exactly the codes the researcher confirmed in the drafts note

def test_every_source_is_a_confirmed_candidate():
    assert {s.id for s in packaged_rulebook().sources} <= CONFIRMED_SOURCES

def test_every_cited_source_is_listed():
    book = packaged_rulebook()
    assert {loc.source for r in book.rules for loc in r.sources} <= {s.id for s in book.sources}

def test_each_mapped_design_code_has_a_current_rule():
    book = packaged_rulebook()
    assert book.rules and all(book.rules_for(code) for code in MAPPED_DESIGN_CODES)
```

- [ ] **Step 2:** Run them. Expected: FAIL (the placeholder has no rules).
- [ ] **Step 3:** Write the TOML and the lock.
- [ ] **Step 4:** Run the full Python suite and the console tests. Expected: PASS.
- [ ] **Step 5: Commit** — `git commit -m "feat: rulebook version 2 with the rules the researcher confirmed"`.
- [ ] **Step 6 (manual checkpoint, explicit go-ahead required):** Run by hand `--runs 5 --yes --out docs/superpowers/notes/2026-11-19-planner-consistency-after.json` with the same settings as the baseline, then `--compare` the two files. Commit both JSON files and a short Chinese summary in `docs/superpowers/notes/2026-11-19-planner-consistency.md` with `docs: planner consistency before and after the rulebook`.

---

## Calls made while planning

- The placeholder rulebook ships as version 1 with no rules, so the loader, records and console can be built and tested before any rule is confirmed; the first confirmed rules are version 2 (spec §12 called the first content "第 1 版").
- Findings are tagged where they become JSON (`findings_json`, `review_json`, the draft route) and in check records, instead of at every service return point; that covers every place a person or model sees a finding, with fewer edits.
- Check records use their own migration namespace on the workflow database, so `workflow/store.py` and the dataset command's step count stay unchanged.
- The protocol-layer review checklist and the check summaries live in the protocols section of the project page; there is no separate protocol page (spec §8 as corrected).
- The consistency script uses `AnthropicClient` only (no Claude Code backend) and caps each run at `Budget(max_calls=role.max_calls, max_cost=5.0)`.
