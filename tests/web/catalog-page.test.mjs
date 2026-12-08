// The catalog page: proposals (the waiting ones first), what the viewer may press, the form, the packaged entries.
import assert from "node:assert/strict";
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
  assert.match(third, /by admin/);
  assert.match(third, /Note: checked/);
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
