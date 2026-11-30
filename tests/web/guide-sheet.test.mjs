// The guide's one-page draft: every block on one page, what the draft says about each, and each block
// changed in place through its step editor. The page never writes an answer the person did not send.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { ApiError } from "../../src/growbridge/web/workbench/api.js";
import { clearDrafts } from "../../src/growbridge/web/workbench/drafts.js";
import { withShown } from "../../src/growbridge/web/workbench/pages/guide-sheet.js";
import { visibleText } from "./support/leaks.mjs";
import { FIXTURES, renderPage } from "./support/render-page.mjs";

afterEach(() => clearDrafts());

const DRAFTED = FIXTURES["guide-session.json"];
const SESSION_PATH = "/guide/sessions/guide-1";
const DRAFT_PATH = `${SESSION_PATH}/draft`;
const DRAFT_ID = DRAFTED.sheet.draft.draft_id;
const OTHERS = ["crop", "treatments", "measures", "analysis", "scale"];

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
const posts = (ctx) => ctx.api.calls.filter((call) => call.method === "POST");
const chooseCalls = (ctx, step) => posts(ctx).filter((call) => call.path === `${SESSION_PATH}/steps/${step}/choose`);

const option = (id, zh, en, value) => ({ id, value, label_zh: zh, label_en: en });
const ANALYSIS_OPTIONS = {
  step: "analysis",
  options: [option("paired_block", "配对区组", "Paired blocks", { method: "paired_block" }), option("two_group", "两组比较", "Two groups", { method: "two_group" })],
  defaults: { max_missing_fraction: 0.2, max_deviation_fraction: 0.1 },
};
const SCALE_OPTIONS = {
  step: "scale",
  options: [option("series", "连续轮次", "Run in series", { layout: "series" }), option("tents", "多帐篷并行", "Side by side in tents", { layout: "tents" })],
  defaults: { randomization_seed: 417978402, experimental_unit: "tent" },
};

// --- views ---------------------------------------------------------------------------------------------

const shownOf = (view, step) => view.sheet.blocks.find((entry) => entry.step === step);
const emptyBlock = (step) => ({ step, answer: null, source: null, origin: null, seq: null, option_ids: [], reason: "", gap: null, dropped: null, unverified: [], stale: false, needs_review: false, suggestion: null });
const withBlock = (view, step, patch) => ({ ...view, sheet: { ...view.sheet, blocks: view.sheet.blocks.map((entry) => (entry.step === step ? { ...entry, ...patch } : entry)) } });
const withDraft = (view, patch) => ({ ...view, sheet: { ...view.sheet, draft: { ...view.sheet.draft, ...patch } } });
const QUESTION = DRAFTED.steps[0].chosen;

// A new session: nothing chosen, nothing drafted.
function fresh({ model = true } = {}) {
  return {
    ...DRAFTED,
    steps: DRAFTED.steps.map(({ step }) => ({ step, status: "pending", chosen: null })),
    sheet: { model, lookup: model, draft: null, blocks: DRAFTED.sheet.blocks.map(({ step }) => emptyBlock(step)) },
  };
}

// The question chosen and nothing drafted yet.
function asked({ model = true, question = QUESTION } = {}) {
  const view = fresh({ model });
  const steps = view.steps.map((entry) => (entry.step === "question" ? { step: "question", status: "done", chosen: question } : entry));
  const shown = { answer: question.answer, source: "own", origin: "chosen", seq: question.seq };
  return withBlock({ ...view, steps }, "question", shown);
}

async function openSheet({ view = DRAFTED, lang = "zh", answers = {}, files = {} } = {}) {
  const page = await renderPage("guide", { sessionId: "guide-1" }, { lang, answers, fixtures: { "guide-session.json": view, ...files } });
  await flush();
  return page;
}

// --- what the blocks show ------------------------------------------------------------------------------

test("every drafted block shows its value, the AI mark and its reason", async () => {
  const { element } = await openSheet({ view: DRAFTED });
  const crop = block(element, "crop");
  assert.match(text(crop), /Lactuca sativa/);
  assert.equal(byClass(crop, "pill")[0].textContent, "AI 起草");
  assert.match(text(crop), /理由/);
  for (const step of ["crop", "measures", "analysis", "scale"]) {
    assert.equal(byClass(block(element, step), "pill-source-model").length, 1, step);
    assert.match(text(block(element, step)), new RegExp(shownOf(DRAFTED, step).reason), step);
  }
  assert.deepEqual(byClass(element, "guide-block").map((el) => el.getAttribute("data-step")), ["question", ...OTHERS]);
});

test("the question is the person's own and only its drafted hypothesis carries the AI mark", async () => {
  const { element } = await openSheet({ view: DRAFTED });
  const question = block(element, "question");
  assert.match(text(question), /提高营养液 EC，生菜冠层长得更快吗？/);
  assert.match(text(question), /假设 .*EC 2\.0 比 EC 1\.2 冠层面积增长更快/);
  assert.equal(byClass(question, "pill-source-own").length, 1);
  assert.equal(byClass(question, "pill-source-model").length, 1, "the hypothesis is marked as drafted");
  assert.match(text(question), /理由/);
});

test("a gap says what the catalog lacks and offers to fill it in", async () => {
  const { element } = await openSheet({ view: DRAFTED });
  const treatments = block(element, "treatments");
  assert.match(text(treatments), /目录里没有“营养液 EC”，需要先提议一个新条目/);
  assert.equal(editButton(element, "treatments").textContent, "自己填");
  assert.equal(byClass(treatments, "pill").length, 0, "nothing shown, so no source");
  assert.equal(editButton(element, "crop").textContent, "改");
  const en = await openSheet({ view: DRAFTED, lang: "en" });
  assert.match(text(block(en.element, "treatments")), /The catalog has no “营养液 EC”/);
});

test("an unverified crop names the names that were tried", async () => {
  const view = withBlock(DRAFTED, "crop", { ...emptyBlock("crop"), unverified: ["Lactuca sativa var. romana", "Lactuca romana"] });
  const { element } = await openSheet({ view });
  const crop = block(element, "crop");
  assert.match(text(crop), /没能核实物种：Lactuca sativa var\. romana、Lactuca romana/);
  assert.equal(editButton(element, "crop").textContent, "自己填");
});

test("a block the draft dropped says to fill it in, in the page's words", async () => {
  const view = withBlock(DRAFTED, "measures", { ...emptyBlock("measures"), dropped: "1 validation error for MeasuresDraft" });
  const { element } = await openSheet({ view });
  const measures = block(element, "measures");
  assert.match(text(measures), /AI 没能起草这一块，请自己填/);
  assert.doesNotMatch(text(measures), /validation error/, "the server's own words stay in the technical details");
});

test("a block to recheck says so, and a reason shows only for a drafted value", async () => {
  const chosen = { answer: shownOf(DRAFTED, "analysis").answer, source: "own", origin: "chosen", seq: 20, reason: "", suggestion: null };
  const view = withBlock(withBlock(DRAFTED, "measures", { needs_review: true }), "analysis", { ...chosen, reason: "left over" });
  const { element } = await openSheet({ view });
  assert.match(text(block(element, "measures")), /前面改过，请重看/);
  assert.doesNotMatch(text(block(element, "analysis")), /理由|left over/);
  assert.equal(byClass(block(element, "analysis"), "pill")[0].textContent, "自己填写");
});

// --- the draft's state ---------------------------------------------------------------------------------

test("while drafting every block says so and the question can still be changed", async () => {
  let answerDraft = null;
  const pending = new Promise((resolve) => {
    answerDraft = resolve;
  });
  const changed = asked({ question: { ...QUESTION, answer: { question: "提高营养液 EC，生菜叶片长得更快吗？", hypothesis: "" }, seq: 9 } });
  const answers = { [DRAFT_PATH]: () => pending, [`${SESSION_PATH}/steps/question/choose`]: () => changed };
  const { element, ctx } = await openSheet({ view: asked(), answers });
  await click(byClass(statusOf(element), "guide-draft-button")[0]);
  for (const step of OTHERS) assert.match(text(block(element, step)), /AI 正在起草…/, step);
  assert.doesNotMatch(text(block(element, "question")), /AI 正在起草/);
  assert.equal(byClass(statusOf(element), "guide-draft-button").length, 0, "no second draft while one is on its way");
  const edit = editButton(element, "question");
  assert.equal(edit.disabled, false);
  await click(edit);
  change(named(slotOf(element, "question"), "question")[0], "提高营养液 EC，生菜叶片长得更快吗？");
  await submit(slotOf(element, "question"));
  assert.equal(chooseCalls(ctx, "question").length, 1);
  assert.match(text(block(element, "question")), /生菜叶片/);
  assert.match(text(block(element, "crop")), /AI 正在起草…/, "still waiting for the draft");
  answerDraft(DRAFTED);
  await flush();
  assert.doesNotMatch(text(element), /AI 正在起草/);
  assert.match(text(block(element, "crop")), /Lactuca sativa/);
});

test("a failed draft says why and offers to draft again", async () => {
  const failed = withDraft(DRAFTED, { ok: false, reason: "budget_not_set" });
  const { element, ctx } = await openSheet({ view: failed, answers: { [DRAFT_PATH]: () => DRAFTED } });
  assert.match(text(statusOf(element)), /AI 这次没能起草：这个项目还没有设置模型调用预算，所以不能为它调用模型。/);
  const again = byClass(statusOf(element), "guide-draft-button")[0];
  assert.equal(again.textContent, "重新起草");
  await click(again);
  assert.deepEqual(posts(ctx).map((call) => [call.path, call.body]), [[DRAFT_PATH, {}]]);
  assert.doesNotMatch(text(element), /没能起草/);
});

test("a draft the model did not finish says why in the page's own words", async () => {
  for (const [lang, reason, said] of [
    ["zh", "guide_model_invalid", /AI 这次没能起草：AI 没有按要求的格式回答/],
    ["zh", "guide_model_timeout", /AI 这次没能起草：AI 太久没有回答/],
    ["en", "guide_model_error", /The AI could not draft this time: the call to the AI failed/],
  ]) {
    const { element } = await openSheet({ view: withDraft(DRAFTED, { ok: false, reason }), lang });
    assert.match(text(statusOf(element)), said, reason);
    assert.doesNotMatch(text(statusOf(element)), /guide_model/, "the code stays in the technical details");
  }
});

test("a stale draft says the question changed", async () => {
  const stale = DRAFTED.sheet.blocks.reduce((view, entry) => (entry.origin === "draft" ? withBlock(view, entry.step, { stale: true }) : view), withDraft(DRAFTED, { stale: true }));
  const { element } = await openSheet({ view: stale });
  assert.match(text(statusOf(element)), /研究问题改过了，这份草稿是按旧问题起草的/);
  assert.match(text(block(element, "crop")), /按旧问题起草/);
  assert.doesNotMatch(text(block(element, "treatments")), /按旧问题起草/, "a gap holds no drafted value");
  assert.equal(byClass(statusOf(element), "guide-draft-button")[0].textContent, "重新起草");
});

test("a refused draft request is shown at the top and the blocks stop waiting", async () => {
  const refuse = () => {
    throw new ApiError(409, "state", "no model", [], { reason: "guide_model_off" });
  };
  const { element } = await openSheet({ view: asked(), answers: { [DRAFT_PATH]: refuse } });
  assert.equal(byClass(statusOf(element), "guide-draft-button")[0].textContent, "起草");
  await click(byClass(statusOf(element), "guide-draft-button")[0]);
  assert.match(text(byClass(element, "guide-sheet-head")[0]), /这个部署没有开启模型/);
  assert.doesNotMatch(text(element), /AI 正在起草/);
});

// --- editing in place ----------------------------------------------------------------------------------

test("editing a drafted block opens the step prefilled and sends the draft reference", async () => {
  const answers = { [`${SESSION_PATH}/steps/analysis/choose`]: () => DRAFTED };
  const { element, ctx } = await openSheet({ answers, files: { "guide-options-analysis.json": ANALYSIS_OPTIONS } });
  await click(editButton(element, "analysis"));
  const editor = slotOf(element, "analysis");
  assert.equal(byClass(editor, "guide-card").length, 1, "the editor opens where the block was");
  assert.equal(block(element, "analysis"), undefined);
  assert.equal(named(editor, "target_effect")[0].value, "0.15");
  assert.ok(named(editor, "method").find((el) => el.getAttribute("value") === "paired_block").checked);
  await submit(editor);
  const [call] = chooseCalls(ctx, "analysis");
  const drafted = shownOf(DRAFTED, "analysis");
  assert.deepEqual(call.body, { answer: drafted.answer, option_ids: ["paired_block"], suggestion: { draft: DRAFT_ID, seq: drafted.seq } });
  assert.equal(byClass(slotOf(element, "analysis"), "guide-card").length, 0, "the editor closes once saved");
  assert.ok(block(element, "analysis"));
});

test("editing a chosen block sends no draft reference", async () => {
  const lettuce = { step: "crop", answer: { crop: "Lettuce", crop_taxon: "NCBITaxon:4236" }, source: "system", option_ids: ["lettuce"], seq: 20 };
  const steps = DRAFTED.steps.map((entry) => (entry.step === "crop" ? { step: "crop", status: "done", chosen: lettuce } : entry));
  const view = withBlock({ ...DRAFTED, steps }, "crop", { answer: lettuce.answer, source: "system", origin: "chosen", seq: 20, option_ids: ["lettuce"], reason: "", suggestion: null });
  const { element, ctx } = await openSheet({ view, answers: { [`${SESSION_PATH}/steps/crop/choose`]: () => view } });
  assert.equal(byClass(block(element, "crop"), "pill")[0].textContent, "系统选项");
  await click(editButton(element, "crop"));
  const editor = slotOf(element, "crop");
  assert.ok(named(editor, "crop").find((el) => el.getAttribute("value") === "lettuce").checked);
  await submit(editor);
  const [call] = chooseCalls(ctx, "crop");
  assert.deepEqual(call.body, { answer: lettuce.answer, option_ids: ["lettuce"] });
});

test("an editor opened by mistake closes again and sends nothing", async () => {
  const { element, ctx } = await openSheet();
  await click(editButton(element, "crop"));
  assert.equal(byClass(slotOf(element, "crop"), "guide-card").length, 1);
  await click(byClass(slotOf(element, "crop"), "guide-editor-cancel")[0]);
  assert.equal(byClass(slotOf(element, "crop"), "guide-card").length, 0);
  assert.match(text(block(element, "crop")), /Lactuca sativa/);
  assert.equal(posts(ctx).length, 0);
});

test("a blocking design finding keeps the scale editor open on the page", async () => {
  const finding = { code: "unbalanced_block", message: "Block 1 has 1 treatment.", blocking: true, variant: "", params: {} };
  const answers = {
    [`${SESSION_PATH}/steps/scale/choose`]: () => DRAFTED,
    [`GET ${SESSION_PATH}/review`]: () => ({ protocol: null, missing: [], problems: [], design: [finding], ready: false }),
  };
  const { element, ctx } = await openSheet({ answers, files: { "guide-options-scale.json": SCALE_OPTIONS } });
  await click(editButton(element, "scale"));
  await submit(slotOf(element, "scale"));
  assert.equal(chooseCalls(ctx, "scale").length, 1);
  const editor = slotOf(element, "scale");
  assert.equal(byClass(editor, "guide-card").length, 1);
  assert.ok(byClass(editor, "findings").length > 0);
  assert.ok(block(element, "crop"), "the other blocks are drawn again");
});

test("the question is asked first, and submitting it drafts", async () => {
  const answers = { [`${SESSION_PATH}/steps/question/choose`]: () => asked(), [DRAFT_PATH]: () => DRAFTED };
  const { element, ctx } = await openSheet({ view: fresh(), answers });
  assert.equal(byClass(element, "guide-slot")[0].getAttribute("data-step"), "question");
  const editor = slotOf(element, "question");
  const send = byTag(editor, "button").find((button) => button.getAttribute("type") === "submit");
  assert.equal(send.textContent, "起草");
  assert.equal(byClass(editor, "guide-editor-cancel").length, 0, "the question cannot be put away before it is asked");
  change(named(editor, "question")[0], QUESTION.answer.question);
  await submit(editor);
  assert.deepEqual(posts(ctx).map((call) => call.path), [`${SESSION_PATH}/steps/question/choose`, DRAFT_PATH]);
  assert.deepEqual(chooseCalls(ctx, "question")[0].body, { answer: QUESTION.answer, option_ids: [] });
  assert.match(text(block(element, "crop")), /Lactuca sativa/);
});

test("without a model there is no draft button and no text says AI", async () => {
  for (const lang of ["zh", "en"]) {
    for (const view of [fresh({ model: false }), asked({ model: false })]) {
      const { element } = await openSheet({ view, lang });
      assert.equal(byClass(element, "guide-draft-button").length, 0, lang);
      assert.doesNotMatch(text(element), /\bAI\b/, lang);
    }
  }
  const { element } = await openSheet({ view: fresh({ model: false }) });
  const send = byTag(slotOf(element, "question"), "button").find((button) => button.getAttribute("type") === "submit");
  assert.equal(send.textContent, "保存这一步");
  const drafted = await openSheet({ view: DRAFTED });
  assert.ok(byClass(drafted.element, "pill-source-model").length > 0, "with a draft the AI mark shows");
});

test("without a model the question is saved and nothing is drafted", async () => {
  const answers = { [`${SESSION_PATH}/steps/question/choose`]: () => asked({ model: false }) };
  const { element, ctx } = await openSheet({ view: fresh({ model: false }), answers });
  change(named(slotOf(element, "question"), "question")[0], QUESTION.answer.question);
  await submit(slotOf(element, "question"));
  assert.deepEqual(posts(ctx).map((call) => call.path), [`${SESSION_PATH}/steps/question/choose`]);
  assert.match(text(block(element, "question")), /提高营养液 EC/);
});

test("a failed read of the step options is shown in place, at the start and on a change", async () => {
  const boom = () => {
    throw new TypeError("boom");
  };
  const first = await openSheet({ view: fresh(), answers: { [`GET ${SESSION_PATH}/steps/question`]: boom } });
  assert.ok(byClass(slotOf(first.element, "question"), "form-status-error").length > 0);
  assert.equal(byClass(first.element, "guide-card").length, 0);
  const { element } = await openSheet({ answers: { [`GET ${SESSION_PATH}/steps/crop`]: boom } });
  await click(editButton(element, "crop"));
  assert.ok(byClass(slotOf(element, "crop"), "form-status-error").length > 0);
  assert.equal(byClass(element, "guide-card").length, 0);
  assert.ok(block(element, "crop"), "the block stays");
});

// --- the page around the sheet -------------------------------------------------------------------------

test("withShown puts each block's shown answer where the step editors read it", () => {
  const shown = withShown(DRAFTED);
  const crop = shown.steps.find((entry) => entry.step === "crop");
  assert.deepEqual(crop.chosen.answer, shownOf(DRAFTED, "crop").answer);
  assert.deepEqual(crop.chosen.option_ids, ["ncbi-1759395"]);
  assert.equal(shown.steps.find((entry) => entry.step === "treatments").chosen, null, "nothing shown: the step stays as it was");
  assert.equal(shown.steps.find((entry) => entry.step === "question").chosen.answer.hypothesis, "EC 2.0 比 EC 1.2 冠层面积增长更快");
  assert.equal(DRAFTED.steps[1].chosen, null, "the view itself is not changed");
});

test("a session saved with nothing chosen since shows the round step, not the sheet", async () => {
  const saved = { ...DRAFTED, saved: [{ protocol_id: "protocol-2-55fbcb", version: 3, digest: "d", edited: [], seq: 30 }] };
  const { element } = await openSheet({ view: saved });
  assert.equal(byClass(element, "guide-block").length, 0);
  assert.equal(byClass(element, "guide-make-round").length, 1);
  const changed = { ...saved, saved: [{ ...saved.saved[0], seq: 5 }] };
  const again = await openSheet({ view: changed });
  assert.equal(byClass(again.element, "guide-block").length, 6, "a choice after the save opens the sheet again");
});
