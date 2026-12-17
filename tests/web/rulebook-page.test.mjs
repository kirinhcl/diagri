import assert from "node:assert/strict";
import { test } from "node:test";

import { makeT } from "../../src/growbridge/web/workbench/i18n.js";
import { reviewChecklist, ruleIndex, ruleLine, ruleText } from "../../src/growbridge/web/workbench/ui/rules.js";
import { visibleText, visibleTextIncludingDetails } from "./support/leaks.mjs";
import { FIXTURES, renderPage, testCtx } from "./support/render-page.mjs";

const BOOK = FIXTURES["rulebook.json"];
const ruleOf = (id) => BOOK.rules.find((rule) => rule.id === id);

for (const lang of ["zh", "en"]) {
  test(`the rulebook page lists current rules by layer with their sources (${lang})`, async () => {
    const { element } = await renderPage("rulebook", {}, { lang });
    const text = visibleText(element);
    const key = lang === "zh" ? "text_zh" : "text_en";
    assert.ok(text.includes("R-001"));
    assert.ok(text.includes(ruleOf("R-001")[key]));
    assert.ok(text.includes("Example citation S04"));
    assert.ok(!text.includes("R-004"));
    assert.ok(!text.includes("null"));
    assert.ok(!text.includes("missing_control"));
    assert.ok(visibleTextIncludingDetails(element).includes("R-004"));
    assert.ok(visibleTextIncludingDetails(element).includes("missing_control"));
  });

  test(`an empty rulebook shows a note (${lang})`, async () => {
    const empty = { version: 1, sha256: "x", sources: [], rules: [] };
    const { element, ctx } = await renderPage("rulebook", {}, { lang, fixtures: { "rulebook.json": empty } });
    assert.ok(visibleText(element).includes(ctx.t("rulebook.empty")));
  });

  test(`a rulebook that cannot be loaded shows a note (${lang})`, async () => {
    const { element, ctx } = await renderPage("rulebook", {}, { lang, fixtures: { "rulebook.json": null } });
    assert.ok(visibleText(element).includes(ctx.t("rulebook.unavailable")));
  });
}

test("rule helpers index, translate and list review rules", () => {
  const zh = testCtx({ lang: "zh" });
  const en = testCtx({ lang: "en" });
  assert.equal(ruleIndex(null).size, 0);
  assert.equal(ruleIndex(BOOK).get("R-002").layer, "run_sheet");
  assert.equal(ruleText(zh, ruleOf("R-001")), ruleOf("R-001").text_zh);
  assert.equal(ruleText(en, ruleOf("R-001")), ruleOf("R-001").text_en);
  assert.equal(ruleLine(en, BOOK, "R-404").textContent, "R-404");
  assert.ok(ruleLine(en, BOOK, "R-002").textContent.includes("table 2"));
  const protocol = reviewChecklist(en, BOOK, "protocol").textContent;
  assert.ok(protocol.includes("R-005") && !protocol.includes("R-004") && !protocol.includes("R-001"));
  assert.equal(reviewChecklist(en, { ...BOOK, rules: [] }, "protocol"), null);
  assert.equal(reviewChecklist(en, null, "protocol"), null);
});

test("the English and Chinese rulebook labels exist", () => {
  for (const lang of ["en", "zh"]) {
    const t = makeT(lang);
    for (const key of ["nav.rulebook", "rulebook.lead", "rulebook.checklist"]) assert.notEqual(t(key), key);
  }
});
