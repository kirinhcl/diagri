import assert from "node:assert/strict";
import { test } from "node:test";

import en from "../../src/growbridge/web/workbench/i18n/en.js";
import zh from "../../src/growbridge/web/workbench/i18n/zh.js";
import { runView } from "../../src/growbridge/web/workbench/pages/round-analysis.js";
import { visibleText } from "./support/leaks.mjs";
import { testCtx } from "./support/render-page.mjs";

const RUN = { run_id: "run_1", status: "failed", exit_code: -9, timed_out: false, stdout: "", stderr: "killed" };

for (const limit of ["timeout", "memory", "cpu"]) {
  test(`a run stopped by the ${limit} limit says so in plain words, in both languages`, () => {
    const run = { ...RUN, stopped_by: limit };
    const key = `analysis.stoppedBy.${limit}`;
    assert.ok(zh[key] && en[key], key);
    const zhText = visibleText(runView(testCtx(), run));
    assert.ok(zhText.includes(zh["analysis.stoppedBy"]) && zhText.includes(zh[key]), zhText);
    const enText = visibleText(runView(testCtx({ lang: "en" }), run));
    assert.ok(enText.includes(en["analysis.stoppedBy"]) && enText.includes(en[key]), enText);
    for (const text of [zhText, enText]) {
      for (const raw of [key, `"${limit}"`]) assert.ok(!text.includes(raw), raw);
    }
  });
}

test("a run no limit stopped shows no stop line", () => {
  for (const stopped_by of [null, undefined]) {
    const zhText = visibleText(runView(testCtx(), { ...RUN, stopped_by }));
    assert.ok(!zhText.includes(zh["analysis.stoppedBy"]), zhText);
    const enText = visibleText(runView(testCtx({ lang: "en" }), { ...RUN, stopped_by }));
    assert.ok(!enText.includes(en["analysis.stoppedBy"]), enText);
  }
});

test("a limit the page does not know shows as unknown, never the raw code or its key", () => {
  const code = "disk_quota";
  for (const [lang, table] of [["zh", zh], ["en", en]]) {
    const text = visibleText(runView(testCtx({ lang }), { ...RUN, stopped_by: code }));
    assert.ok(text.includes(table["analysis.stoppedBy"]) && text.includes(table["common.unknown"]), text);
    for (const raw of [code, `analysis.stoppedBy.${code}`]) assert.ok(!text.includes(raw), raw);
  }
});
