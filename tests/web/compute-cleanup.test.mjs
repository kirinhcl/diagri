// Settling an attempt deletes its directory on the cluster, and the confirmation says so. A finished
// attempt that left something there is cleaned up again: no charge is mentioned, as none is made.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { answerNextDialog, assertNoPendingDialogAnswers, openDialogs, resetDialogs } from "./support/dialogs.mjs";
import { FIXTURES, renderPage, testCtx } from "./support/render-page.mjs";

const NOW = 1796594400;
const tick = () => new Promise((resolve) => setImmediate(resolve));
const walk = (node) => [node, ...node.kidList().flatMap(walk)];
const rowOf = (phase) => FIXTURES["compute.json"].stuck.find((row) => row.phase === phase);

afterEach(() => {
  try {
    assertNoPendingDialogAnswers();
  } finally {
    resetDialogs();
  }
});

// The compute page with one stuck row, its settle button clicked with a reason typed in.
async function clickSettle(lang, row) {
  const fixtures = { "compute.json": { ...FIXTURES["compute.json"], stuck: [row] } };
  const { element, ctx } = await renderPage("compute", {}, { lang, now: NOW, fixtures });
  const button = walk(element).find((el) => el.localName === "button" && el.className.includes("button-danger"));
  const label = testCtx({ lang }).t("compute.reason");
  walk(element).find((el) => el.localName === "input" && el.getAttribute("aria-label") === label).value = "gone";
  const notices = [];
  ctx.notify = (message) => notices.push(message);
  button.dispatchEvent(new Event("click"));
  await tick();
  return { button, ctx, notices, dialog: openDialogs()[0].textContent };
}

for (const lang of ["en", "zh"]) {
  test(`settling an open attempt says that its directory is deleted (${lang})`, async () => {
    const { t } = testCtx({ lang });
    const { button, dialog } = await clickSettle(lang, rowOf("queued"));
    assert.equal(button.textContent, t("compute.settle"));
    assert.ok(dialog.includes(t("compute.settleDeletes")));
    assert.ok(dialog.includes(t("compute.settleCharge")));
    answerNextDialog(false);
  });

  for (const why of [
    { reason_code: "not_fetched", reason_params: { age_seconds: 4000 } },
    { reason_code: "error", reason_params: {}, error_code: "cancel_unknown", error_params: {} },
    { reason_code: "error", reason_params: {}, error_code: "orphan_not_cancelled", error_params: {} },
  ]) {
    test(`cleaning up a failed attempt says that unfetched files are deleted (${lang}, ${why.error_code ?? why.reason_code})`, async () => {
      const { t } = testCtx({ lang });
      const { attempt_id, task_id, since } = rowOf("done");
      const { button, dialog } = await clickSettle(lang, { attempt_id, task_id, since, phase: "failed", reason: "x", ...why });
      assert.equal(button.textContent, t("compute.cleanAgain"));
      assert.ok(dialog.includes(t("compute.settleDeletes")));
      assert.ok(!dialog.includes(t("compute.settleCharge")));
      answerNextDialog(false);
    });
  }

  test(`the advice on unfetched results names the button of either row (${lang})`, () => {
    const { t } = testCtx({ lang });
    const advice = t("msg.compute_stuck.not_fetched.action");
    for (const label of [t("compute.settle"), t("compute.cleanAgain")]) assert.ok(advice.includes(label), label);
  });

  test(`a finished attempt offers another cleanup and speaks of no charge (${lang})`, async () => {
    const { t } = testCtx({ lang });
    const row = rowOf("done");
    const { button, ctx, dialog } = await clickSettle(lang, row);
    assert.equal(button.textContent, t("compute.cleanAgain"));
    assert.ok(dialog.includes(t("compute.cleanAgainTitle")));
    assert.ok(!dialog.includes(t("compute.settleCharge")));
    answerNextDialog(true);
    await tick();
    const posts = ctx.api.calls.filter((call) => call.method === "POST");
    assert.deepEqual(posts.map((call) => [call.path, call.body]), [[`/compute/attempts/${row.attempt_id}/settle`, { reason: "gone" }]]);
  });
}
