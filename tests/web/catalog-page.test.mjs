// The catalog page: proposals (the waiting ones first), what the viewer may press, the form, the packaged entries.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, test } from "node:test";

import { answerNextDialog, assertNoPendingDialogAnswers, resetDialogs } from "./support/dialogs.mjs";
import { visibleText } from "./support/leaks.mjs";
import { FIXTURES, renderPage } from "./support/render-page.mjs";
import { formControls } from "../../src/growbridge/web/workbench/ui/forms.js";
import { hrefFor, parseHash } from "../../src/growbridge/web/workbench/router.js";

afterEach(() => {
  assertNoPendingDialogAnswers();
  resetDialogs();
});

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const walk = (node) => [node, ...[...(node.children || [])].flatMap(walk)];
const buttons = (root, label) => walk(root).filter((el) => el.localName === "button" && el.textContent === label);
const proposals = (root) => walk(root).filter((el) => el.getAttribute && el.getAttribute("data-proposal"));
const links = (root) => walk(root).filter((el) => el.localName === "a");
const withProposals = (list) => ({ "catalog-page.json": { ...FIXTURES["catalog-page.json"], proposals: list } });
const [PENDING_MINE, PENDING_OTHER, CONFIRMED] = FIXTURES["catalog-page.json"].proposals;

test("the catalog is a routed page", () => {
  assert.deepEqual(parseHash("#/catalog"), { page: "catalog", params: {} });
  assert.equal(hrefFor("catalog"), "#/catalog");
});

test("pending proposals come first and only can_review shows confirm", async () => {
  const stale = [CONFIRMED, PENDING_OTHER, PENDING_MINE];
  const { element } = await renderPage("catalog", {}, { lang: "en", fixtures: withProposals(stale) });
  assert.deepEqual(proposals(element).map((el) => el.getAttribute("data-proposal")), ["cprop_a2", "cprop_a1", "cprop_b1"]);
  assert.equal(buttons(element, "Confirm").length, 1);
  assert.equal(buttons(element, "Reject").length, 1);
  assert.match(visibleText(element), /Once confirmed, the definition can never change/);
});

test("confirming sends the decision and a note, and says so", async () => {
  const { element, ctx } = await renderPage("catalog", {}, { lang: "en" });
  answerNextDialog(true);
  buttons(element, "Confirm")[0].dispatchEvent(new Event("click"));
  await settle();
  await settle();
  const post = ctx.api.calls.find((call) => call.method === "POST");
  assert.equal(post.path, "/catalog/proposals/cprop_a1/review");
  assert.deepEqual(post.body, { decision: "confirmed", note: "" });
  assert.equal(post.options.action, "Confirm", "a fresh login is asked for under this action's name");
});

test("withdraw shows only when can_withdraw and needs a reason", async () => {
  const { element, ctx } = await renderPage("catalog", {}, { lang: "en" });
  const forms = walk(element).filter((el) => el.localName === "form" && buttons(el, "Withdraw").length);
  assert.equal(forms.length, 1);
  const posts = () => ctx.api.calls.filter((call) => call.method === "POST");
  forms[0].dispatchEvent(new Event("submit", { cancelable: true }));
  await settle();
  assert.equal(posts().length, 0, "an empty reason sends nothing");
  formControls(forms[0]).set({ reason: "wrong unit" });
  answerNextDialog(true);
  forms[0].dispatchEvent(new Event("submit", { cancelable: true }));
  await settle();
  await settle();
  assert.deepEqual([posts()[0].path, posts()[0].body], ["/catalog/proposals/cprop_a1/withdraw", { reason: "wrong unit" }]);
});

test("the session link shows only when guide_session_id is given", async () => {
  const { element } = await renderPage("catalog", {}, { lang: "en" });
  const hrefs = links(element).map((el) => el.getAttribute("href"));
  assert.deepEqual(hrefs.filter((href) => href.includes("guide")), [hrefFor("guide", { sessionId: "guide-1" })]);
});

test("each proposal says who proposed it, whether the AI drafted it, and who confirmed it", async () => {
  const { element } = await renderPage("catalog", {}, { lang: "en" });
  const [first, second, third] = proposals(element).map((el) => visibleText(el));
  assert.match(first, /Proposed by alice/);
  assert.match(first, /drafted by the AI/);
  assert.match(second, /Proposed by bob/);
  assert.doesNotMatch(second, /drafted by the AI/);
  assert.match(third, /In effect/);
  assert.match(third, /Confirmed by admin/);
  assert.doesNotMatch(third, /In effect by|operator:/);
  assert.match(third, /Note: checked/);
  const zh = await renderPage("catalog", {}, { lang: "zh" });
  assert.match(visibleText(proposals(zh.element)[2]), /admin 确认/);
});

const LOCAL = "a".repeat(64);
const PACKAGED = "b".repeat(64);
const inConflict = (clash, extra = {}) => ({ ...CONFIRMED, id: "cprop_c1", state: "conflict", conflict: { clash, local_digest: LOCAL, packaged_digest: PACKAGED, detail: "", ...extra } });
const techText = (root) => walk(root).filter((el) => el.localName === "details" && el.getAttribute("class") === "tech-details").map((el) => el.textContent).join(" ");

test("a conflict says the local entry stays in effect and gives both definition digests", async () => {
  const { element } = await renderPage("catalog", {}, { lang: "en", fixtures: withProposals([inConflict("id")]) });
  const [card] = proposals(element);
  assert.match(visibleText(card), /Conflict/);
  assert.match(visibleText(card), /defines this ID differently\. The local definition stays in effect/);
  assert.doesNotMatch(visibleText(card), /Not in effect/);
  assert.match(techText(card), new RegExp(`Local definition.*${LOCAL}`));
  assert.match(techText(card), new RegExp(`Packaged definition.*${PACKAGED}`));
  const zh = await renderPage("catalog", {}, { lang: "zh", fixtures: withProposals([inConflict("alias", { packaged_digest: null })]) });
  assert.match(visibleText(proposals(zh.element)[0]), /用作另一个条目的别名。本部署仍按本地条目生效/);
  assert.match(techText(proposals(zh.element)[0]), /随包定义.*无/);
});

test("an entry left out of the catalog is a conflict that is not in effect, with what the check said", async () => {
  const conflict = inConflict("invalid", { packaged_digest: null, detail: "duplicate id: canopy_color" });
  const { element } = await renderPage("catalog", {}, { lang: "en", fixtures: withProposals([conflict]) });
  const [card] = proposals(element);
  assert.match(visibleText(card), /Not in effect: this entry no longer fits the catalog/);
  assert.doesNotMatch(visibleText(card), /stays in effect/);
  assert.match(techText(card), new RegExp(LOCAL));
  assert.match(techText(card), /duplicate id: canopy_color/);
  const zh = await renderPage("catalog", {}, { lang: "zh", fixtures: withProposals([conflict]) });
  assert.match(visibleText(proposals(zh.element)[0]), /未生效/);
});

test("the packaged entries are listed read only", async () => {
  const { element } = await renderPage("catalog", {}, { lang: "zh" });
  const text = visibleText(element);
  assert.match(text, /随包条目（只读）/);
  assert.match(text, /plant_height/);
  assert.match(text, /株高/);
});

test("no raw code or key is shown in either language", async () => {
  for (const lang of ["en", "zh"]) {
    const { element } = await renderPage("catalog", {}, { lang });
    assert.doesNotMatch(visibleText(element), /vocab\.|catalog\.|area_growth_rate|cprop_/);
  }
});

// The class names a page module sets (in `class: "a b"` or `class: ["a", "b"]`), for the stylesheet check below.
function classesIn(source) {
  const found = new Set();
  for (const match of source.matchAll(/class:\s*(?:"([^"]*)"|\[([^\]]*)\])/g)) {
    const text = match[1] ?? [...match[2].matchAll(/"([^"]*)"/g)].map((quoted) => quoted[1]).join(" ");
    for (const name of text.split(/\s+/)) if (name) found.add(name);
  }
  return found;
}

test("every catalog and gap class the pages set has a rule in pages.css", () => {
  const read = (path) => readFileSync(new URL(`../../src/growbridge/web/workbench/${path}`, import.meta.url), "utf8");
  const css = read("pages.css");
  const pages = ["pages/catalog.js", "pages/catalog-entry.js", "pages/guide-gap.js"];
  const own = /^(catalog-|guide-gap|guide-factor)/;
  const names = [...new Set(pages.flatMap((page) => [...classesIn(read(page))]))].filter((name) => own.test(name)).sort();
  assert.ok(names.includes("guide-gap-list") && names.includes("catalog-entry-head"), "the scan sees the pages' classes");
  const unstyled = names.filter((name) => !new RegExp(`\\.${name}(?![\\w-])`).test(css));
  assert.deepEqual(unstyled, []);
});

test("a factor proposal shows its kind and the device link the server sends nested", async () => {
  const entry = { ...PENDING_MINE.entry, kind: "factor", quantity: "duration", unit: "h/d", applies: { channel: "light", measure: "daily_hours" } };
  const fixtures = withProposals([{ ...PENDING_MINE, entry }]);
  const en = await renderPage("catalog", {}, { lang: "en", fixtures });
  const text = visibleText(proposals(en.element)[0]);
  assert.match(text, /Treatment factor/);
  assert.match(text, /Device channel.*Light/s);
  assert.match(text, /Applied as.*Hours per day/s);
  const zh = await renderPage("catalog", {}, { lang: "zh", fixtures });
  assert.match(visibleText(proposals(zh.element)[0]), /处理因子/);
  assert.doesNotMatch(visibleText(proposals(zh.element)[0]), /daily_hours|applies/);
});
