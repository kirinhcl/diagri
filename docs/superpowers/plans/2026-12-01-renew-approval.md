# Renew an Approval on Resume/Handback Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A started stage whose approval failed only because the device capabilities changed returns to running from "resume"/"hand back" after one confirmation, recording a new approval of the same run sheet.

**Architecture:** `WorkflowService.renewable_approval` decides "same run sheet, only the capability version differs". `resume_stage`/`handback` take `renew_approval`; the new approval is written by the state transition's hook, so any refusal leaves none. The run-sheet review tells the page `renewable`, and the page's confirmation sends the flag.

**Tech Stack:** Python 3.11+, FastAPI, pytest; workbench JS with `node --test`.

**Spec:** `docs/superpowers/specs/2026-12-01-renew-approval-design.md`

## Global Constraints

- Renewable only when: stage state PAUSED or MANUAL; no valid approval (or the valid one fails only on capability version); the stage's last approval (voided or not) has the same `run_sheet_digest`, `run_sheet_version`, `stage_id`, `experiment_id`, `device_id` and `recovery_number` as now, and a different `capability_version`; no blocking findings.
- Renewing needs a recent re-authentication (`require_operator(actor, now, recent=True)`, as `approve`).
- Without `renew_approval`, a renewable stage is refused with reason `capabilities_changed` and `params["renewable"] is True` (also after the old approval was voided); a non-renewable one keeps today's refusals.
- The new approval and the voiding of the old are written only inside the resume/handback transition (`Plan.extra`); the transition's history detail gets `renewed_approval: {"from": old capability version, "to": new}`.
- Request bodies: `/resume` optional `{"renew_approval": bool}`; `/handback` gains `renew_approval: bool = False`. Review JSON gains `renewable`: `{approved_at, capability_version_then, capability_version_now, light_power_outlet}` or `null`.
- Run Python from the worktree with `PYTHONPATH=src ../../../.venv/bin/python`; ruff line length 100; commits local on `fix/light-outlet`, conventional, ending `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. A renewal attempt refused by a later check (device differs, interlock, unsettled) must leave no new approval and the stage where it was. Pinned by `test_a_refused_resume_leaves_no_new_approval` (Task 1).
2. A stage whose recovery number also changed must not be renewable. Pinned by `test_a_recovery_change_is_not_renewable` (Task 1).
3. Renewal without recent re-authentication on the handback route (whose dependency is `Operator`, not `Fresh`) must be refused. Pinned by `test_renewal_needs_a_recent_reauthentication` (Task 1).
4. "Resume" without `renewable` must keep its one-click, no-dialog behaviour and empty body. Pinned in Task 3.
5. The second refusal after the void must still say `capabilities_changed`, not `approval_none_valid`. Pinned by `test_handback_renews_an_approval_voided_only_by_a_capability_change` (Task 1).

---

### Task 1: Service — renewable approval on resume and handback

**Files:**
- Modify: `src/growbridge/workflow/service.py` (`renewable_approval`, `_check_returnable`, `resume_stage`, `handback`), `src/growbridge/workflow/denials.py` (`capabilities_changed` gains an optional `renewable`)
- Test: `tests/workflow/test_workflow_stage.py`

**Interfaces:**
- Produces: `WorkflowService.renewable_approval(stage_id: str) -> Approval | None`; `resume_stage(stage_id, actor, renew_approval: bool = False)`; `handback(stage_id, actor, accept_as_intervention, renew_approval: bool = False)`; `_check_returnable(stage, sheet, actor, renew: bool) -> Approval | None` (the new approval to record, or None); `denials.capabilities_changed(stage_id, message, renewable: bool = False)` (adds `params["renewable"]` only when true).

- [ ] **Step 1: Write the failing tests** (use `taken_over`, `refused_handback`, `world.control.capability_version = "caps-2"` from the file)

- `test_handback_renews_an_approval_voided_only_by_a_capability_change`: paused takeover, caps-2; `refused_handback` twice → both `reason == "capabilities_changed"` and `params["renewable"] is True`; then `handback(..., accept_as_intervention=False, renew_approval=True)` → state `running`; `world.svc.approvals("stage-1")[-1]` has `capability_version == "caps-2"`, `voided_at is None`, same `run_sheet_digest` as the first; every earlier approval voided; the `handback` history row's `detail["renewed_approval"] == {"from": "caps-1", "to": "caps-2"}`.
- `test_resume_renews_a_paused_stage`: running, pause, caps-2 → `resume_stage("stage-1", world.op, renew_approval=True)` → `running`, last approval caps-2.
- `test_renewal_needs_a_recent_reauthentication`: paused takeover, caps-2, actor `Actor(kind="operator", id="op-1", reauth_at=None)` → `handback(..., renew_approval=True)` raises `reauth_required`; stage still `manual`; no approval with caps-2.
- `test_a_refused_resume_leaves_no_new_approval`: paused, caps-2, `world.control.diffs = (Difference(channel=Channel.LIGHT, field="level", expected=60, actual=0),)` → `resume_stage(..., renew_approval=True)` raises `device_differs_from_run_sheet`; stage `paused`; no approval with caps-2.
- `test_a_recovery_change_is_not_renewable`: paused takeover, caps-2 and `world.control.recovery += 1` → `world.svc.renewable_approval("stage-1") is None`; `handback(..., renew_approval=True)` refused with `approval_invalid` (any reason except a renewal).
- `test_a_stage_with_a_valid_approval_is_not_renewable`: running, pause → `renewable_approval("stage-1") is None`.

- [ ] **Step 2: Run them to see them fail** — `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/workflow/test_workflow_stage.py -q -p no:cacheprovider -k "renew or recovery_change"` — Expected: FAIL (unexpected keyword `renew_approval`, no `renewable_approval`).

- [ ] **Step 3: Implement.** `renewable_approval` per Global Constraints (last item of `store.approvals`, `_findings(sheet, round_id)` for blocking). In `_check_returnable`: when `_check_approval` would refuse and `renewable_approval` is not None, either return `_approval_for(sheet, actor, now)` (with `require_operator(..., recent=True)`) when `renew`, or raise `capabilities_changed(..., renewable=True)`; keep the interlock and unsettled checks after it. `resume_stage`/`handback` pass the returned approval into the plan: `extra` voids and adds (compose with the handback's intervention hook), `detail["renewed_approval"]`.

- [ ] **Step 4: Run** `tests/workflow` — Expected: PASS (the existing `test_handback_refuses_a_stage_whose_approval_is_no_longer_valid` keeps passing: its refusal reason is unchanged).

- [ ] **Step 5: Commit** — `feat: a stage resumes on its run sheet after a capability change, once confirmed`

### Task 2: API — request flags and `renewable` in the review

**Files:**
- Modify: `src/growbridge/workbench/api.py` (`Handback`, a `Resume` body, both routes), `src/growbridge/workbench/rounds.py` (`review_json`)
- Test: `tests/workbench/test_workbench_stages.py`

**Interfaces:**
- Consumes: Task 1.
- Produces: `POST /wb/stages/{id}/resume` body `Resume(renew_approval: bool = False)`, optional; `Handback.renew_approval: bool = False`; review JSON `renewable` per Global Constraints (`capability_version_now` and `light_power_outlet` from `workflow.control.capabilities()`).

- [ ] **Step 1: Write the failing tests** (bench helpers `act`, and `bench.control.capability_version = "caps-2"`)
- `test_the_review_says_a_paused_stage_can_be_renewed`: paused stage, caps-2 → `GET /wb/stages/stage-1/run-sheet` has `renewable["capability_version_then"] == "caps-1"`, `["capability_version_now"] == "caps-2"`; before the change `renewable is None`.
- `test_resume_with_renew_approval_runs_the_stage`: paused, caps-2 → `act(..., "resume", body={"renew_approval": True})` → `state == "running"`; without the body → 409 with reason `capabilities_changed` and `params.renewable` true.
- `test_handback_with_renew_approval_runs_the_stage`: manual, caps-2 → `act(..., "handback", body={"accept_as_intervention": False, "renew_approval": True})` → `running`.

- [ ] **Step 2: Run to see them fail.** **Step 3: Implement.** **Step 4: Run** `tests/workbench/test_workbench_stages.py tests/workbench/test_workbench_multi_user_writes.py` — PASS.

- [ ] **Step 5: Commit** — `feat: resume and hand back accept renew_approval; the review says when it applies`

### Task 3: Page — the confirmation says so and sends the flag

**Files:**
- Modify: `src/growbridge/web/workbench/pages/stage-actions.js` (`plainAction` for `resume`, `handbackGroup`), `src/growbridge/web/workbench/i18n/en.js`, `zh.js`, `denials.en.js`, `denials.zh.js`
- Test: `tests/web/stage-status.test.mjs`

**Interfaces:**
- Consumes: review JSON `renewable` (Task 2) as `env.review.renewable`.
- Produces: i18n keys `stage.renew.line` (`{outlet}`), `stage.renew.lineNoOutlet`, `stage.resume.title`; with `renewable`, "resume" asks (title `stage.resume.title`, lines `[stage.renew.line]`) and posts `{renew_approval: true}`; "hand back" adds the line and posts `renew_approval: true` beside `accept_as_intervention`. Copy: zh `stage.renew.line` = "批准之后设备能力变了（现在：灯的电源插座 O{outlet} 随灯开关）。继续会按原运行单记一条新批准。", `stage.renew.lineNoOutlet` = "批准之后设备能力变了。继续会按原运行单记一条新批准。", `stage.resume.title` = "恢复这个阶段？"; en "The device capabilities changed after the approval (now: the light's power outlet O{outlet} is switched with the light). Continuing records a new approval of the same run sheet." / "The device capabilities changed after the approval. Continuing records a new approval of the same run sheet." / "Resume this stage?". Denial `capabilities_changed.action`: zh "要按原运行单继续，在恢复或交还时确认即可；运行单要改就换新版。", en "To continue on the same run sheet, confirm it when you resume or hand back; to change the run sheet, switch to a new version."

- [ ] **Step 1: Write the failing tests**
- `test("resume asks and renews when the review says the approval can be renewed")`: review `{renewable: {light_power_outlet: 1, ...}}`, paused stage; `answerNextDialog(true)`; click → `openDialogs()` text includes "灯的电源插座 O1"; posts `[[".../resume", {renew_approval: true}]]`.
- `test("resume stays one click with an empty body when nothing is to renew")`: review `{renewable: null}` → no dialog opened (`assertNoPendingDialogAnswers`), posts `[[".../resume", {}]]`.
- `test("hand back sends renew_approval when the review says so")`: manual stage, renewable → body `{accept_as_intervention: false, renew_approval: true}`.

- [ ] **Step 2: Run** `node --test tests/web/stage-status.test.mjs` — FAIL. **Step 3: Implement.** **Step 4: Run** `node --test tests/web/*.test.mjs` and `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/workbench/test_console_known_codes.py tests/workbench/test_message_codes.py -q` — PASS.

- [ ] **Step 5: Commit** — `feat: resume and hand back confirm renewing the approval on the same run sheet`

### Task 4: Docs

**Files:** `docs/wiki/{en,zh-CN}/Configuration-Reference.md` (`switch_light_outlet` row), `Troubleshooting-Runbook.md` (`approval_invalid` row), `API-Reference.md` (resume/handback bodies), `Manual-Takeover-and-Irrigation.md` (hand back).

- [ ] **Step 1:** Replace "can no longer be resumed or handed back … stop it and start a new one, or keep it under manual control" with: the stage continues on its run sheet once the operator confirms the renewal when resuming or handing back (recent password needed); the Runbook row says the same and keeps "stop" for a changed run sheet or recovery number. **Step 2:** `PYTHONPATH=src ../../../.venv/bin/python -m pytest tests/docs -q` — PASS. **Step 3: Commit** — `docs: renewing an approval after a capability change`

### Task 5: Whole-branch verification and review

- [ ] ruff check/format; full pytest; `node --test tests/web/*.test.mjs`; fresh reviewer on `git diff e8d9bd2..HEAD`; fix Critical/Important (TDD).

### Task 6: Deploy (code only) and continue the stage

- [ ] Rebuild the combined tree (branch + overlay, fuzz 3), full pytest on it, payload + manifest, deploy script from `deploy-e8d9bd2.sh` without the config step (config already has the switch); rollback restores code only.
- [ ] The researcher hands the stage back and confirms the renewal; check: stage `running`, a `handback` history row with `renewed_approval`, light follows the run sheet (22:00 → 0 switches O1 off).
