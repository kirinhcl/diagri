# Exhaust Controller Minimum Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** With `exhaust_min_level = 25`, no plan, rule, idle level or write may set the exhaust to 1–24: the run-sheet check blocks it, the control layer refuses it before sending, the planner and the forms are told; 0 still means off.

**Architecture:** One setting feeds `Capabilities.min_running_levels`; every consumer already reads `Capabilities` (run-sheet check, planner tool, workbench API), and the control service reads it in its own capabilities. The simulator can reproduce the AC5's floor so the original failure is pinned by a test.

**Tech Stack:** Python 3.11+, Pydantic, pytest (asyncio auto), the simulated AC5, workbench JS (node:test).

**Spec:** `docs/superpowers/specs/2026-12-07-exhaust-minimum-design.md`

## Global Constraints

- `Settings.exhaust_min_level: int = Field(default=0, ge=0, le=100)`; 0 = no minimum.
- `Capabilities.min_running_levels: dict[Channel, int] = {}`; holds `{Channel.EXHAUST: n}` only when n > 0.
- The capability digest gains `"min_running": {"exhaust": n}` only when n > 0. Default settings keep version `5bbbde88322624c9`.
- A level is "below the minimum" when `0 < level < minimum`. 0 is always allowed.
- Finding code `level_below_minimum`, params `("source_kind", "source", "channel", "level", "min", "max")`, blocking.
- Denial reason `level_below_minimum`, coarse code `scope`, params `("channel", "level", "min")`.
- Restoring a device-test snapshot is not checked against the minimum.
- Production config is not changed by this branch; no push, no deploy.

## Review Focus

- A run sheet approved before the minimum was set: the capability version changes, and renewal is refused while the sheet has `level_below_minimum`.
- A feedback rule whose *release* level is 1–24 (not only its action level) is blocked.
- Idle levels in a `greenhouses[]` entry, not only the top-level `idle`, are refused at startup.
- Level 0 for exhaust passes every check with the minimum set.
- The sim at its default floor 0 keeps every existing test's behaviour (idle exhaust 10 in several tests).

---

### Task 1: Setting, capabilities, simulator floor

**Files:** Modify `src/growbridge/config.py`, `src/growbridge/ports.py`, `src/growbridge/control/device.py`, `src/growbridge/sim/device.py`, `src/growbridge/sim/control.py`. Test: new `tests/control/test_exhaust_minimum.py`, `tests/test_config_greenhouses.py`.

**Interfaces — Produces:** `Settings.exhaust_min_level`; `Capabilities.min_running_levels`; `growbridge.archive.models.below_minimum(level: int, minimum: int) -> bool`; `SimulatedTransport.blower_min_level: int` (default 0).

- [ ] Failing tests: sim floor 25 → `DeviceIO.write(EXHAUST, 20)` FAILED `readback_level` (the 2026-12-07 reproduction) and 40 CONFIRMED; capabilities with `exhaust_min_level=25` list `{EXHAUST: 25}` and a different version; default version unchanged; Settings with `idle={"exhaust": 10}` and `exhaust_min_level=25` raises, `idle={"exhaust": 0}` passes, same for a greenhouse's idle.
- [ ] Implement; run tests; pass.

### Task 2: Run-sheet finding

**Files:** Modify `src/growbridge/planning/validate.py`, `src/growbridge/codes.py`, `src/growbridge/web/workbench/i18n/{messages,codes}.{en,zh}.js`, `tests/web/fixtures/message-codes.json` (regenerate with `scripts/export_message_codes.py`), `tests/web/fixtures/known-codes.json`. Test: `tests/planning/test_planning_validate.py`.

- [ ] Failing tests: timed action exhaust 20 with min 25 → blocking `level_below_minimum` with params min 25, max 100; release level 20 blocked; exhaust 0 and 25 not flagged; no minimum → nothing.
- [ ] Implement in `_check_actions`; regenerate fixtures; run planning + console-code tests; pass.

### Task 3: Control refusal

**Files:** Modify `src/growbridge/control/service.py`, `src/growbridge/control/refusals.py`, `src/growbridge/denial_codes.py`, `src/growbridge/web/workbench/i18n/denials.{en,zh}.js`. Test: `tests/control/test_exhaust_minimum.py`.

- [ ] Failing tests: with the setting, submitting exhaust 20 raises `Denied` reason `level_below_minimum` and nothing is sent; 0 and 25 go through; a device-test restore of a block is not refused.
- [ ] Implement a check in the submit path (not in `restore`); run control tests; pass.

### Task 4: Planner, workbench API, forms

**Files:** Modify `src/growbridge/agents/handlers_planner.py`, `src/growbridge/agents/roles.py`, `src/growbridge/workbench/environment.py`, `src/growbridge/web/workbench/pages/{run-sheet-form,safety-form,stage-actions}.js` (+ i18n). Tests: workbench environment test, JS form tests.

- [ ] Failing tests: `/wb/capabilities` and `/wb/environment` carry `min_running_levels`; form validation refuses exhaust 20 when min 25, allows 0 and 25.
- [ ] Implement; run Python + JS tests; pass.

### Task 5: Wiki

**Files:** `docs/wiki/{en,zh-CN}/{Configuration-Reference,Control-and-Safety-Model,Denial-Codes-and-Events,Troubleshooting-Runbook}.md`.

- [ ] Document the setting, the finding, the denial, and the read-back symptom with its fix.

### Task 6: Verify and commit

- [ ] Full suite on 3.14 (`PYTHONPATH=$PWD/src ../../../.venv/bin/python -m pytest -q`) and on 3.11 (scratch uv env), JS tests, `ruff check --no-cache` and `ruff format --check --no-cache`.
- [ ] Fresh review of the whole branch; fix findings; commit on this branch.
