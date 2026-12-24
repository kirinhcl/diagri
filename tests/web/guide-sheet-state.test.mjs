// The one-page draft's state across redraws and reloads: where the keyboard goes when a block's editor opens and
// closes, the one live region that tells the draft's state, a full form the person typed into while the page was
// drawn again, a draft that is being made when the page is (re)loaded, and the "change the protocol" state kept in
// the address. The page never writes an answer the person did not send.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { ApiError } from "../../src/growbridge/web/workbench/api.js";
import { clearDrafts } from "../../src/growbridge/web/workbench/drafts.js";
import { visibleText } from "./support/leaks.mjs";
import { FIXTURES, renderPage } from "./support/render-page.mjs";

afterEach(() => clearDrafts());

const DRAFTED = FIXTURES["guide-session.json"];
const READY = FIXTURES["guide-review.json"];
const SESSION_PATH = "/guide/sessions/guide-1";
const DRAFT_PATH = `${SESSION_PATH}/draft`;
const SAVED_PATH = `${SESSION_PATH}/saved`;

const settle = () => new Promise((resolve) => setImmediate(resolve));
const flush = async () => {
  for (let i = 0; i < 8; i += 1) await settle();
};
const find = (node, match) => [...(match(node) ? [node] : []), ...[...(node.children || [])].flatMap((child) => find(child, match))];
const byTag = (node, tag) => find(node, (el) => el.localName === tag);
const byClass = (node, name) => find(node, (el) => el.classList && el.classList.contains(name));
const named = (node, name) => find(node, (el) => el.getAttribute && el.getAttribute("name") === name);
const text = (root) => visibleText(root);
const change = (input, value) => {
  input.value = value;
  input.dispatchEvent(new Event("input"));
  input.dispatchEvent(new Event("change"));
};
const click = async (button) => {
  assert.ok(button, "a button to click");
  button.dispatchEvent(new Event("click"));
  await flush();
};
const submit = async (root) => {
  byTag(root, "form")[0].dispatchEvent(new Event("submit", { cancelable: true }));
  await flush();
};
const block = (root, step) => byClass(root, "guide-block").find((el) => el.getAttribute("data-step") === step);
const slotOf = (root, step) => byClass(root, "guide-slot").find((el) => el.getAttribute("data-step") === step);
const editButton = (root, step) => byClass(block(root, step), "guide-block-edit")[0];
const statusOf = (root) => byClass(root, "guide-sheet-status")[0];
const liveOf = (root) => byClass(root, "guide-sheet-live")[0];
const footOf = (root) => byClass(root, "guide-sheet-foot")[0];
const foldOf = (root) => byClass(root, "guide-full-form")[0];
const formOf = (root) => byTag(foldOf(root), "form")[0];
const draftButton = (root) => byClass(statusOf(root), "guide-draft-button")[0];
const active = () => globalThis.document.activeElement;
const reviews = (ctx) => ctx.api.calls.filter((call) => call.method === "GET" && call.path.endsWith("/review")).length;
const sessionReads = (ctx) => ctx.api.calls.filter((call) => call.method === "GET" && call.path === SESSION_PATH).length;

const option = (id, zh, en, value) => ({ id, value, label_zh: zh, label_en: en });
const ANALYSIS_OPTIONS = {
  step: "analysis",
  options: [option("paired_block", "配对区组", "Paired blocks", { method: "paired_block" }), option("two_group", "两组比较", "Two groups", { method: "two_group" })],
  defaults: { max_missing_fraction: 0.2, max_deviation_fraction: 0.1 },
};
const FILES = { "guide-options-analysis.json": ANALYSIS_OPTIONS };

const withSheet = (view, patch) => ({ ...view, sheet: { ...view.sheet, ...patch } });
const emptyBlock = (step) => ({ step, answer: null, source: null, origin: null, seq: null, option_ids: [], reason: "", gap: null, dropped: null, unverified: [], stale: false, needs_review: false, suggestion: null });
const QUESTION = DRAFTED.steps[0].chosen;
// The question chosen and nothing drafted yet.
function asked() {
  const steps = DRAFTED.steps.map((entry) => (entry.step === "question" ? { step: "question", status: "done", chosen: QUESTION } : { step: entry.step, status: "pending", chosen: null }));
  const blocks = DRAFTED.sheet.blocks.map((entry) => (entry.step === "question" ? { ...emptyBlock("question"), answer: QUESTION.answer, source: "own", origin: "chosen", seq: QUESTION.seq } : emptyBlock(entry.step)));
  return { ...DRAFTED, steps, sheet: { ...DRAFTED.sheet, draft: null, blocks } };
}
// The drafted view once the analysis block is chosen again (a new view, so the page is drawn again).
const analysisChosen = () => withSheet(DRAFTED, { blocks: DRAFTED.sheet.blocks.map((entry) => (entry.step === "analysis" ? { ...entry, origin: "chosen", source: "own", seq: 60 } : entry)) });
const savedAt = (seq) => ({ ...DRAFTED, saved: [{ protocol_id: READY.protocol_id, version: 1, digest: "d", edited: [], seq }] });

async function openSheet({ view = DRAFTED, review = READY, lang = "zh", answers = {}, files = {}, params = {} } = {}) {
  const fixtures = { "guide-session.json": view, "guide-review.json": review, ...FILES, ...files };
  const page = await renderPage("guide", { sessionId: "guide-1", ...params }, { lang, answers, fixtures });
  await flush();
  return page;
}

// --- how a drafted scale was counted -------------------------------------------------------------------

test("a sized scale of tents side by side says that extra tents do not reduce the rounds", async () => {
  const drafted = DRAFTED.sheet.blocks.find((entry) => entry.step === "scale");
  const answer = { ...drafted.answer, layout: "tents", units: ["tent-1", "tent-2"], blocks: null, rounds: 6 };
  const pilot = { ...drafted.sizing, sd: null, sd_basis: "", count: 2, pilot: true };
  const shown = async (patch, lang) => {
    const view = withSheet(DRAFTED, { blocks: DRAFTED.sheet.blocks.map((entry) => (entry.step === "scale" ? { ...entry, ...patch } : entry)) });
    return text(block((await openSheet({ view, lang })).element, "scale"));
  };
  assert.match(await shown({ answer }, "zh"), /请核对。\s*每一轮只算一次重复：.*也不会减少轮数。\s*AI 的依据/);
  assert.match(await shown({ answer }, "en"), /Each round counts as one replicate/);
  assert.doesNotMatch(await shown({}, "zh"), /每一轮只算一次重复/);
  assert.doesNotMatch(await shown({ answer, sizing: pilot }, "zh"), /每一轮只算一次重复/);
});

// --- the keyboard and the live region ------------------------------------------------------------------

test("opening a block puts the keyboard on its first field, and cancelling puts it back on the block's button", async () => {
  const { element } = await openSheet();

  await click(editButton(element, "analysis"));
  const first = byTag(slotOf(element, "analysis"), "input")[0];
  assert.equal(active(), first, "the editor's first field");

  await click(byClass(slotOf(element, "analysis"), "guide-editor-cancel")[0]);
  assert.equal(active(), editButton(element, "analysis"), "the block's own button, drawn again");
});

test("saving a block puts the keyboard back on that block's button", async () => {
  const answers = { [`${SESSION_PATH}/steps/analysis/choose`]: () => analysisChosen() };
  const { element } = await openSheet({ answers });

  await click(editButton(element, "analysis"));
  await submit(slotOf(element, "analysis"));

  assert.equal(byClass(slotOf(element, "analysis"), "guide-editor").length, 0, "the editor is closed");
  assert.equal(active(), editButton(element, "analysis"));
});

test("the question's card opened for a new session does not take the keyboard", async () => {
  const empty = { ...asked(), steps: DRAFTED.steps.map(({ step }) => ({ step, status: "pending", chosen: null })), sheet: { ...DRAFTED.sheet, draft: null, blocks: DRAFTED.sheet.blocks.map(({ step }) => emptyBlock(step)) } };
  globalThis.document.activeElement = globalThis.document.body;

  const { element } = await openSheet({ view: empty });

  assert.equal(byClass(slotOf(element, "question"), "guide-editor").length, 1);
  assert.equal(active(), globalThis.document.body);
});

test("the draft's state is told by one live region that stays in place, apart from the draft button", async () => {
  let answerDraft = null;
  const pending = new Promise((resolve) => {
    answerDraft = resolve;
  });
  const { element } = await openSheet({ view: asked(), answers: { [DRAFT_PATH]: () => pending } });
  const live = liveOf(element);
  assert.equal(live.getAttribute("aria-live"), "polite");
  assert.equal(byClass(live, "guide-draft-button").length, 0, "the button is not read out with the state");

  await click(draftButton(element));
  assert.equal(liveOf(element), live);
  assert.match(text(live), /AI 正在起草…/);
  answerDraft(withSheet(DRAFTED, { draft: { ...DRAFTED.sheet.draft, ok: false, reason: "guide_model_failed" } }));
  await flush();

  assert.equal(liveOf(element), live, "the same element, only its children replaced");
  assert.match(text(live), /AI 这次没能起草/);
});

// --- a full form the person typed into -------------------------------------------------------------------

test("text typed into the full form is kept, open, when the page is drawn again, until the person updates it", async () => {
  const answers = { [`${SESSION_PATH}/steps/analysis/choose`]: () => analysisChosen() };
  const { element, ctx } = await openSheet({ answers });
  const form = formOf(element);
  foldOf(element).setAttribute("open", "");
  change(named(form, "hypothesis")[0], "我自己写的假设");
  const before = reviews(ctx);

  await click(editButton(element, "analysis"));
  await submit(slotOf(element, "analysis"));

  assert.equal(formOf(element), form, "the same form, not one drawn again");
  assert.equal(named(form, "hypothesis")[0].value, "我自己写的假设");
  assert.equal(foldOf(element).hasAttribute("open"), true);
  assert.equal(reviews(ctx), before, "no new review was fetched to replace it");
  assert.match(text(byClass(element, "guide-foot-note")[0]), /完整协议表单里的修改还在/);

  await click(byClass(element, "guide-form-update")[0]);
  assert.notEqual(formOf(element), form, "drawn again from what the blocks show");
  assert.notEqual(named(formOf(element), "hypothesis")[0].value, "我自己写的假设");
  assert.equal(text(byClass(element, "guide-foot-note")[0]), "");
});

test("an open full form nobody typed into is drawn again from the new blocks and stays open", async () => {
  const answers = { [`${SESSION_PATH}/steps/analysis/choose`]: () => analysisChosen() };
  const { element } = await openSheet({ answers });
  const form = formOf(element);
  foldOf(element).setAttribute("open", "");

  await click(editButton(element, "analysis"));
  await submit(slotOf(element, "analysis"));

  assert.notEqual(formOf(element), form);
  assert.equal(foldOf(element).hasAttribute("open"), true);
  assert.equal(text(byClass(element, "guide-foot-note")[0]), "");
});

test("a draft landing while the person types in the full form keeps what they typed", async () => {
  let answerDraft = null;
  const pending = new Promise((resolve) => {
    answerDraft = resolve;
  });
  const { element } = await openSheet({ answers: { [DRAFT_PATH]: () => pending } });
  await click(draftButton(element));
  const form = formOf(element);
  change(named(form, "hypothesis")[0], "等草稿时写的");

  answerDraft(withSheet(DRAFTED, { draft: { ...DRAFTED.sheet.draft, draft_id: "d-newer" } }));
  await flush();

  assert.equal(formOf(element), form);
  assert.equal(named(form, "hypothesis")[0].value, "等草稿时写的");
  assert.equal(foldOf(element).hasAttribute("open"), true, "opened, so the person sees what was kept");
});

// --- a draft being made when the page is loaded ------------------------------------------------------------

test("a page loaded while a draft is being made waits for it and offers no second draft", async () => {
  const { element } = await openSheet({ view: withSheet(asked(), { drafting: true }) });

  assert.match(text(liveOf(element)), /AI 正在起草…/);
  assert.equal(draftButton(element), undefined);
  for (const step of ["crop", "treatments", "measures", "analysis", "scale"]) assert.match(text(block(element, step)), /AI 正在起草…/, step);
});

test("while the server is drafting the page asks again, draws the draft once it lands, then stops asking", async () => {
  // The first view is the page's own load; the polls get the rest.
  const views = [withSheet(asked(), { drafting: true }), withSheet(asked(), { drafting: true }), withSheet(DRAFTED, { drafting: false })];
  const answers = { [`GET ${SESSION_PATH}`]: () => views.shift() };
  const { element, ctx, refresh, pollSeconds } = await openSheet({ view: withSheet(asked(), { drafting: true }), answers });
  assert.ok(pollSeconds > 0);
  const first = block(element, "crop");

  await refresh(); // the same view: nothing is drawn again
  await flush();
  assert.equal(block(element, "crop"), first);
  await refresh(); // the draft landed
  await flush();
  assert.doesNotMatch(text(liveOf(element)), /AI 正在起草/);
  assert.equal(draftButton(element).textContent, "重新起草");
  const asked2 = sessionReads(ctx);
  await refresh(); // not drafting: nothing is asked
  assert.equal(sessionReads(ctx), asked2);
});

test("a page that is not waiting for a draft sends nothing when polled", async () => {
  const { ctx, refresh } = await openSheet();
  const before = ctx.api.calls.length;

  await refresh();

  assert.equal(ctx.api.calls.length, before);
});

test("a draft refused because one is already being made shows that one's waiting, not an error", async () => {
  const refuse = () => {
    throw new ApiError(409, "state", "a draft is already being made", [], { reason: "guide_draft_running" });
  };
  const views = [asked(), withSheet(asked(), { drafting: true })]; // the page's load, then the read after the refusal
  const answers = { [DRAFT_PATH]: refuse, [`GET ${SESSION_PATH}`]: () => views.shift() };
  const { element } = await openSheet({ view: asked(), answers });

  await click(draftButton(element));

  assert.match(text(liveOf(element)), /AI 正在起草…/);
  assert.equal(byClass(liveOf(element), "form-status-error").length, 0);
  assert.equal(draftButton(element), undefined);
});

// --- "change the protocol" across a reload -----------------------------------------------------------------

test("changing a saved protocol is kept in the address, and saving takes it out again", async () => {
  const answers = { "/protocols": () => ({ protocol_id: READY.protocol_id, version: 2 }), [SAVED_PATH]: () => savedAt(40) };
  const { element, ctx } = await openSheet({ view: savedAt(30), answers });

  await click(byClass(element, "guide-change-protocol")[0]);
  assert.deepEqual(ctx.hashes, ["#/guide/guide-1?change=1"]);
  await click(byClass(element, "guide-save")[0]);

  assert.deepEqual(ctx.hashes, ["#/guide/guide-1?change=1", "#/guide/guide-1"]);
  assert.equal(byClass(element, "guide-make-round").length, 1, "the round step again");
});

test("a page loaded with the change in its address shows the sheet, not the round step", async () => {
  const { element } = await openSheet({ view: savedAt(30), params: { change: "1" } });

  assert.equal(byClass(element, "guide-block").length, 6);
  assert.equal(byClass(element, "guide-make-round").length, 0);
});

test("a block's button that has the keyboard keeps it when the page is drawn again", async () => {
  let answerDraft = null;
  const pending = new Promise((resolve) => {
    answerDraft = resolve;
  });
  const { element } = await openSheet({ answers: { [DRAFT_PATH]: () => pending } });
  await click(draftButton(element));
  editButton(element, "analysis").focus();

  answerDraft(withSheet(DRAFTED, { draft: { ...DRAFTED.sheet.draft, draft_id: "d-newer" } }));
  await flush();

  assert.equal(active(), editButton(element, "analysis"), "the new button of the same block");
});
