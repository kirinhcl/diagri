# Design: approving a paused or manual stage again after a device change

First drafted 2026-11-25 on a branch that never merged; rewritten 2026-12-16 as a small change on
top of [renewing an approval on resume or hand back](2026-12-01-renew-approval-design.md), which
`main` has since 2026-12-01.

## Intent

An approval names the device capability version (outlet map, level ranges, sensors, protocol
version). When that version changes across a restart, a paused or manual stage could only be
stopped. The 2026-11-25 draft let `approve` accept such a stage and re-check the same run sheet in
place. Before it merged, the 2026-12-01 design solved the same need differently: resume and hand
back offer to renew the approval of the same run sheet, and the operator confirms it in the same
dialog. That is on `main`, so this design keeps only what the draft had and `main` still lacks.

## What `main` already does (unchanged)

- `renewable_approval`: a paused or manual stage whose last approval differs from the run sheet
  only in the capability version, with the same recovery number and no blocking finding.
- `resume_stage` and `handback` with `renew_approval`: a recent re-authentication, a new approval
  saved with the transition (none after a later refusal), the history detail `renewed_approval`
  (capability versions from and to). The automatic resume never renews.
- Every other check of a return to running stays: device control, the pump interlock, unsettled
  actions, the device's differences to the run sheet.

## What this change adds

1. **The renewal is an intervention.** The device changed under a running experiment; interventions
   reach the archive, the training dataset (`interventions.csv`) and the daily report, stage history
   does not. The renewal is recorded as the intervention `approval_renewed` with the operator and
   the same detail as the history row (`renewed_approval: {from, to}`), in the transition's
   transaction, handed on after the commit.
2. **The renewal counts findings as the review of a started stage does.** Past review the three
   evidence-validity findings (`superseded_source`, `retracted_source`, `dependency_invalid_source`)
   only inform: a stage that already runs is not stopped by them. The review read already showed
   them that way, while `renewable_approval` still counted them as blocking, so the page showed
   nothing blocking yet offered no renewal and the stage could only be stopped. Both now use one
   helper, `planning/evidence_validity.past_review`. Every other finding keeps its weight: a sheet
   the current device or safety configuration blocks is still not renewed.
3. **Refusal texts say what a started stage can do.** `capabilities_changed` and
   `approval_none_valid` no longer point at a run-sheet switch (there is no route for it) or at
   approving and starting: when no renewal is offered, the stage is stopped and the round then asks
   how it goes on (redo, next, verify or abort). A stop costs the stage, not the round.
4. Docs: the wiki pages on the state machine, handback, refusals and routes, and a row in App. B of
   the architecture document.

## Dropped from the 2026-11-25 draft, and why

- `approve` on a paused or manual stage, its history event `reapprove`, and the console's Approve
  button on such a stage: the renewal on resume or hand back covers the same case in one step;
  a second, separate step for it is what the 2026-12-01 design set out to remove.
- The draft's extra safety check at approval: the renewal already runs the program checks at the
  moment of renewal, and in the running service they read the capabilities and safety
  configuration in force (protection rules on channels the sheet does not control, contradictions
  with a protection rule). A test pins that such a sheet is not renewed.
- The refusal texts for `safety_conflict` and `approval_blocking_findings`: on `main` they reach only
  a stage waiting for review, where changing the run sheet is the right advice.

## Safety

The change grants no write right and adds no path to running. The intervention is recorded only
with a confirmed transition. The evidence-validity findings are about where a set point came from,
not about the device; device and safety findings still block a renewal.
