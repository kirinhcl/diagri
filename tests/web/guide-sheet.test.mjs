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
const READY = FIXTURES["guide-review.json"];
const SESSION_PATH = "/guide/sessions/guide-1";
const DRAFT_PATH = `${SESSION_PATH}/draft`;
const ACCEPT_PATH = `${SESSION_PATH}/accept`;
const SAVED_PATH = `${SESSION_PATH}/saved`;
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

async function openSheet({ view = DRAFTED, review = READY, lang = "zh", answers = {}, files = {} } = {}) {
  const fixtures = { "guide-session.json": view, "guide-review.json": review, ...files };
  const page = await renderPage("guide", { sessionId: "guide-1" }, { lang, answers, fixtures });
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

test("a chosen question keeps the AI mark on a hypothesis still as drafted, and only then", async () => {
  const shown = shownOf(DRAFTED, "question");
  const chosen = { ...shown, origin: "chosen", seq: 20, reason: "" };
  const marked = await openSheet({ view: withBlock(DRAFTED, "question", chosen) });
  assert.equal(byClass(block(marked.element, "question"), "pill-source-model").length, 1);
  const edited = withBlock(DRAFTED, "question", { ...chosen, suggestion: { ...shown.suggestion, fields: [] } });
  const own = await openSheet({ view: edited });
  assert.equal(byClass(block(own.element, "question"), "pill-source-model").length, 0);
  const plain = await openSheet({ view: withBlock(DRAFTED, "question", { ...chosen, suggestion: null }) });
  assert.equal(byClass(block(plain.element, "question"), "pill-source-model").length, 0);
});

test("a drafted scale names the AI's standard deviation and its basis, and a chosen one does not", async () => {
  const { element } = await openSheet({ view: DRAFTED });
  const scale = text(block(element, "scale"));
  assert.match(scale, /按 AI 估计的标准差 0\.05 和目标效应 0\.15 算出/);
  assert.match(scale, /AI 的依据：以前生菜试验里/);
  assert.doesNotMatch(scale, /先导/);
  const en = await openSheet({ view: DRAFTED, lang: "en" });
  assert.match(text(block(en.element, "scale")), /the AI's estimate of the standard deviation, 0\.05, and the target effect 0\.15/);
  const chosen = withBlock(DRAFTED, "scale", { origin: "chosen", source: "own", reason: "", suggestion: null, sizing: null });
  const own = await openSheet({ view: chosen });
  assert.doesNotMatch(text(block(own.element, "scale")), /标准差|先导/);
  assert.doesNotMatch(text(block(own.element, "analysis")), /标准差|先导/);
});

test("a drafted scale without a standard deviation, or from before sizing was recorded, says it is a pilot", async () => {
  const sized = DRAFTED.sheet.blocks.find((entry) => entry.step === "scale").sizing;
  const pilot = { ...sized, sd: null, sd_basis: "", count: 2, pilot: true };
  for (const sizing of [pilot, null, undefined]) {
    const { element } = await openSheet({ view: withBlock(DRAFTED, "scale", { sizing }) });
    const scale = text(block(element, "scale"));
    assert.match(scale, /标准差未知，按先导实验处理，结论可能是“不确定”/);
    assert.doesNotMatch(scale, /AI 的依据/);
  }
  const en = await openSheet({ view: withBlock(DRAFTED, "scale", { sizing: pilot }), lang: "en" });
  assert.match(text(block(en.element, "scale")), /treated as a pilot experiment/);
});

test("a drafted scale with a standard deviation but no usable target effect says that, not that the spread is unknown", async () => {
  const sized = DRAFTED.sheet.blocks.find((entry) => entry.step === "scale").sizing;
  const noEffect = { ...sized, effect: null, design: null, count: 2, pilot: true };
  const { element } = await openSheet({ view: withBlock(DRAFTED, "scale", { sizing: noEffect }) });
  const scale = text(block(element, "scale"));
  assert.match(scale, /还没有可用的目标效应，按先导实验处理，结论可能是“不确定”。AI 估计的标准差是 0\.05。/);
  assert.doesNotMatch(scale, /标准差未知/);
  const en = await openSheet({ view: withBlock(DRAFTED, "scale", { sizing: noEffect }), lang: "en" });
  assert.match(text(block(en.element, "scale")), /There is no usable target effect yet/);
});

test("a sized scale of tents side by side says that extra tents do not reduce the rounds", async () => {
  const drafted = shownOf(DRAFTED, "scale");
  const answer = { ...drafted.answer, layout: "tents", units: ["tent-1", "tent-2"], blocks: null, rounds: 6 };
  const pilot = { ...drafted.sizing, sd: null, sd_basis: "", count: 2, pilot: true };
  const shown = async (patch, lang) => text(block((await openSheet({ view: withBlock(DRAFTED, "scale", patch), lang })).element, "scale"));
  assert.match(await shown({ answer }, "zh"), /请核对。\s*每一轮只算一次重复：.*也不会减少轮数。\s*AI 的依据/);
  assert.match(await shown({ answer }, "en"), /Each round counts as one replicate/);
  assert.doesNotMatch(await shown({}, "zh"), /每一轮只算一次重复/);
  assert.doesNotMatch(await shown({ answer, sizing: pilot }, "zh"), /每一轮只算一次重复/);
});

test("a sized scale whose estimate has no basis leaves the basis out", async () => {
  const sized = DRAFTED.sheet.blocks.find((entry) => entry.step === "scale").sizing;
  const { element } = await openSheet({ view: withBlock(DRAFTED, "scale", { sizing: { ...sized, sd_basis: "" } }) });
  const scale = text(block(element, "scale"));
  assert.match(scale, /按 AI 估计的标准差 0\.05/);
  assert.doesNotMatch(scale, /AI 的依据/);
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

// --- the checks and the save ---------------------------------------------------------------------------

const savedAt = (seq) => ({ ...DRAFTED, saved: [{ protocol_id: READY.protocol_id, version: 1, digest: "d", edited: [], seq }] });
const SAVE_ANSWERS = { "/protocols": () => ({ protocol_id: READY.protocol_id, version: 1 }), [SAVED_PATH]: () => savedAt(30) };
const NOT_READY = { ...READY, ready: false, problems: ["Variable air_temperature is not in the catalog"], problem_steps: ["measures"] };
const footOf = (root) => byClass(root, "guide-sheet-foot")[0];
const foldOf = (root) => byClass(root, "guide-full-form")[0];
const saveButton = (root) => byClass(root, "guide-save")[0];
const pathsOf = (ctx) => posts(ctx).map((call) => call.path);
const staleView = () => DRAFTED.sheet.blocks.reduce((view, entry) => (entry.origin === "draft" ? withBlock(view, entry.step, { stale: true }) : view), withDraft(DRAFTED, { stale: true }));

test("saving accepts the draft, saves the protocol and records it, in that order", async () => {
  const { element, ctx } = await openSheet({ answers: SAVE_ANSWERS });
  const save = saveButton(element);
  assert.equal(save.textContent, "保存协议");
  assert.equal(save.disabled, false);
  await click(save);
  assert.deepEqual(
    posts(ctx).map((call) => `${call.method} ${call.path}`),
    [`POST ${ACCEPT_PATH}`, "POST /protocols", `POST ${SAVED_PATH}`],
  );
  assert.deepEqual(posts(ctx)[0].body, {});
  assert.equal(posts(ctx)[1].body.protocol.id, READY.protocol.id, "the protocol the form builds from the review");
  assert.deepEqual(posts(ctx)[2].body, { protocol_id: READY.protocol_id, version: 1 });
  assert.equal(byClass(element, "guide-make-round").length, 1, "the page moves on to the round step");
});

test("the save button waits for every check", async () => {
  const { element, ctx } = await openSheet({ review: NOT_READY });
  const save = saveButton(element);
  assert.equal(save.disabled, true);
  const why = byClass(footOf(element), "guide-save-why")[0];
  assert.match(text(why), /上面的检查还没有全部通过/);
  assert.equal(save.getAttribute("aria-describedby"), why.getAttribute("id"));
  assert.match(text(footOf(element)), /Variable air_temperature is not in the catalog/);
  assert.doesNotMatch(text(foldOf(element)), /air_temperature/, "the problems are listed outside the fold");
  assert.equal(byTag(foldOf(element), "form").length, 0, "no form to save while a check fails");
  assert.match(text(foldOf(element)), /上面的检查还没有全部通过/, "the fold says why");
  await click(save);
  assert.equal(posts(ctx).length, 0);
});

test("a stale draft cannot be saved until it is drafted again or confirmed", async () => {
  const { element, ctx } = await openSheet({ view: staleView(), answers: { [DRAFT_PATH]: () => DRAFTED } });
  assert.equal(saveButton(element).disabled, true, "the review is ready, but a block is stale");
  assert.match(text(byClass(footOf(element), "guide-save-why")[0]), /有块是按旧问题起草的：请重新起草，或者逐块点“改”确认/);
  assert.equal(byTag(foldOf(element), "form").length, 0, "no form whose own button would get round the block");
  assert.match(text(foldOf(element)), /有块是按旧问题起草的/, "the fold says why");
  await click(saveButton(element));
  assert.equal(posts(ctx).length, 0);
  await click(byClass(statusOf(element), "guide-draft-button")[0]);
  assert.equal(saveButton(element).disabled, false, "drafted again for the new question");
  assert.equal(byClass(footOf(element), "guide-save-why").length, 0);
  assert.equal(byTag(foldOf(element), "form").length, 1, "the form is back");
  const confirmed = withBlock(DRAFTED, "crop", { origin: "chosen", source: "model", stale: false });
  const other = await openSheet({ view: withBlock(confirmed, "measures", { stale: false }) });
  assert.equal(saveButton(other.element).disabled, false, "no block shows a stale draft");
  const one = await openSheet({ view: withBlock(DRAFTED, "scale", { stale: true }), lang: "en" });
  assert.equal(saveButton(one.element).disabled, true, "one stale block is enough");
  assert.match(text(footOf(one.element)), /Some blocks were drafted for the earlier question/);
});

test("the full protocol form is folded away and saves the same way", async () => {
  const main = await openSheet({ answers: SAVE_ANSWERS });
  await click(saveButton(main.element));
  const { element, ctx } = await openSheet({ answers: SAVE_ANSWERS });
  const fold = foldOf(element);
  assert.equal(fold.localName, "details");
  assert.equal(fold.hasAttribute("open"), false, "folded at first");
  assert.equal(byTag(fold, "summary")[0].textContent, "查看完整协议表单");
  assert.equal(byTag(footOf(element), "form").length, 1, "the one form at the foot is the folded one");
  fold.open = true;
  await submit(fold);
  assert.deepEqual(pathsOf(ctx), [ACCEPT_PATH, "/protocols", SAVED_PATH]);
  assert.deepEqual(posts(ctx)[1].body, posts(main.ctx)[1].body, "the same protocol either way");
});

test("a refused accept stops the save and says why", async () => {
  const refuse = () => {
    throw new ApiError(409, "state", "the draft is for an older question", [], { reason: "guide_draft_stale" });
  };
  const { element, ctx } = await openSheet({ answers: { ...SAVE_ANSWERS, [ACCEPT_PATH]: refuse } });
  await click(saveButton(element));
  assert.deepEqual(pathsOf(ctx), [ACCEPT_PATH], "nothing is saved after the refusal");
  const refusal = byClass(footOf(element), "guide-save-refusal")[0];
  assert.equal(refusal.hidden, false);
  assert.match(text(refusal), /研究问题改过了，这份草稿是按旧问题写的。请重新起草，或者逐块确认。/);
  assert.equal(foldOf(element).hasAttribute("open"), false, "said beside the button; the form stays folded");
  assert.ok(saveButton(element), "the button stays for another try");
});

test("a protocol the server refuses is said beside the button too", async () => {
  const refuse = () => {
    throw new ApiError(422, "param", "refused by the server");
  };
  const { element, ctx } = await openSheet({ answers: { ...SAVE_ANSWERS, "/protocols": refuse } });
  await click(saveButton(element));
  assert.deepEqual(pathsOf(ctx), [ACCEPT_PATH, "/protocols"]);
  assert.equal(byClass(footOf(element), "guide-save-refusal")[0].hidden, false);
});

test("a save the guide could not note replaces the button with what is saved and a retry", async () => {
  let tries = 0;
  const saved = () => {
    tries += 1;
    if (tries === 1) throw new ApiError(500, null, "down");
    return savedAt(30);
  };
  const { element, ctx } = await openSheet({ answers: { ...SAVE_ANSWERS, [SAVED_PATH]: saved } });
  await click(saveButton(element));
  assert.equal(saveButton(element), undefined, "no second save of the same protocol");
  assert.equal(foldOf(element), undefined);
  assert.match(text(footOf(element)), /协议已保存为/);
  await click(byClass(footOf(element), "guide-retry")[0]);
  assert.deepEqual(pathsOf(ctx), [ACCEPT_PATH, "/protocols", SAVED_PATH, SAVED_PATH]);
  assert.equal(byClass(element, "guide-make-round").length, 1);
});

test("a carried script hash is shown outside the fold and kept by the save button", async () => {
  const hash = "a".repeat(64);
  const review = { ...READY, protocol: { ...READY.protocol, analysis: { ...READY.protocol.analysis, script_sha256: hash } } };
  const { element, ctx } = await openSheet({ review, answers: SAVE_ANSWERS });
  const box = named(footOf(element), "keep_script_hash")[0];
  assert.equal(box.checked, true);
  assert.equal(named(foldOf(element), "keep_script_hash").length, 0, "not hidden in the fold");
  await click(saveButton(element));
  assert.equal(posts(ctx)[1].body.protocol.analysis.script_sha256, hash);
});

test("a missing block in the checks opens that block in place", async () => {
  const review = { ...READY, protocol: null, ready: false, missing: ["crop"] };
  const { element, ctx } = await openSheet({ review });
  const link = byClass(footOf(element), "guide-missing-step")[0];
  assert.equal(link.textContent, "作物");
  await click(link);
  assert.equal(byClass(slotOf(element, "crop"), "guide-card").length, 1);
  assert.equal(posts(ctx).length, 0);
});

test("a form value the browser refuses unfolds the form so it can be seen", async () => {
  const { element } = await openSheet();
  const fold = foldOf(element);
  byTag(fold, "form")[0].dispatchEvent(new Event("invalid"));
  assert.equal(fold.hasAttribute("open"), true);
});

test("the foot waits for the question", async () => {
  const { element, ctx } = await openSheet({ view: fresh() });
  assert.equal(text(footOf(element)), "");
  assert.ok(!ctx.api.calls.some((call) => call.path.endsWith("/review")), "no review is composed before the question");
});

// A session saved after its last choice, every block a choice: accept turned the draft into choices before the save.
function savedChosen(savedSeq) {
  const steps = DRAFTED.steps.map((entry, i) => ({ step: entry.step, status: "done", chosen: { step: entry.step, answer: {}, source: "model", option_ids: [], seq: 10 + i } }));
  const blocks = DRAFTED.sheet.blocks.map((entry, i) => ({ ...entry, answer: entry.answer || { treatments: [] }, origin: "chosen", source: "model", seq: 10 + i, gap: null, reason: "", suggestion: null }));
  return { ...DRAFTED, steps, sheet: { ...DRAFTED.sheet, blocks }, saved: [{ protocol_id: READY.protocol_id, version: 1, digest: "d", edited: [], seq: savedSeq }] };
}
const chosenAgain = (view, step, seq) => withBlock({ ...view, steps: view.steps.map((entry) => (entry.step === step ? { ...entry, chosen: { ...entry.chosen, source: "own", seq } } : entry)) }, step, { source: "own", seq });

test("a protocol saved with nothing changed since is not saved again as a new version", async () => {
  const answers = { ...SAVE_ANSWERS, [`${SESSION_PATH}/steps/analysis/choose`]: () => chosenAgain(savedChosen(40), "analysis", 50) };
  const { element, ctx } = await openSheet({ view: savedChosen(40), answers, files: { "guide-options-analysis.json": ANALYSIS_OPTIONS } });
  await click(byClass(element, "guide-change-protocol")[0]);
  const save = saveButton(element);
  assert.equal(save.disabled, true);
  assert.match(text(byClass(footOf(element), "guide-save-why")[0]), /已保存为协议 2，第 1 版，之后没有改动。先改一块，再保存新版本。/);
  assert.equal(byTag(foldOf(element), "form").length, 0, "no form whose own button would save the same protocol again");
  assert.match(text(foldOf(element)), /之后没有改动/);
  await click(save);
  assert.equal(posts(ctx).length, 0, "nothing is posted");
  await click(editButton(element, "analysis"));
  await submit(slotOf(element, "analysis"));
  assert.deepEqual(pathsOf(ctx), [`${SESSION_PATH}/steps/analysis/choose`]);
  assert.equal(saveButton(element).disabled, false, "a block changed since the save");
  assert.equal(byTag(foldOf(element), "form").length, 1);
  const en = await openSheet({ view: savedChosen(40), lang: "en" });
  await click(byClass(en.element, "guide-change-protocol")[0]);
  assert.match(text(footOf(en.element)), /nothing has changed since\. Change a block first to save a new version\./);
});

test("a saved protocol can be changed: the round step opens the sheet again and sends nothing", async () => {
  const answers = { ...SAVE_ANSWERS, [SAVED_PATH]: () => savedAt(40) };
  const { element, ctx } = await openSheet({ view: savedAt(30), answers });
  assert.equal(byClass(element, "guide-block").length, 0);
  const change = byClass(element, "guide-change-protocol")[0];
  assert.equal(change.textContent, "修改协议");
  await click(change);
  assert.equal(byClass(element, "guide-block").length, 6, "the sheet of the same session");
  assert.equal(byClass(element, "guide-make-round").length, 0);
  assert.equal(posts(ctx).length, 0, "nothing is posted");
  await click(saveButton(element));
  assert.deepEqual(pathsOf(ctx), [ACCEPT_PATH, "/protocols", SAVED_PATH]);
  assert.equal(byClass(element, "guide-make-round").length, 1, "the next version saved, the round step again");
  const en = await openSheet({ view: savedAt(30), lang: "en" });
  assert.equal(byClass(en.element, "guide-change-protocol")[0].textContent, "Change the protocol");
});

// --- the catalog gap ------------------------------------------------------------------------------------

const SPAD = { id: "leaf_spad", kind: "manual", label_zh: "叶绿素相对含量", label_en: "Leaf chlorophyll (SPAD)", quantity: "score", unit: "1", method: "SPAD-502 读三次取平均", min: 0, max: 80 };
const GAP_DRAFT = "d-ok";
const gapView = (extra = {}, proposals = []) => {
  const gap = { ...emptyBlock("measures"), gap: "叶绿素 SPAD", entries: [SPAD], entries_dropped: [{ id: "x", problem: "id: duplicate" }], draft: GAP_DRAFT, ...extra };
  const view = withBlock(DRAFTED, "measures", gap);
  return { ...view, sheet: { ...view.sheet, proposals } };
};
const proposalOf = (state, extra = {}) => ({ id: "cprop_1", entry: SPAD, proposed_by: "operator:alice", drafted_by: "model:guide", at: 1800000400, state, conflict: null, review: null, withdrawal: null, can_review: false, can_withdraw: false, guide_session_id: "guide-1", project_id: "p", ...extra });
const catalogCalls = (ctx) => posts(ctx).filter((call) => call.path === "/catalog/proposals");
const buttonNamed = (root, label) => byTag(root, "button").find((el) => el.textContent === label);

test("a measures gap lists drafted entries with a propose button", async () => {
  const { element } = await openSheet({ view: gapView() });
  const measures = block(element, "measures");
  assert.match(text(measures), /目录里没有“叶绿素 SPAD”/);
  assert.match(text(measures), /leaf_spad/);
  assert.match(text(measures), /叶绿素相对含量 \/ Leaf chlorophyll \(SPAD\)/);
  assert.match(text(measures), /有 1 个起草的条目不能用/);
  assert.ok(buttonNamed(measures, "提议"));
  assert.ok(buttonNamed(measures, "自己填一个"));
  assert.doesNotMatch(text(measures), /id: duplicate/);
});

test("proposing a drafted entry posts it with from_draft, the session and the draft it came from", async () => {
  const { element, ctx } = await openSheet({ view: gapView() });
  await click(buttonNamed(block(element, "measures"), "提议"));
  const form = byTag(block(element, "measures"), "form")[0];
  assert.equal(named(form, "id")[0].value, "leaf_spad");
  assert.equal(named(form, "quantity")[0].value, "score");
  assert.ok(ctx.api.calls.some((call) => call.method === "GET" && call.path === "/catalog"), "the quantities are read when the form opens");
  await submit(block(element, "measures"));
  const [call] = catalogCalls(ctx);
  assert.equal(call.body.from_draft, true);
  assert.equal(call.body.guide_session_id, "guide-1");
  assert.equal(call.body.draft_id, GAP_DRAFT);
  assert.equal(call.body.id, "leaf_spad");
  assert.equal(call.body.max, 80);
  assert.ok(ctx.api.calls.filter((c) => c.method === "GET" && c.path === SESSION_PATH).length >= 2, "the session is read again");
});

test("filling one in yourself starts empty and is not marked as drafted", async () => {
  const { element, ctx } = await openSheet({ view: gapView() });
  await click(buttonNamed(block(element, "measures"), "自己填一个"));
  const form = byTag(block(element, "measures"), "form")[0];
  assert.equal(named(form, "id")[0].value, "");
  change(named(form, "id")[0], "own_entry");
  change(named(form, "label_zh")[0], "自测");
  change(named(form, "label_en")[0], "Own");
  change(named(form, "quantity")[0], "mass");
  change(named(form, "unit")[0], "g");
  change(named(form, "method")[0], "称重");
  await submit(block(element, "measures"));
  const [call] = catalogCalls(ctx);
  assert.equal(call.body.from_draft, false);
  assert.equal(call.body.draft_id, undefined, "no draft is named");
  assert.equal(call.body.min, null);
});

test("a field problem from the server shows under that field in the page's words", async () => {
  const problems = [{ field: "unit", code: "unit_alias", message: "use Cel", expected: "Cel" }, { field: "id", code: "brand_new_code", message: "the server's own words" }];
  const refuse = () => {
    throw new ApiError(422, "denied", "refused", [], { reason: "catalog_proposal_invalid", params: { problems } });
  };
  const { element } = await openSheet({ view: gapView(), answers: { "/catalog/proposals": refuse } });
  await click(buttonNamed(block(element, "measures"), "提议"));
  await submit(block(element, "measures"));
  const errors = byClass(block(element, "measures"), "field-error").filter((el) => el.textContent);
  assert.deepEqual(errors.map((el) => el.textContent), ["the server's own words", "请写成标准的单位写法：Cel"]);
  assert.doesNotMatch(text(block(element, "measures")), /unit_alias|brand_new_code/);
  const en = await openSheet({ view: gapView(), answers: { "/catalog/proposals": refuse }, lang: "en" });
  await click(buttonNamed(block(en.element, "measures"), "Propose"));
  await submit(block(en.element, "measures"));
  const unit = byClass(block(en.element, "measures"), "field-error").find((el) => /unit/.test(el.textContent));
  assert.equal(unit.textContent, "Write the unit in its standard form: Cel");
});

const PHOTOPERIOD = { id: "photoperiod", kind: "factor", label_zh: "光周期", label_en: "Photoperiod", quantity: "duration", unit: "h/d", min: 0, max: 24, method: "灯每天开的小时数", applies_channel: "light", applies_measure: "daily_hours" };
const FACTOR_QUANTITIES = { "GET /catalog": () => ({ quantities: ["duration", "level", "score"] }) };
const factorView = (extra = {}, proposals = []) => {
  const view = withBlock(DRAFTED, "treatments", { ...emptyBlock("treatments"), gap: "光周期", entries: [PHOTOPERIOD], draft: GAP_DRAFT, ...extra });
  return { ...view, sheet: { ...view.sheet, proposals } };
};

test("a treatments gap lists the drafted factors with a propose button", async () => {
  const { element, ctx } = await openSheet({ view: factorView(), answers: FACTOR_QUANTITIES });
  const treatments = block(element, "treatments");
  assert.match(text(treatments), /photoperiod/);
  assert.match(text(treatments), /光周期 \/ Photoperiod/);
  assert.match(text(treatments), /每天小时数/, "the measure is named on its own");
  assert.match(text(treatments), /灯光/, "and so is the channel");
  assert.doesNotMatch(text(treatments), /要等“人工施加的处理”/);
  await click(buttonNamed(treatments, "提议"));
  const form = byTag(treatments, "form")[0];
  assert.equal(named(form, "applies_channel")[0].value, "light");
  assert.equal(named(form, "applies_measure")[0].value, "daily_hours");
  await submit(treatments);
  const [call] = catalogCalls(ctx);
  assert.equal(call.body.kind, "factor");
  assert.equal(call.body.applies_channel, "light");
  assert.equal(call.body.applies_measure, "daily_hours");
  assert.equal(call.body.from_draft, true);
  assert.equal(call.body.draft_id, GAP_DRAFT);
  const en = await openSheet({ view: factorView(), lang: "en" });
  assert.match(text(block(en.element, "treatments")), /Hours per day/);
  assert.match(text(block(en.element, "treatments")), /Light/);
});

test("a treatments gap shows only the factor proposals and picks its own step", async () => {
  const manual = proposalOf("confirmed", { id: "cprop_m" });
  const factor = proposalOf("confirmed", { id: "cprop_f", entry: PHOTOPERIOD });
  const { element, ctx } = await openSheet({ view: factorView({}, [manual, factor]) });
  const treatments = block(element, "treatments");
  const rows = byClass(treatments, "guide-gap-proposal").map((el) => el.getAttribute("data-proposal"));
  assert.deepEqual(rows, ["cprop_f"]);
  assert.ok(buttonNamed(treatments, "重新起草处理"));
  assert.equal(buttonNamed(treatments, "重新起草测量"), undefined);
  await click(buttonNamed(treatments, "自己选"));
  const reads = ctx.api.calls.filter((call) => call.method === "GET" && call.path.startsWith(`${SESSION_PATH}/steps/`)).map((call) => call.path);
  assert.deepEqual(reads, [`${SESSION_PATH}/steps/treatments`], "the treatments step was opened, not the measures");
  assert.deepEqual(byClass(block(element, "measures"), "guide-gap-proposal").map((el) => el.getAttribute("data-proposal")), ["cprop_m"], "a factor proposal is not a measure");
});

test("a confirmed proposal offers to draft the measures again or to pick them", async () => {
  const pending = await openSheet({ view: gapView({}, [proposalOf("pending")]) });
  assert.equal(buttonNamed(block(pending.element, "measures"), "重新起草测量"), undefined);
  const { element, ctx } = await openSheet({ view: gapView({}, [proposalOf("confirmed", { review: { decision: "confirmed", reviewer: "admin", note: "", at: 1800000500 } })]) });
  const measures = block(element, "measures");
  assert.match(text(measures), /已生效/);
  assert.ok(buttonNamed(measures, "自己选"));
  await click(buttonNamed(measures, "重新起草测量"));
  assert.ok(posts(ctx).some((call) => call.path === DRAFT_PATH));
});

test("a released proposal offers them too, and a withdrawable one offers withdraw", async () => {
  const released = await openSheet({ view: gapView({}, [proposalOf("released")]) });
  assert.ok(buttonNamed(block(released.element, "measures"), "自己选"));
  const open = await openSheet({ view: gapView({}, [proposalOf("pending", { can_withdraw: true })]), lang: "en" });
  assert.ok(buttonNamed(block(open.element, "measures"), "Withdraw"));
  assert.equal(buttonNamed(block(open.element, "measures"), "Confirm"), undefined);
});

const statusLine = (root, id) => byClass(byClass(root, "guide-gap-entry").find((el) => el.getAttribute("data-entry") === id), "guide-gap-status")[0].textContent;
const drafted = (root, id) => byClass(root, "guide-gap-entry").find((el) => el.getAttribute("data-entry") === id);

test("an open propose form survives the sheet being drawn again, typing and all, until it is cancelled", async () => {
  const { element } = await openSheet({ view: gapView() });
  await click(buttonNamed(block(element, "measures"), "提议"));
  change(named(block(element, "measures"), "method")[0], "SPAD-502 在第三片叶读五次");
  await click(buttonNamed(block(element, "measures"), "自己填一个"));
  change(named(byClass(block(element, "measures"), "guide-gap-form")[1], "id")[0], "own_entry");
  await click(editButton(element, "crop"));
  assert.equal(byClass(slotOf(element, "crop"), "guide-card").length, 1, "another block's card opened and the sheet was drawn again");
  const [mine, own] = byClass(block(element, "measures"), "guide-gap-form").map((holder) => byTag(holder, "form")[0]);
  assert.equal(named(mine, "method")[0].value, "SPAD-502 在第三片叶读五次");
  assert.equal(named(mine, "id")[0].value, "leaf_spad");
  assert.equal(named(own, "id")[0].value, "own_entry");
  await click(buttonNamed(block(element, "measures"), "提议"));
  assert.equal(named(byTag(block(element, "measures"), "form")[0], "method")[0].value, "SPAD-502 在第三片叶读五次", "pressing Propose again keeps the open form");
  await click(buttonNamed(mine, "取消"));
  await click(byClass(slotOf(element, "crop"), "guide-editor-cancel")[0]);
  assert.equal(byTag(drafted(element, "leaf_spad"), "form").length, 0, "a cancelled form stays closed when the sheet is drawn again");
  assert.equal(byTag(block(element, "measures"), "form").length, 1, "the other form is still open");
});

test("a sent proposal closes its form for good", async () => {
  const { element } = await openSheet({ view: gapView() });
  await click(buttonNamed(block(element, "measures"), "提议"));
  await submit(block(element, "measures"));
  assert.equal(byTag(block(element, "measures"), "form").length, 0);
  await click(editButton(element, "crop"));
  assert.equal(byTag(block(element, "measures"), "form").length, 0);
});

test("each drafted entry shows the state of its proposal and cannot be proposed twice", async () => {
  const none = await openSheet({ view: gapView() });
  assert.equal(statusLine(none.element, "leaf_spad"), "状态：—");
  assert.ok(buttonNamed(drafted(none.element, "leaf_spad"), "提议"));
  const pending = await openSheet({ view: gapView({}, [proposalOf("pending")]) });
  assert.equal(statusLine(pending.element, "leaf_spad"), "状态：待确认");
  assert.equal(buttonNamed(drafted(pending.element, "leaf_spad"), "提议"), undefined, "no second proposal while one waits");
  const confirmed = await openSheet({ view: gapView({}, [proposalOf("rejected", { id: "cprop_0" }), proposalOf("confirmed")]), lang: "en" });
  assert.equal(statusLine(confirmed.element, "leaf_spad"), "Status: In effect");
  assert.equal(buttonNamed(drafted(confirmed.element, "leaf_spad"), "Propose"), undefined);
  const rejected = await openSheet({ view: gapView({}, [proposalOf("rejected")]) });
  assert.equal(statusLine(rejected.element, "leaf_spad"), "状态：已驳回");
  assert.ok(buttonNamed(drafted(rejected.element, "leaf_spad"), "提议"), "a rejected entry may be proposed again");
});

test("drafting the measures again is offered only when the draft button is", async () => {
  const confirmed = [proposalOf("confirmed")];
  const ready = await openSheet({ view: gapView({}, confirmed) });
  assert.ok(buttonNamed(block(ready.element, "measures"), "重新起草测量"));
  const running = gapView({}, confirmed);
  const drafting = await openSheet({ view: { ...running, sheet: { ...running.sheet, drafting: true } } });
  assert.equal(buttonNamed(block(drafting.element, "measures"), "重新起草测量"), undefined, "not while a draft is on its way");
  assert.ok(buttonNamed(block(drafting.element, "measures"), "自己选"));
  const noModel = await openSheet({ view: { ...running, sheet: { ...running.sheet, model: false } } });
  assert.equal(buttonNamed(block(noModel.element, "measures"), "重新起草测量"), undefined);
});

test("a conflict that kept the local entry counts as in effect, one that left it out does not", async () => {
  const conflict = (clash) => proposalOf("conflict", { conflict: { clash, local_digest: "a".repeat(64), packaged_digest: null, detail: "" } });
  const kept = await openSheet({ view: gapView({}, [conflict("alias")]) });
  assert.ok(buttonNamed(block(kept.element, "measures"), "自己选"));
  assert.equal(buttonNamed(drafted(kept.element, "leaf_spad"), "提议"), undefined);
  const left = await openSheet({ view: gapView({}, [conflict("invalid")]) });
  assert.equal(buttonNamed(block(left.element, "measures"), "自己选"), undefined);
  assert.match(text(block(left.element, "measures")), /未生效/);
  assert.ok(buttonNamed(drafted(left.element, "leaf_spad"), "提议"));
});

test("a form with no quantities to choose from says the catalog could not be read", async () => {
  const { element } = await openSheet({ view: gapView(), answers: { "GET /catalog": () => ({}) } });
  await click(buttonNamed(block(element, "measures"), "提议"));
  assert.match(text(byTag(block(element, "measures"), "form")[0]), /没能读取目录/);
  const fine = await openSheet({ view: gapView() });
  await click(buttonNamed(block(fine.element, "measures"), "提议"));
  assert.doesNotMatch(text(byTag(block(fine.element, "measures"), "form")[0]), /没能读取目录/);
});
