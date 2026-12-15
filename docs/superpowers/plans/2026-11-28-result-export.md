# Result Export Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One click on the workbench downloads a zip of a round's (or a whole project's) frozen results: report, analysis runs, protocol, data tables for machines and spreadsheet-safe copies, and a README that explains every file.

**Architecture:** A new package `growbridge/export/` builds the zip from what the daemon already has (archive, workflow store, analysis runner, holdout registry). It reuses `dataset/` for the tables after splitting table building from Croissant validation. Two GET routes in `workbench/export.py` stream the zip, built in a worker thread into a spooled temp file. An `export` state field on the round and project reads drives one shared `exportButton` placed on the project page head, in each row of the project's rounds table, and on the round page head.

**Tech Stack:** Python 3.12, FastAPI, SQLite (`archive.db.Database`), `zipfile` + `tempfile.SpooledTemporaryFile`, pytest; vanilla ES modules with `node --test`.

**Spec:** `docs/superpowers/specs/2026-11-28-result-export-design.md`

## Global Constraints

- Routes: `GET /wb/rounds/{round_id}/export` and `GET /wb/projects/{project_id}/export`, query `lang` ∈ {`en`, `zh`}, default `en`. Response `application/zip` with `Content-Disposition: attachment; filename="..."`.
- File names: round `diagri-<slug>-round-<n>.zip`, project `diagri-<slug>.zip`. `<slug>` = project name lowercased, runs of non-`[a-z0-9]` → `-`, trimmed of `-`, max 40 chars. If the slug comes out empty, use the first 8 chars of the project id.
- Round is exportable iff `round.snapshot_id` is set, `not archive.is_invalid(snapshot_id)`, and, at click time only, `snapshots.verify(archive, snapshot_id)` passes. Round state is not considered: aborted rounds export too.
- Refusals: `state`/`export_not_ready` (`round_id`) for no snapshot, and for a project with no exportable round (`project_id`); `state`/`snapshot_invalidated` (`snapshot_id`, existing); `snapshot_incomplete`/`snapshot_fails_verification` (`snapshot_id`, existing); `state`/`export_holdout_conflict` (`round_id`) when any included snapshot's `withheld_at_export > 0`; `state`/`export_too_large` (`limit_bytes`) when the project zip passes the limit. New reasons are registered in `denial_codes.py` with `.action` texts in `denials.en.js` / `denials.zh.js` and in `tests/web/fixtures/known-codes.json` if that test asks.
- Every other missing part is not a refusal: leave it out and add a line to the round README saying what and why. This covers an unpublished report, a missing or changed report file, no analysis run, a `build_dataset` refusal, missing taxon info for Croissant, outputs over the limit, and runs from before stdout was saved.
- Limits: `Settings.export_max_run_output_bytes = 200_000_000` and `Settings.export_max_bytes = 1_000_000_000`, both `Field(gt=0)`.
- Croissant in the zip: licence `"Not released: internal export from DiAGRI"`, creator = project display name. The CLI `export-dataset` keeps its strict behaviour and its byte-identical golden output.
- Spreadsheet copy: only `Text` columns are neutralised. A value starting with `=`, `+`, `-`, `@`, `\t` or `\r` gets a leading `'`. Each file is prefixed with a UTF-8 BOM (`﻿`), and nothing else changes.
- Never in the zip: snapshot `*.jsonl` and `manifest.json`, evidence cards, conversation, stage history, absolute host paths.
- CSV headers and `croissant.json` are always English. README and `report.md` text follow `lang`.
- Packing runs in `asyncio.to_thread`. The zip is fully written and closed before the response starts. An exception means an error answer, never a 200 with a partial body.
- Code limits for touched code: function ≤ 30 lines, nesting ≤ 3, ≤ 3 branches; files ≤ 800 lines.
- Gate before every commit, from the repo root: `.venv/bin/ruff check src tests scripts && .venv/bin/ruff format --check src tests scripts`; the task's tests pass. Never pipe a gate into `tail`/`head` before `&&`.

## Review Focus

1. **A project with many rounds opens slowly** because the page computes export state by re-hashing snapshots. The project page must only do table lookups. Task 6: `test_project_read_does_not_verify_snapshots` patches `snapshots.verify` to raise and asserts `GET /wb/projects/{id}` still answers 200 with `export.ready` true.
2. **Text cells like `-` or `=SUM(A1)` typed by an operator, and negative numbers.** Text cells get `'`; `Float` columns such as `-3.5` stay as they are. Task 4: `test_text_cells_neutralised_numbers_untouched`.
3. **A non-ASCII project name** (Chinese, Finnish ä/ö) must give a valid ASCII filename. Task 5: `test_filename_falls_back_to_id_for_non_ascii_name` (`"番茄试验"` → `diagri-<id8>-round-1.zip`) and `test_filename_slug` (`"Tomato VPD / Ärjy"` → `tomato-vpd-rjy`).
4. **The export runs while the device loop is busy**: a slow pack must not stall other requests. Task 6: `test_export_runs_off_the_event_loop` asserts the pack function is called through `asyncio.to_thread` (patch it and check the call).
5. **Clicking twice, or a download error.** The button stays disabled while busy and shows the coded error inline afterwards. Task 7: `export-button.test.mjs` "second click while busy sends no second request" and "a 409 shows its reason text".

---

### Task 1: Split dataset table building from Croissant; share input assembly

**Files:**
- Modify: `src/growbridge/dataset/build.py` (`build_dataset`, new `dataset_tables`)
- Modify: `src/growbridge/dataset/command.py` (`_inputs` → public `assemble_inputs`)
- Test: `tests/dataset/test_dataset_tables.py` (new)

**Interfaces:**
- Produces: `DatasetTables` (frozen dataclass: `tables: dict[str, bytes]`, `counts: dict[str, int]`). `dataset_tables(inputs: ExportInputs) -> DatasetTables`: no licence, creator or taxon checks. `build_dataset(inputs)` keeps its behaviour and becomes `_refuse_incomplete` + `dataset_tables` + `croissant`.
- Produces: `assemble_inputs(archive: Archive, store: WorkflowStore, holdouts: HoldoutRegistry | None, pseudonym: Pseudonymizer, snapshot_id: str, *, licence: str, creator: str, url: str | None, software_version: str) -> ExportInputs`. With `holdouts=None`: `holdouts=()` and `keep=lambda m: True`. The CLI passes its own `HoldoutRegistry` and key.
- Produces: `croissant_problems(inputs: ExportInputs) -> tuple[str, ...]`, the taxon problems only (empty = Croissant can be built).

- [ ] **Step 1: Write failing tests** in `tests/dataset/test_dataset_tables.py`, using `build_fixture` from `tests/dataset_support.py`:
  - `test_tables_match_build_dataset`: `dataset_tables(inputs).tables == {k: v for k, v in build_dataset(inputs).items() if k != "croissant.json"}`.
  - `test_tables_ignore_missing_licence_and_taxon`: with `dataclasses.replace(inputs, licence="", creator="")` and a protocol whose `crop_taxon` is empty, `dataset_tables` returns 11 tables and `croissant_problems` is non-empty.
  - `test_counts_carry_withheld_at_export`: `dataset_tables(inputs).counts["withheld_at_export"]` equals the value `build_dataset`'s Croissant reports for the fixture.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/dataset/test_dataset_tables.py -q`. Expected: fails with ImportError for `dataset_tables`.
- [ ] **Step 3: Implement** the three names above. `export_dataset` calls `assemble_inputs` with the registry and key it builds today.
- [ ] **Step 4: Run** `.venv/bin/pytest tests/dataset -q`. Expected: all pass, the golden test included (CLI output byte-identical).
- [ ] **Step 5: Gate and commit** `refactor: dataset tables build without Croissant checks; shared input assembly`.

### Task 2: Analysis runs keep stdout and stderr; runs can be read back

**Files:**
- Modify: `src/growbridge/research/analysis.py` (`_finish`, new `run_records`)
- Test: `tests/research/test_analysis_run_files.py` (new)

**Interfaces:**
- Produces: after `_finish`, files `work_root/<run_id>/stdout.txt` and `stderr.txt` (UTF-8, `errors="replace"`, full text as the sandbox returned it). A write failure is logged and does not change the run's result.
- Produces: `AnalysisRunner.run_records(snapshot_id: str) -> tuple[RunRecord, ...]`. `RunRecord` is a `Model` with `id, protocol_id, protocol_version, snapshot_id, script_sha256, started_at, finished_at: float | None, exit_code: int | None, timed_out: bool | None, interrupted: bool, folder: Path`, where `folder = work_root / id`. `script_sha256` resolves the script through `research_script_files`. Add `AnalysisRunner.script_bytes(sha256: str) -> bytes | None`.

- [ ] **Step 1: Write failing tests** with the existing `ScriptedSandbox` pattern from `tests/workbench/workbench_support.py`:
  - `test_finish_writes_stdout_and_stderr`: a sandbox returning stdout `"x" * 10_000` and stderr `"warn"` → both files exist with the full text (10 000 chars, not 4 000).
  - `test_run_records_lists_runs_of_a_snapshot`: one run → one record with `exit_code == 0` and `folder.name == record.id`.
  - `test_unwritable_folder_keeps_the_run`: monkeypatch `Path.write_text` to raise `OSError` → `run()` still returns the `AnalysisRun` and the row is finished.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/research/test_analysis_run_files.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Write the two files in a helper called from `_finish` before the `return`.
- [ ] **Step 4: Run** `.venv/bin/pytest tests/research tests/workbench/test_workbench_analysis.py -q`. Expected: PASS.
- [ ] **Step 5: Gate and commit** `feat: analysis runs keep their full stdout and stderr next to the outputs`.

### Task 3: Export readiness, round snapshot discovery, refusal codes

**Files:**
- Create: `src/growbridge/export/__init__.py`, `src/growbridge/export/readiness.py`
- Modify: `src/growbridge/denial_codes.py`, `src/growbridge/web/workbench/i18n/denials.en.js`, `denials.zh.js`, `tests/web/fixtures/known-codes.json` (only if `test_console_known_codes` asks)
- Test: `tests/export/test_export_readiness.py` (new)

**Interfaces:**
- Produces: `ExportState` (`Model`: `ready: bool`, `reason: str | None`). `export_state(store: WorkflowStore, archive: Archive | None, round_id: str) -> ExportState` does lookups only: no snapshot → `export_not_ready`; invalid → `snapshot_invalidated`; no archive → `archive_not_mounted`.
- Produces: `check_exportable(store, archive, round_id) -> str` returns the snapshot id or raises `Denied` per Global Constraints. This is where `snapshots.verify` runs.
- Produces: `round_snapshots(store, archive, round_id) -> tuple[tuple[int, Snapshot], ...]`, giving `(stage_number, snapshot)` in stage order. For each stage of `store.stages_of_round(round_id)` with a `started_at`, it takes the newest `archive.snapshots(stage.experiment_id)` whose manifest `window[0] == stage.started_at`, with `complete` true, not invalid, and `verify` passing. `round.snapshot_id` is always included under its stage. Skipped ones come back separately as `skipped: tuple[tuple[str, str], ...]` (snapshot id, reason), so the return type is `RoundSnapshots(included, skipped)`.
- Produces: `denials.export_not_ready(round_id=None, project_id=None)`, `denials.export_holdout_conflict(round_id)`, `denials.export_too_large(limit_bytes)`. Add them to `workflow/denials.py` in its existing factory style.

- [ ] **Step 1: Write failing tests** (Bench + `snapshot_of` helpers as in `tests/workbench/test_workbench_analysis.py`):
  - `test_no_snapshot_is_not_ready` → `ExportState(ready=False, reason="export_not_ready")`.
  - `test_snapshot_set_is_ready_without_verifying`: patch `snapshots.verify` to raise → `export_state` still says ready.
  - `test_invalidated_snapshot_is_not_ready` (use `archive.mark_dependents_invalid` on a measurement in the snapshot).
  - `test_check_exportable_refuses_a_changed_file`: overwrite one snapshot file → `Denied` with reason `snapshot_fails_verification`.
  - `test_two_stage_round_collects_both_snapshots`: two stages, each frozen over its own window → two entries numbered 1 and 2.
  - `test_older_freeze_of_same_stage_is_replaced_by_newer`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/export/test_export_readiness.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** readiness and register the three reasons. Add English and Chinese denial texts plus `.action` texts. Example en: `"export_not_ready"` → "This round has no frozen data snapshot yet." / action "Wait until the researcher freezes the stage's data."
- [ ] **Step 4: Run** `.venv/bin/pytest tests/export tests/workbench/test_denial_codes.py tests/workbench/test_console_known_codes.py -q && node --test tests/web/denials.test.mjs tests/web/catalog.test.mjs`. Expected: PASS.
- [ ] **Step 5: Gate and commit** `feat: export readiness and the snapshots a round froze`.

### Task 4: Spreadsheet copy, report Markdown, README texts

**Files:**
- Create: `src/growbridge/export/spreadsheet.py`, `src/growbridge/export/report_md.py`, `src/growbridge/export/readme.py`
- Test: `tests/export/test_export_texts.py` (new)

**Interfaces:**
- Produces: `spreadsheet_copy(file: str, data: bytes) -> bytes`. It uses `dataset.schema.table(file)` for column types, parses with `csv`, and rewrites with the same dialect as `dataset/csvfmt.write_csv`.
- Produces: `report_markdown(report: dict, *, label: str, sha256: str, round_name: str, lang: str) -> str`. Sections in this order: title, label, conclusion, estimate (effect, p, blocks, or "not estimable"), reasons, limitations (all of them), unresolved, next round, and finally the digest. A missing field reads "not stated" / "未说明".
- Produces: `round_readme(info: RoundInfo, lang: str) -> str` and `project_readme(info: ProjectInfo, lang: str) -> str`. `RoundInfo` (dataclass) holds `project_name, round_name, round_state, snapshots: list[(stage_no, snapshot_id, coverage)], label: str | None, files: list[(path, purpose)], missing: list[str], cited_elsewhere: list[(snapshot_id, round_name)]`. `ProjectInfo` holds `project_name, exported_at, exported_by` (the actor id through the same `Pseudonymizer` as the tables), rounds: list[(round_name, state, label)], skipped: list[(round_name, reason_text)]`. The column dictionary comes from `dataset.schema.TABLES` (name, type, description), one Markdown table per CSV.
- Produces: `missing_text(reason: str, lang: str, **params) -> str` with keys `report_unpublished`, `report_unreadable`, `no_analysis_run`, `dataset_refused` (`detail`), `croissant_skipped` (`detail`), `outputs_over_limit` (`limit_mb`), `output_not_saved`, `snapshot_skipped` (`snapshot_id`, `reason`), and the reasons of `ExportState`. All keys exist in en and zh.

- [ ] **Step 1: Write failing tests:**
  - `test_text_cells_neutralised_numbers_untouched`: a `measurements.csv` row with `plant_id="=1+1"`, `batch="-b"`, `value=-3.5` → `'=1+1`, `'-b`, `-3.5`; output starts with `b"\xef\xbb\xbf"`.
  - `test_spreadsheet_copy_keeps_row_count_and_header`.
  - `test_report_markdown_has_all_sections_in_order` (en) and `test_report_markdown_zh_says_not_stated` for a missing conclusion.
  - `test_round_readme_lists_missing_and_columns`: every `TABLES` file name appears; each `missing` line appears.
  - `test_every_missing_reason_has_both_languages`: loop over the key set.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/export/test_export_texts.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the three modules. Text lives in two dicts, `TEXT = {"en": {...}, "zh": {...}}`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Gate and commit** `feat: spreadsheet-safe copies, report Markdown and README texts for exports`.

### Task 5: The bundle — round and project zips

**Files:**
- Create: `src/growbridge/export/bundle.py` (collects entries for one round), `src/growbridge/export/service.py` (`ExportService`: zips, limits, filenames)
- Modify: `src/growbridge/config.py` (two `Settings` fields)
- Test: `tests/export/test_export_bundle.py` (new)

**Interfaces:**
- Consumes: Tasks 1–4. Uses `workbench/rounds.py` `_report_artifact`/`_report_path`; catch `Denied` → `report_unreadable`. Add public aliases `report_artifact`/`report_path` if importing the private names is awkward.
- Produces: `round_entries(src: ExportSources, round_id: str, lang: str, prefix: str) -> RoundEntries`. `RoundEntries` holds `entries: list[tuple[str, bytes | Path]]` (zip path → bytes or file on disk) and `withheld: int`. `ExportSources` (dataclass) holds `workflow, archive, runner: AnalysisRunner | None, holdout: HoldoutRegistry | None, pseudonym: Pseudonymizer, software_version: str, max_run_output_bytes: int`. Layout exactly as spec §4.4: `README.md`, `report/report.md`, `report/report.json`, `analysis/<run_id>/{run.json,script.py,stdout.txt,stderr.txt,outputs/…}`, `protocol.json`, `data/stage-<k>-<snap8>/…`, `spreadsheet/stage-<k>-<snap8>/…`. `run.json` = `RunRecord` minus `folder`. Cited snapshots from other rounds come from the report body's snapshot list when present; list them in the README only.
- Produces: `ExportService(sources: ExportSources, max_bytes: int)` with `round_zip(round_id: str, lang: str) -> ZipResult` and `project_zip(project_id: str, lang: str, actor_id: str) -> ZipResult`. `ZipResult` holds `filename: str` and `file: SpooledTemporaryFile` (rewound to 0) and `size: int`. `slug(name: str, ident: str) -> str` is public for tests.
- Rules: `withheld > 0` for any included snapshot → `export_holdout_conflict` (round); in a project it skips that round with the reason. Project: rounds that fail `check_exportable` are skipped with their reason; zero included → `export_not_ready`; size > `max_bytes` while writing → `export_too_large`. Pseudonym key: `load_or_create_key(settings.data_dir / "export" / "pseudonym.key")`, the same file the CLI uses.
- `Settings`: `export_max_run_output_bytes: int = Field(default=200_000_000, gt=0)`, `export_max_bytes: int = Field(default=1_000_000_000, gt=0)`.

- [ ] **Step 1: Write failing tests.** Fixture: Bench round with a frozen snapshot (`snapshot_of` with measurements), a published report (copy `_published` from `tests/workbench/test_workbench_rounds.py` into a shared helper `tests/export/export_support.py`), the protocol from `make_protocol`, and a ScriptedSandbox run. Tests:
  - `test_round_zip_layout`: `zipfile.ZipFile(result.file).namelist()` contains `README.md`, `report/report.md`, `report/report.json`, `protocol.json`, 11 CSVs under `data/stage-1-…/`, the same 11 under `spreadsheet/stage-1-…/`, `analysis/<run>/run.json`, `script.py`, `stdout.txt`; and no name ends with `.jsonl` or `manifest.json`.
  - `test_report_json_digest_matches_archive`: sha256 of the `report/report.json` bytes == `artifact.sha256`.
  - `test_data_tables_equal_cli_tables`: the `data/` CSV bytes == `dataset_tables(assemble_inputs(...)).tables` for the same snapshot.
  - `test_changed_report_file_is_left_out_with_a_note`: zip has no `report/`; README contains the `report_unreadable` text; no exception.
  - `test_unpublished_report_and_no_run`: no `report/`, no `analysis/`, README notes both.
  - `test_old_run_without_stdout_notes_it`: delete `stdout.txt` → README has `output_not_saved`.
  - `test_outputs_over_limit_are_left_out`: `max_run_output_bytes=10` with an 11-byte output.
  - `test_missing_taxon_skips_croissant_only`.
  - `test_holdout_conflict_refuses_round`: register a holdout via `HoldoutRegistry.db` insert that bypasses `register`'s check, covering a snapshot measurement → `Denied` with reason `export_holdout_conflict`.
  - `test_project_zip_skips_unready_rounds`: two rounds, one without a snapshot → `round-1/` present, `round-2/` absent, project README names round 2 and the reason.
  - `test_project_with_no_ready_round_is_refused` (`export_not_ready`).
  - `test_project_over_limit_is_refused`: `max_bytes=1_000` → `export_too_large`.
  - `test_filename_slug`, `test_filename_falls_back_to_id_for_non_ascii_name` (Review Focus 3).
  - `test_failure_mid_pack_raises_and_closes_file`: patch `spreadsheet_copy` to raise → the exception propagates.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/export/test_export_bundle.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Write with `zipfile.ZipFile(spooled, "w", ZIP_DEFLATED)`, adding `Path` entries via `write()`, and track running size for the limit. Spool threshold 32 MB.
- [ ] **Step 4: Run** `.venv/bin/pytest tests/export -q`. Expected: PASS.
- [ ] **Step 5: Gate and commit** `feat: build round and project result zips`.

### Task 6: Routes, read rules, export state on the round and project reads

**Files:**
- Create: `src/growbridge/workbench/export.py` (`add_export_routes`)
- Modify: `src/growbridge/workbench/api.py` (build `ExportService` inside `Workbench.__init__` when `archive` is set; mount routes), `src/growbridge/workbench/rounds.py` (`read_round` adds `"export"`), `src/growbridge/workbench/reads.py` (project read adds `export` per round row and `export_ready`), `src/growbridge/workbench/visibility.py` (`"/wb/rounds/{round_id}/export": "round"`, `"/wb/projects/{project_id}/export": "project"`)
- Test: `tests/workbench/test_workbench_export.py` (new); extend `paths()` in `tests/workbench/test_workbench_multi_user_reads.py`

**Interfaces:**
- Consumes: `ExportService`, `export_state`.
- Produces: `add_export_routes(router, operator: Dependency, service: ExportService, workflow: WorkflowService, access: Access | None) -> None`. Each handler checks visibility (round: `visible_round`'s check; project: `project_read`), then `result = await asyncio.to_thread(service.round_zip, round_id, lang)`, then returns `StreamingResponse(iter(lambda: result.file.read(65536), b""), media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{result.filename}"', "Content-Length": str(result.size)})` and closes the file in a `BackgroundTask`. `lang: Literal["en", "zh"] = "en"`.
- Produces in JSON: round read `"export": {"ready": bool, "reason": str | None}`; project read: each `rounds[i]["export"]` the same, plus top-level `"export_ready": bool`.

- [ ] **Step 1: Write failing tests:**
  - `test_round_export_downloads_a_zip`: 200, `content-type` `application/zip`, the filename header, a body that opens as a zip.
  - `test_round_without_snapshot_is_409_export_not_ready`.
  - `test_lang_zh_changes_readme_language` (README contains a zh string); `test_bad_lang_is_422`.
  - `test_round_read_carries_export_state` and `test_project_read_carries_export_state_and_export_ready`.
  - `test_project_read_does_not_verify_snapshots` (Review Focus 1).
  - `test_export_runs_off_the_event_loop` (Review Focus 4).
  - Multi-user: add both paths to `paths()` so bob's hidden-object check and root's admin read run over them.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/workbench/test_workbench_export.py tests/workbench/test_workbench_multi_user_reads.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** In `Workbench.__init__`, `ExportService` is built only when `archive is not None`, from `workflow, archive, runner, holdout, settings`. `software_version` = `growbridge.__version__`.
- [ ] **Step 4: Run** `.venv/bin/pytest tests/workbench -q`. Expected: PASS.
- [ ] **Step 5: Gate and commit** `feat: workbench routes download round and project result zips`.

### Task 7: The export button in three places

**Files:**
- Modify: `src/growbridge/web/workbench/api.js` (add `download`), `src/growbridge/web/workbench/ui/section.js` (`pageHead(title, lead, action = null)`), `src/growbridge/web/workbench/pages/project.js`, `src/growbridge/web/workbench/pages/round.js`, `src/growbridge/web/workbench/i18n/en.js`, `zh.js`, `src/growbridge/web/workbench/pages.css` (only if the head needs a flex rule)
- Create: `src/growbridge/web/workbench/ui/export-button.js`
- Modify fixtures: `tests/web/fixtures/project.json`, `round*.json` (add `export` fields)
- Test: `tests/web/export-button.test.mjs` (new); extend `tests/web/project-page.test.mjs`, `tests/web/round-report.test.mjs`

**Interfaces:**
- Produces: `api.download(path) -> Promise<{ blob: Blob, filename: string }>`. Same headers and session handling as `get`. A non-OK answer is parsed as JSON through `toError`. The filename comes from `Content-Disposition`, falling back to `"diagri-export.zip"`.
- Produces: `exportButton(ctx, { scope: "round" | "project", id: string, state: { ready: boolean, reason: string | null }, compact = false }) -> HTMLElement`. The full form labels are `export.round` "Export this round" / "导出本轮结果" and `export.project` "Export the whole project" / "导出整个项目". The compact form is an icon button with `aria-label` from `export.roundShort`. When not ready, the button is disabled and a visible note shows `export.notReady.<reason>` (fallback `export.notReady.other`). While busy, the label changes to `export.busy` "Packing…" / "正在打包…" and further clicks are ignored. On success it uses `URL.createObjectURL` + a temporary `<a download>`, then `revokeObjectURL`. On failure it renders `errorParts(ctx, error)` beside the button. The path is `/rounds/<id>/export?lang=<ctx.lang>` or `/projects/<id>/export?lang=…`.
- Placement: project page head (`scope: "project"`, `state: {ready: project.export_ready, reason: project.export_ready ? null : "export_not_ready"}`); a last column `col.export` in `roundsTable`, compact, per row `row.export`; round page head (`round.export`).

- [ ] **Step 1: Write failing tests** in `export-button.test.mjs`, with the fake DOM from `tests/web/support/fake-dom.mjs` and a stub `ctx.api.download`:
  - "ready button downloads with the console language": the stub receives `/rounds/r1/export?lang=zh` when `ctx.lang = "zh"`.
  - "not ready shows the reason text and is disabled".
  - "second click while busy sends no second request" (Review Focus 5).
  - "a 409 shows its reason text" (Review Focus 5).
  - "api.download reads the filename from Content-Disposition" (in `api.test.mjs`).
  - `project-page.test.mjs`: the head has the project button; the rounds table has an export cell per row.
  - `round-report.test.mjs`: the round head has the round button.
- [ ] **Step 2: Run** `node --test tests/web/export-button.test.mjs tests/web/project-page.test.mjs tests/web/round-report.test.mjs tests/web/api.test.mjs`. Expected: FAIL.
- [ ] **Step 3: Implement.** Add the en and zh keys together. The `i18n.test.mjs` key parity check must pass.
- [ ] **Step 4: Run** `node --test tests/web/*.test.mjs && for f in $(find src/growbridge/web/workbench -name '*.js'); do node --check "$f" || exit 1; done`. Expected: PASS.
- [ ] **Step 5: Gate and commit** `feat: export buttons on the project page, its rounds table and the round page`.

### Task 8: Docs, full suite, real browser, merge

**Files:**
- Modify (en and zh-CN each): `docs/wiki/*/API-Reference.md` (two routes, `export` fields, `lang`), `Run-a-Research-Round.md` (new section "Export the results" after step 8), `Data-Archive-and-Traceability.md` (Export formats row: "Result package | zip | workbench export buttons"), `Training-Dataset-Export.md` (web export vs CLI; `spreadsheet/`), `Denial-Codes-and-Events.md` (three reasons), `Configuration-Reference.md` (two settings).

- [ ] **Step 1: Write the docs.** Keep them for operators, no internal tool names, and match the repo's wiki tone.
- [ ] **Step 2: Full suite.** Run `.venv/bin/pytest -q > "$LOG_DIR/pytest.log" 2>&1; echo $?`, then `node --test tests/web/*.test.mjs > "$LOG_DIR/node.log" 2>&1; echo $?`, with `LOG_DIR` any scratch folder outside the repo. Expected: both 0, apart from the known `mlcroissant`-missing collection error. Read the log tails directly.
- [ ] **Step 3: Gate and commit** `docs: result export in the wiki`.
- [ ] **Step 4: Real browser (on a machine with a display).** Simulate a round to `delivered`, click all three buttons, open the zips, and open `spreadsheet/*.csv` in LibreOffice or Excel. Report what was and was not checked.
- [ ] **Step 5: Merge to main**, after the user confirms. Push `feat/result-export` and wait for the 4 required CI checks to be green on its head. Then `git push origin <sha>:main` as a fast-forward; no PR is needed (repo rule GH013). Before pushing, scan the added lines for private traces: personal paths, e-mail addresses, the names of the tools used to write the code.
