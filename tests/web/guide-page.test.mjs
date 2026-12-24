// The cards of the guide's six answer steps (pages/guide-steps.js), opened through stepCard as the one-page
// draft opens them. A card sends exactly what the server's choose route takes; it never invents an answer.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { clearDrafts } from "../../src/growbridge/web/workbench/drafts.js";
import { ApiError } from "../../src/growbridge/web/workbench/api.js";
import { stepCard } from "../../src/growbridge/web/workbench/pages/guide-steps.js";
import { bindFormContext } from "../../src/growbridge/web/workbench/ui/forms.js";
import { visibleText } from "./support/leaks.mjs";
import { FIXTURES, renderPage, testCtx } from "./support/render-page.mjs";

afterEach(() => clearDrafts());

const BASE = FIXTURES["guide-session.json"];
const SESSION_PATH = "/guide/sessions/guide-1";
const settle = () => new Promise((resolve) => setImmediate(resolve));
const flush = async () => {
  for (let i = 0; i < 6; i += 1) await settle();
};
const find = (node, match) => [...(match(node) ? [node] : []), ...[...(node.children || [])].flatMap((child) => find(child, match))];
const byTag = (node, tag) => find(node, (el) => el.localName === tag);
const byClass = (node, name) => find(node, (el) => el.classList && el.classList.contains(name));
const named = (node, name) => find(node, (el) => el.getAttribute && el.getAttribute("name") === name);
const change = (input, value) => {
  input.value = value;
  input.dispatchEvent(new Event("input"));
  input.dispatchEvent(new Event("change"));
};
// A radio or a check box, chosen by its name and value.
const pick = (root, name, value) => {
  const input = named(root, name).find((el) => el.getAttribute("value") === value);
  assert.ok(input, `${name}=${value}`);
  input.checked = true;
  input.dispatchEvent(new Event("change"));
};
const submit = async (root) => {
  byTag(byClass(root, "guide-card")[0], "form")[0].dispatchEvent(new Event("submit", { cancelable: true }));
  await flush();
};
const text = (root) => visibleText(root);

const ANSWERS = {
  question: { question: "Does more light speed up growth?", hypothesis: "" },
  crop: { crop: "Lettuce", crop_taxon: "NCBITaxon:4236" },
  treatments: {
    treatments: [
      { id: "control", name: "Light 40", description: "", factors: { light: 40 } },
      { id: "high", name: "Light 70", description: "", factors: { light: 70 } },
    ],
    control_treatment_id: "control",
  },
  measures: { variables: ["canopy_area_growth"], primary_endpoint: "canopy_area_growth" },
  analysis: { target_effect: 0.15, method: "paired_block", exclusion_rules: [], max_missing_fraction: 0.2, max_deviation_fraction: 0.1 },
  scale: { layout: "series", blocks: 3, units: ["tent-1"], stages: ["vegetative"], experimental_unit: "tent" },
};

// A session view: the steps in `done` answered (with their source and status when given), the rest pending.
function session(done = [], { source = {}, status = {}, answers = {} } = {}) {
  const steps = BASE.steps.map(({ step }, index) =>
    done.includes(step)
      ? { step, status: status[step] || "done", chosen: { step, answer: answers[step] || ANSWERS[step], source: source[step] || "own", option_ids: [], seq: index + 2 } }
      : { step, status: "pending", chosen: null },
  );
  return { ...BASE, steps };
}
const option = (id, zh, en, value) => ({ id, value, label_zh: zh, label_en: en });
const OPTIONS = {
  treatments: { step: "treatments", options: [option("light", "光照", "Light", { factor: "light", unit: "%" })], defaults: {} },
  measures: {
    step: "measures",
    options: [
      option("canopy_area_growth", "冠层面积增长", "Canopy area growth", { variable: "canopy_area_growth", kind: "manual", unit: "cm2" }),
      option("air_temperature", "气温", "Air temperature", { variable: "air_temperature", kind: "sensor", unit: "C" }),
    ],
    defaults: {},
  },
  analysis: {
    step: "analysis",
    options: [option("paired_block", "配对区组", "Paired blocks", { method: "paired_block" }), option("two_group", "两组比较", "Two groups", { method: "two_group" })],
    defaults: { max_missing_fraction: 0.2, max_deviation_fraction: 0.1 },
  },
  scale: {
    step: "scale",
    options: [option("series", "连续轮次", "Run in series", { layout: "series" }), option("tents", "多帐篷并行", "Side by side in tents", { layout: "tents" })],
    defaults: { randomization_seed: 417978402, experimental_unit: "tent" },
  },
};
const ALL = ["question", "crop", "treatments", "measures", "analysis", "scale"];
const BEFORE = Object.fromEntries(ALL.map((step, index) => [step, ALL.slice(0, index)]));

// The card of `step` once the steps before it are done (or for `view`), with its options as the server lists
// them. `chosen` collects what the card tells onChosen: the view, and `stay` when it keeps the person there.
async function open(step, { done = BEFORE[step], files = {}, answers = {}, lang = "zh", view } = {}) {
  const ctx = testCtx({ lang, answers, fixtures: files });
  bindFormContext(ctx);
  const options = files[`guide-options-${step}.json`] || OPTIONS[step] || FIXTURES[`guide-options-${step}.json`];
  const chosen = [];
  const onChosen = (given, { stay = false } = {}) => chosen.push({ view: given, stay });
  const element = stepCard(ctx, { session: view || session(done), step, options, onChosen });
  return { element, ctx, chosen };
}
const chooseCalls = (ctx, step) => ctx.api.calls.filter((call) => call.method === "POST" && call.path === `${SESSION_PATH}/steps/${step}/choose`);
const answering = (step, view) => ({ [`${SESSION_PATH}/steps/${step}/choose`]: () => view });

test("choosing a listed crop sends its option id", async () => {
  const { element, ctx } = await open("crop", { answers: answering("crop", session(["question", "crop"], { source: { crop: "system" } })) });
  pick(element, "crop", "lettuce");
  await submit(element);
  const [call] = chooseCalls(ctx, "crop");
  assert.deepEqual(call.body.option_ids, ["lettuce"]);
  assert.equal(call.body.answer.crop_taxon, FIXTURES["guide-options-crop.json"].options[0].value.crop_taxon);
  assert.equal(call.body.answer.crop, "Lettuce");
});

test("a crop outside the table is typed, with the NCBI lookup opening in a new tab", async () => {
  const { element, ctx } = await open("crop", { answers: answering("crop", session(["question", "crop"])) });
  pick(element, "crop", "__other__");
  change(named(element, "crop_name")[0], "Rocket");
  change(named(element, "crop_taxon")[0], "NCBITaxon:3707");
  const link = byTag(element, "a").find((a) => a.getAttribute("href") === "https://www.ncbi.nlm.nih.gov/taxonomy");
  assert.ok(link);
  assert.equal(link.getAttribute("target"), "_blank");
  assert.match(link.getAttribute("rel"), /noopener/);
  await submit(element);
  const [call] = chooseCalls(ctx, "crop");
  assert.deepEqual(call.body, { answer: { crop: "Rocket", crop_taxon: "NCBITaxon:3707" }, option_ids: [] });
});

test("the crop card shows the cultivar and the batch, and sends them", async () => {
  const { element, ctx } = await open("crop", { answers: answering("crop", session(["question", "crop"])) });
  assert.match(text(element), /品种/);
  assert.match(text(element), /批次/);
  pick(element, "crop", "lettuce");
  change(named(element, "cultivar")[0], "Butterhead");
  change(named(element, "batch")[0], "B-7");
  await submit(element);
  assert.deepEqual(chooseCalls(ctx, "crop")[0].body, { answer: { crop: "Lettuce", crop_taxon: "NCBITaxon:4236", cultivar: "Butterhead", batch: "B-7" }, option_ids: ["lettuce"] });
  const en = await open("crop", { lang: "en" });
  assert.match(text(en.element), /Cultivar/);
  assert.match(text(en.element), /Batch/);
});

test("a reopened crop step shows the cultivar and the batch it was given", async () => {
  const answer = { crop: "Lettuce", crop_taxon: "NCBITaxon:4236", cultivar: "Butterhead", batch: "B-7" };
  const view = session(ALL, { status: { crop: "needs_review" }, answers: { crop: answer } });
  const { element } = await open("crop", { view });
  assert.equal(named(element, "cultivar")[0].value, "Butterhead");
  assert.equal(named(element, "batch")[0].value, "B-7");
});

test("the crop names follow the language of the page", async () => {
  const zh = await open("crop", { lang: "zh" });
  assert.match(text(zh.element), /生菜/);
  const en = await open("crop", { lang: "en" });
  assert.match(text(en.element), /Lettuce/);
});

test("the question step sends both texts", async () => {
  const { element, ctx, chosen } = await open("question", { answers: answering("question", session(["question"])) });
  change(named(element, "question")[0], "Does more light speed up growth?");
  await submit(element);
  assert.deepEqual(chooseCalls(ctx, "question")[0].body, { answer: ANSWERS.question, option_ids: [] });
  assert.equal(chosen.length, 1, "the new view is handed on");
});

test("a card given a draft reference sends it with the answer, and a label for its button", async () => {
  const suggestion = { draft: "d-0a1b2c3d4e5f", seq: 9 };
  const ctx = testCtx({ answers: answering("question", session(["question"])) });
  bindFormContext(ctx);
  const element = stepCard(ctx, { session: session(), step: "question", options: FIXTURES["guide-options-question.json"], onChosen: () => {}, suggestion, submitLabel: "起草" });
  assert.equal(byTag(element, "button").find((button) => button.getAttribute("type") === "submit").textContent, "起草");
  change(named(element, "question")[0], "Does more light speed up growth?");
  await submit(element);
  assert.deepEqual(chooseCalls(ctx, "question")[0].body, { answer: ANSWERS.question, option_ids: [], suggestion });
});

test("the treatments step sends the factor, the rows and the control", async () => {
  const { element, ctx } = await open("treatments", { answers: answering("treatments", session(["question", "crop", "treatments"])) });
  pick(element, "factor", "light");
  const [first, second] = byClass(element, "row-group-row");
  for (const [row, id, name, level] of [[first, "control", "Light 40", "40"], [second, "high", "Light 70", "70"]]) {
    change(named(row, "id")[0], id);
    change(named(row, "name")[0], name);
    change(named(row, "level")[0], level);
  }
  change(named(element, "control")[0], "control");
  await submit(element);
  assert.deepEqual(chooseCalls(ctx, "treatments")[0].body, { answer: ANSWERS.treatments, option_ids: ["light"] });
});

test("each treatment's description is on the card and is sent", async () => {
  const described = { ...ANSWERS.treatments, treatments: ANSWERS.treatments.treatments.map((row) => ({ ...row, description: `about ${row.id}` })) };
  const view = session(ALL, { status: { treatments: "needs_review" }, answers: { treatments: described } });
  const { element, ctx } = await open("treatments", { view, answers: answering("treatments", view) });
  const fields = named(element, "description");
  assert.deepEqual(fields.map((input) => input.value), ["about control", "about high"]);
  change(fields[1], "under shade cloth");
  await submit(element);
  const sent = chooseCalls(ctx, "treatments")[0].body.answer.treatments;
  assert.deepEqual(sent.map((row) => row.description), ["about control", "under shade cloth"]);
});

test("two treatments with the same ID are refused beside the field", async () => {
  const { element, ctx } = await open("treatments");
  pick(element, "factor", "light");
  for (const row of byClass(element, "row-group-row")) {
    change(named(row, "id")[0], "same");
    change(named(row, "name")[0], "x");
    change(named(row, "level")[0], "1");
  }
  change(named(element, "control")[0], "same");
  await submit(element);
  assert.equal(chooseCalls(ctx, "treatments").length, 0);
  assert.match(text(element), /两个处理用了同一个编号/);
});

test("the main outcome is chosen among the ticked hand-measured variables", async () => {
  const { element, ctx } = await open("measures", { answers: answering("measures", session(["question", "crop", "treatments", "measures"])) });
  pick(element, "variable", "air_temperature");
  pick(element, "variable", "canopy_area_growth");
  const endpoint = named(element, "endpoint")[0];
  assert.deepEqual(byTag(endpoint, "option").map((o) => o.getAttribute("value")).filter(Boolean), ["canopy_area_growth"]);
  change(endpoint, "canopy_area_growth");
  await submit(element);
  const body = chooseCalls(ctx, "measures")[0].body;
  assert.deepEqual(body.answer, { variables: ["canopy_area_growth", "air_temperature"], primary_endpoint: "canopy_area_growth" });
  assert.deepEqual(body.option_ids, ["canopy_area_growth", "air_temperature"]);
});

test("a reopened measures step keeps a variable the catalog no longer offers", async () => {
  const kept = { variables: ["canopy_area_growth", "retired_height"], primary_endpoint: "retired_height" };
  const view = session(["question", "crop", "treatments", "measures"]);
  const withOld = { ...view, steps: view.steps.map((e) => (e.step === "measures" ? { ...e, chosen: { ...e.chosen, answer: kept, option_ids: ["canopy_area_growth"] } } : e)) };
  const { element, ctx } = await open("measures", { view: withOld, answers: answering("measures", view) });
  const row = named(element, "variable").find((el) => el.getAttribute("value") === "retired_height");
  assert.ok(row && row.hasAttribute("checked"));
  assert.match(text(element), /目录里已不再提供/);
  pick(element, "variable", "canopy_area_growth");
  await submit(element);
  const body = chooseCalls(ctx, "measures")[0].body;
  assert.deepEqual(body.answer, kept);
  assert.deepEqual(body.option_ids, ["canopy_area_growth"]);
});

test("the analysis step prefills the two fractions and sends the method, effect and rules", async () => {
  const { element, ctx } = await open("analysis", { answers: answering("analysis", session(["question", "crop", "treatments", "measures", "analysis"])) });
  assert.equal(named(element, "max_missing_fraction")[0].value, "0.2");
  assert.equal(named(element, "max_deviation_fraction")[0].value, "0.1");
  pick(element, "method", "paired_block");
  change(named(element, "target_effect")[0], "0.15");
  change(named(element, "exclusion_rules")[0], "tent 3 failed\n\n");
  await submit(element);
  assert.deepEqual(chooseCalls(ctx, "analysis")[0].body, {
    answer: { ...ANSWERS.analysis, exclusion_rules: ["tent 3 failed"] },
    option_ids: ["paired_block"],
  });
});

test("a carried script hash is shown read-only on the analysis card, and sent", async () => {
  const hash = "a".repeat(64);
  const view = session(ALL, { status: { analysis: "needs_review" }, answers: { analysis: { ...ANSWERS.analysis, script_sha256: hash } } });
  const { element, ctx } = await open("analysis", { view, answers: answering("analysis", view) });
  assert.ok(byClass(element, "tech-details").some((node) => node.textContent.includes(hash)), "the hash sits in the technical details");
  assert.match(text(element), /上一版声明了分析脚本的哈希/);
  assert.equal(named(element, "script_sha256").length, 0, "not an editable field");
  await submit(element);
  assert.equal(chooseCalls(ctx, "analysis")[0].body.answer.script_sha256, hash);
});

test("an analysis without a hash shows no technical details for it", async () => {
  const { element } = await open("analysis");
  assert.equal(byClass(element, "tech-details").length, 0);
});

test("a step to recheck says so", async () => {
  const view = session(ALL, { status: { analysis: "needs_review" } });
  const { element } = await open("analysis", { view });
  assert.match(text(element), /前面改过，请重看/);
});

// The test DOM does not untick the other radios of a group, as a browser does.
function pickLayout(element, value) {
  for (const input of named(element, "layout")) input.checked = false;
  pick(element, "layout", value);
}

test("the sample-size helper fills the blocks", async () => {
  const answers = { "GET /guide/sample-size": () => ({ n: 6, design: "paired_block" }) };
  const { element, ctx } = await open("scale", { answers });
  change(named(element, "sd")[0], "0.4");
  byClass(element, "guide-estimate")[0].dispatchEvent(new Event("click"));
  await flush();
  assert.equal(named(element, "blocks")[0].value, "6");
  const read = ctx.api.calls.find((call) => call.path.startsWith("/guide/sample-size"));
  assert.equal(read.path, "/guide/sample-size?effect=0.15&sd=0.4&design=paired_block&layout=series");
});

test("a target effect below zero is estimated by its size, as the draft does", async () => {
  const view = session(BEFORE.scale, { answers: { analysis: { ...ANSWERS.analysis, target_effect: -0.15 } } });
  const { element, ctx } = await open("scale", { view, answers: { "GET /guide/sample-size": () => ({ n: 6, over_limit: false, limit: 100 }) } });
  change(named(element, "sd")[0], "0.4");
  byClass(element, "guide-estimate")[0].dispatchEvent(new Event("click"));
  await flush();
  const read = ctx.api.calls.find((call) => call.path.startsWith("/guide/sample-size"));
  assert.match(read.path, /\?effect=0\.15&/, "the route refuses an effect below zero");
  assert.equal(named(element, "blocks")[0].value, "6");
});

test("the sample-size helper fills the rounds of tents side by side", async () => {
  const answers = { "GET /guide/sample-size": () => ({ n: 18, design: "paired_block", over_limit: false, limit: 200 }) };
  const { element, ctx } = await open("scale", { answers });
  pickLayout(element, "tents");
  change(named(element, "sd")[0], "0.4");
  byClass(element, "guide-estimate")[0].dispatchEvent(new Event("click"));
  await flush();
  assert.equal(named(element, "rounds")[0].value, "18");
  assert.equal(named(element, "blocks")[0].value, "");
  const read = ctx.api.calls.find((call) => call.path.startsWith("/guide/sample-size"));
  assert.match(read.path, /&layout=tents$/);
});

test("an estimate above the layout's limit is not filled in and says what to check", async () => {
  const said = {
    zh: (limit) => `估算的数量超过引导的上限（${limit}），请检查效应和标准差是否用同一单位`,
    en: (limit) => `above the guide's limit (${limit}); check that the effect and the SD use the same unit`,
  };
  for (const lang of ["zh", "en"]) {
    for (const [layout, field, limit] of [["series", "blocks", 100], ["tents", "rounds", 200]]) {
      const answers = { "GET /guide/sample-size": () => ({ n: 78489, design: "paired_block", over_limit: true, limit }) };
      const { element } = await open("scale", { answers, lang });
      pickLayout(element, layout);
      change(named(element, field)[0], "4");
      change(named(element, "sd")[0], "1");
      byClass(element, "guide-estimate")[0].dispatchEvent(new Event("click"));
      await flush();
      assert.equal(named(element, field)[0].value, "4", `${lang} ${layout}`);
      assert.ok(text(element).includes(said[lang](limit)), `${lang} ${layout}`);
    }
  }
});

test("the standard deviation's hint and the estimate button follow the layout and the method", async () => {
  const hints = {
    paired_block: [/同一区组里，两个处理的主要终点之差.*不是单个处理的标准差/, /两个处理各取一顶帐篷，主要终点之差/],
    two_group: [/同一处理下，主要终点在各轮之间的标准差.*不是株与株之间的/, /同一处理的一顶帐篷，主要终点在各轮之间/],
  };
  for (const [method, [seriesHint, hint]] of Object.entries(hints)) {
    const view = session(BEFORE.scale, { answers: { analysis: { ...ANSWERS.analysis, method } } });
    const { element } = await open("scale", { view });
    const label = () => byClass(element, "guide-estimate")[0].textContent;
    const inSeries = () => {
      assert.match(text(element), seriesHint);
      assert.equal(label(), "估算区组数");
    };
    inSeries();
    pickLayout(element, "tents");
    assert.match(text(element), hint);
    assert.doesNotMatch(text(element), /来自以前的工作/);
    assert.equal(label(), "估算轮数");
    pickLayout(element, "series");
    inSeries();
  }
});

test("a scale opened on tents starts with the hint and the button for rounds", async () => {
  const tents = { ...ANSWERS.scale, layout: "tents", blocks: null, rounds: 6, units: ["a", "b"] };
  const { element } = await open("scale", { view: session(ALL, { answers: { scale: tents } }), lang: "en" });
  assert.match(text(element), /between one tent of each of two treatments in the same round/);
  assert.equal(byClass(element, "guide-estimate")[0].textContent, "Estimate the number of rounds");
});

test("changing the layout clears what the last estimate said", async () => {
  const { element } = await open("scale");
  byClass(element, "guide-unknown")[0].dispatchEvent(new Event("click"));
  assert.match(text(element), /按先导实验处理/);
  pickLayout(element, "tents");
  assert.doesNotMatch(text(element), /按先导实验处理/);
});

test("an estimate that arrives after the layout changed is left out", async () => {
  for (const found of [{ n: 7, over_limit: false, limit: 100 }, { n: 700, over_limit: true, limit: 100 }]) {
    let arrive = null;
    const answers = { "GET /guide/sample-size": () => new Promise((resolve) => { arrive = resolve; }) };
    const { element } = await open("scale", { answers });
    change(named(element, "sd")[0], "0.4");
    byClass(element, "guide-estimate")[0].dispatchEvent(new Event("click"));
    await flush();
    pickLayout(element, "tents");
    arrive(found);
    await flush();
    assert.equal(named(element, "blocks")[0].value, "");
    assert.equal(named(element, "rounds")[0].value, "");
    assert.doesNotMatch(text(element), /超过引导的上限/);
  }
});

test("not knowing the spread fills two blocks and says the experiment is a pilot", async () => {
  const { element } = await open("scale");
  assert.doesNotMatch(text(element), /按先导实验处理/);
  byClass(element, "guide-unknown")[0].dispatchEvent(new Event("click"));
  assert.equal(named(element, "blocks")[0].value, "2");
  assert.match(text(element), /按先导实验处理，结论会是不确定/);
});

async function fillScale(element) {
  pick(element, "layout", "series");
  change(named(element, "blocks")[0], "3");
  change(named(element, "units")[0], "tent-1");
  change(named(element, "stages")[0], "vegetative");
  await submit(element);
}

test("the scale step sends the layout, the count, the units and the stages", async () => {
  const answers = { ...answering("scale", session(ALL)), [`GET ${SESSION_PATH}/review`]: () => ({ design: [] }) };
  const { element, ctx } = await open("scale", { answers });
  await fillScale(element);
  assert.deepEqual(chooseCalls(ctx, "scale")[0].body, { answer: ANSWERS.scale, option_ids: ["series"] });
});

test("a blocking design finding keeps the person on the scale card", async () => {
  const finding = { code: "unbalanced_block", message: "Block 1 has 1 treatment.", blocking: true, variant: "", params: {} };
  const answers = {
    ...answering("scale", session(ALL)),
    [`GET ${SESSION_PATH}/review`]: () => ({ protocol: null, missing: [], problems: [], design: [finding], ready: false }),
  };
  const { element, chosen } = await open("scale", { answers });
  await fillScale(element);
  assert.deepEqual(chosen.map((told) => told.stay), [true]);
  assert.ok(byClass(element, "findings").length > 0);
  assert.match(text(byClass(element, "guide-card")[0]), /这些结果会拦住设计/);
});

test("a design with only hints lets the scale card go", async () => {
  const answers = { ...answering("scale", session(ALL)), [`GET ${SESSION_PATH}/review`]: () => ({ design: [{ code: "unbalanced_block", message: "", blocking: false }] }) };
  const { element, chosen } = await open("scale", { answers });
  await fillScale(element);
  assert.deepEqual(chosen.map((told) => told.stay), [false]);
});

test("a refused answer is shown on the card and nothing moves", async () => {
  const refuse = () => {
    throw new ApiError(422, "guide_answer_invalid", "refused");
  };
  const { element, chosen } = await open("crop", { answers: { [`${SESSION_PATH}/steps/crop/choose`]: refuse } });
  pick(element, "crop", "lettuce");
  await submit(element);
  assert.equal(chosen.length, 0);
  assert.ok(byClass(element, "form-status-error").some((box) => !box.hasAttribute("hidden")));
});

test("a saved version with no comparison does not break the page", async () => {
  const view = { ...session(["question"]), saved: [{ protocol_id: "protocol-1-b714da", version: 1, digest: "d", edited: null }] };
  const { element } = await renderPage("guide", { sessionId: "guide-1" }, { fixtures: { "guide-session.json": view } });
  await flush();
  assert.equal(byClass(element, "guide-block").length, 6);
});

const TABLE = [
  { round: 1, block: 1, unit: "tent-1", treatment_id: "control" },
  { round: 2, block: 1, unit: "tent-1", treatment_id: "high" },
  { round: 3, block: 2, unit: "tent-1", treatment_id: "control" },
  { round: 4, block: 2, unit: "tent-1", treatment_id: "high" },
];
const CARRIED_SCALE = { layout: "series", blocks: 2, rounds: 4, units: ["tent-1"], stages: ["vegetative"], experimental_unit: "tent", randomization_seed: 5, allocations: TABLE };

async function resaveScale(change_, scale = CARRIED_SCALE) {
  const view = session(ALL, { status: { scale: "needs_review" }, answers: { scale } });
  const answers = { ...answering("scale", view), [`GET ${SESSION_PATH}/review`]: () => ({ design: [] }) };
  const { element, ctx } = await open("scale", { view, answers });
  change_(element);
  await submit(element);
  return chooseCalls(ctx, "scale")[0].body.answer;
}

test("a carried allocation table is kept when nothing it was made for changed", async () => {
  assert.deepEqual(await resaveScale(() => {}), CARRIED_SCALE);
});

test("a carried allocation table is dropped when the blocks change, and the seed stays", async () => {
  const answer = await resaveScale((element) => change(named(element, "blocks")[0], "3"));
  assert.equal(answer.blocks, 3);
  assert.equal(answer.randomization_seed, 5);
  assert.equal(Object.hasOwn(answer, "allocations"), false);
  assert.equal(Object.hasOwn(answer, "rounds"), false, "the rounds are made again from the blocks");
});

test("carried counts the layout does not ask for go back only while the scale is unchanged", async () => {
  const reproducible = { layout: "series", blocks: 2, rounds: 6, units: ["tent-1"], stages: ["vegetative"], experimental_unit: "tent", randomization_seed: 5 };
  assert.deepEqual(await resaveScale(() => {}, reproducible), reproducible);
  const tents = { layout: "tents", blocks: 1, rounds: 3, units: ["a", "b"], stages: ["vegetative"], experimental_unit: "tent", randomization_seed: 5 };
  assert.deepEqual(await resaveScale(() => {}, tents), tents);
  const changed = await resaveScale((element) => change(named(element, "rounds")[0], "4"), tents);
  assert.equal(changed.rounds, 4);
  assert.equal(Object.hasOwn(changed, "blocks"), false);
  const moved = await resaveScale((element) => change(named(element, "units")[0], "a\nb\nc\nd"), reproducible);
  assert.equal(Object.hasOwn(moved, "rounds"), false);
});

test("carried counts do not go back once the treatments were chosen again after the scale", async () => {
  const reproducible = { layout: "series", blocks: 2, rounds: 6, units: ["tent-1"], stages: ["vegetative"], experimental_unit: "tent", randomization_seed: 5 };
  const view = session(ALL, { status: { scale: "needs_review" }, answers: { scale: reproducible } });
  const later = { ...view, steps: view.steps.map((e) => (e.step === "treatments" ? { ...e, chosen: { ...e.chosen, seq: 20 } } : e)) };
  const answers = { ...answering("scale", later), [`GET ${SESSION_PATH}/review`]: () => ({ design: [] }) };
  const { element, ctx } = await open("scale", { view: later, answers });
  await submit(element);
  const answer = chooseCalls(ctx, "scale")[0].body.answer;
  assert.equal(answer.blocks, 2);
  assert.equal(Object.hasOwn(answer, "rounds"), false);
});

test("the scale card says whether the hand-written table is kept or made again from the seed", async () => {
  const view = session(ALL, { status: { scale: "needs_review" }, answers: { scale: CARRIED_SCALE } });
  for (const [lang, kept, redrawn] of [
    ["zh", /沿用上一版手写的分配表/, /按随机种子重新生成/],
    ["en", /The last version's hand-written allocation table is kept/, /made again from the random seed/],
  ]) {
    const { element } = await open("scale", { view, lang });
    assert.match(text(element), kept, lang);
    assert.doesNotMatch(text(element), redrawn, lang);
    change(named(element, "blocks")[0], "3");
    assert.match(text(element), redrawn, lang);
    assert.doesNotMatch(text(element), kept, lang);
    change(named(element, "blocks")[0], "2");
    assert.match(text(element), kept, lang);
  }
});

test("a scale without a kept table says nothing about one", async () => {
  const { element } = await open("scale");
  assert.equal(byClass(element, "guide-table-note")[0].children.length, 0);
});

test("a carried treatment with two factors keeps the other factor when re-saved", async () => {
  const two = {
    treatments: ANSWERS.treatments.treatments.map((row, i) => ({ ...row, factors: { light: row.factors.light, co2: 400 + 400 * i } })),
    control_treatment_id: "control",
  };
  const view = session(ALL, { status: { treatments: "needs_review" }, answers: { treatments: two } });
  const { element, ctx } = await open("treatments", { view, answers: answering("treatments", view) });
  assert.match(text(element), /其他因子保持不变/);
  await submit(element);
  assert.deepEqual(chooseCalls(ctx, "treatments")[0].body.answer, two);
});

// --- switching the factor of a treatment with two factors ---------------------------------------------
// Light held at 70 while the photoperiod changes, as a guide draft gives a photoperiod study since PR #56.
// Switching the card's factor once wrote light's 70 into the photoperiod of both treatments.

const PHOTOPERIOD = {
  treatments: [
    { id: "short_day", name: "Short day", description: "", factors: { light: 70, photoperiod: 12 } },
    { id: "long_day", name: "Long day", description: "", factors: { light: 70, photoperiod: 20 } },
  ],
  control_treatment_id: "short_day",
};
const TWO_FACTORS = {
  step: "treatments",
  options: [option("light", "光照", "Light", { factor: "light", unit: "%" }), option("photoperiod", "光周期", "Photoperiod", { factor: "photoperiod", unit: "h/d" })],
  defaults: {},
};
// A radio chosen as a browser chooses one: the others of its name are cleared (the fake DOM does not do it).
const chooseRadio = (root, name, value) => {
  for (const input of named(root, name)) input.checked = false;
  pick(root, name, value);
};
const levels = (root) => named(root, "level").map((input) => input.value);
async function openPhotoperiod() {
  const view = session(ALL, { status: { treatments: "needs_review" }, answers: { treatments: PHOTOPERIOD } });
  return open("treatments", { view, answers: answering("treatments", view), files: { "guide-options-treatments.json": TWO_FACTORS } });
}

test("choosing another factor shows that factor's levels", async () => {
  const { element } = await openPhotoperiod();
  assert.deepEqual(levels(element), ["70", "70"]);
  chooseRadio(element, "factor", "photoperiod");
  assert.deepEqual(levels(element), ["12", "20"]);
});

test("switching the factor and saving leaves every factor as it was", async () => {
  const { element, ctx } = await openPhotoperiod();
  chooseRadio(element, "factor", "photoperiod");
  await submit(element);
  assert.deepEqual(chooseCalls(ctx, "treatments")[0].body, { answer: PHOTOPERIOD, option_ids: ["photoperiod"] });
});

test("levels typed before switching the factor are kept", async () => {
  const { element, ctx } = await openPhotoperiod();
  change(named(element, "level")[1], "80");
  chooseRadio(element, "factor", "photoperiod");
  change(named(element, "level")[0], "10");
  await submit(element);
  const sent = chooseCalls(ctx, "treatments")[0].body.answer.treatments.map((row) => row.factors);
  assert.deepEqual(sent, [{ light: 70, photoperiod: 10 }, { light: 80, photoperiod: 20 }]);
});

test("the other-factors line shows a level typed before switching", async () => {
  const { element } = await openPhotoperiod();
  change(named(element, "level")[1], "80");
  chooseRadio(element, "factor", "photoperiod");
  assert.match(text(element), /Long day: 光照 80/);
});

test("a factor left without a level is refused, not dropped", async () => {
  const { element, ctx } = await openPhotoperiod();
  chooseRadio(element, "factor", "photoperiod");
  change(named(element, "level")[1], "");
  chooseRadio(element, "factor", "light");
  await submit(element);
  assert.equal(chooseCalls(ctx, "treatments").length, 0);
  assert.match(text(element), /“Long day”的光周期没有数值/);
});

test("a treatment added after switching the factor is refused until it has every factor", async () => {
  const { element, ctx } = await openPhotoperiod();
  chooseRadio(element, "factor", "photoperiod");
  byTag(element, "button").find((button) => button.textContent === "加一个处理").dispatchEvent(new Event("click"));
  const added = byClass(element, "row-group-row")[2];
  change(named(added, "id")[0], "mid_day");
  change(named(added, "name")[0], "Mid day");
  change(named(added, "level")[0], "16");
  await submit(element);
  assert.equal(chooseCalls(ctx, "treatments").length, 0);
  assert.match(text(element), /“Mid day”的光照没有数值/);
});

test("a treatment whose ID is changed is refused until it has every factor again", async () => {
  const { element, ctx } = await openPhotoperiod();
  change(named(element, "id")[1], "long");
  await submit(element);
  assert.equal(chooseCalls(ctx, "treatments").length, 0);
  assert.match(text(element), /“Long day”的光周期没有数值/);
});

// --- the species lookup in the crop card ------------------------------------------------------------

const LOOKUP_PATH = `${SESSION_PATH}/lookup`;
const ROMAINE = option("ncbi-1759395", "Lactuca sativa var. longifolia · 变种", "Lactuca sativa var. longifolia · varietas", {
  crop: "Lactuca sativa var. longifolia",
  crop_taxon: "NCBITaxon:1759395",
});
const lookupCalls = (ctx) => ctx.api.calls.filter((call) => call.method === "POST" && call.path === LOOKUP_PATH);
const lookupInput = (root) => named(root, "lookup_name")[0];
const lookupButton = (root) => byClass(root, "guide-lookup-button")[0];
const lookupStatus = (root) => byClass(root, "guide-lookup-status")[0];
const radios = (root) => named(root, "crop").filter((el) => el.getAttribute("type") === "radio");
const checkedIds = (root) => radios(root).filter((el) => el.checked).map((el) => el.getAttribute("value"));
async function lookUp(element, name) {
  change(lookupInput(element), name);
  lookupButton(element).dispatchEvent(new Event("click"));
  await flush();
}
const answeringLookup = (reply) => ({ [LOOKUP_PATH]: reply, ...answering("crop", session(["question", "crop"])) });

test("the crop card looks a scientific name up and offers the verified taxon to choose", async () => {
  const { element, ctx } = await open("crop", { answers: answeringLookup(() => ({ seq: 7, options: [ROMAINE], dropped: [], error: null })) });

  await lookUp(element, "  Lactuca sativa var. longifolia ");

  assert.deepEqual(lookupCalls(ctx).map((call) => call.body), [{ names: ["Lactuca sativa var. longifolia"] }]);
  assert.deepEqual(checkedIds(element), ["ncbi-1759395"]);
  assert.match(text(lookupStatus(element)), /Lactuca sativa var\. longifolia/);
  assert.equal(lookupStatus(element).getAttribute("aria-live"), "polite");
  await submit(element);
  const [call] = chooseCalls(ctx, "crop");
  assert.deepEqual(call.body, { answer: ROMAINE.value, option_ids: ["ncbi-1759395"] });
});

test("a looked-up name the table has under another name selects the table's crop, listed once", async () => {
  const lettuce = FIXTURES["guide-options-crop.json"].options.find((o) => o.id === "lettuce");
  const { element } = await open("crop", { answers: answeringLookup(() => ({ seq: 7, options: [lettuce], dropped: [], error: null })) });
  const before = radios(element).length;

  await lookUp(element, "Lactuca scariola var. sativa");

  assert.equal(radios(element).length, before);
  assert.deepEqual(checkedIds(element), ["lettuce"]);
});

test("a lookup that finds nothing, drops a name or cannot reach NCBI says so and offers nothing new", async () => {
  const replies = [
    { seq: 7, options: [], dropped: [], error: null },
    { seq: 8, options: [], dropped: [{ term: "romaine lettuce", reason: "bad_name" }], error: null },
    { seq: 9, options: [], dropped: [], error: "guide_lookup_unavailable" },
  ];
  const { element, ctx } = await open("crop", { lang: "en", answers: answeringLookup(() => replies.shift()) });
  const before = radios(element).length;

  await lookUp(element, "Lactuca nonexistens");
  const none = text(lookupStatus(element));
  await lookUp(element, "romaine lettuce");
  const dropped = text(lookupStatus(element));
  await lookUp(element, "Lactuca sativa");
  const unreachable = text(lookupStatus(element));

  assert.equal(lookupCalls(ctx).length, 3);
  assert.equal(radios(element).length, before);
  assert.match(none, /Lactuca nonexistens/);
  assert.match(dropped, /romaine lettuce/);
  assert.match(unreachable, /could not be reached/i);
});

test("Enter in the lookup field looks the name up and does not save the step", async () => {
  const { element, ctx } = await open("crop", { answers: answeringLookup(() => ({ seq: 7, options: [ROMAINE], dropped: [], error: null })) });
  change(lookupInput(element), "Lactuca sativa var. longifolia");

  const enter = new Event("keydown", { cancelable: true });
  enter.key = "Enter";
  lookupInput(element).dispatchEvent(enter);
  await flush();

  assert.equal(enter.defaultPrevented, true);
  assert.equal(lookupCalls(ctx).length, 1);
  assert.equal(chooseCalls(ctx, "crop").length, 0);
});

test("an empty lookup is not sent, and a refused one is shown beside the box", async () => {
  const refuse = () => {
    throw new ApiError(422, "param", "names: too long", [], { reason: "guide_answer_invalid", params: { step: "crop" } });
  };
  const { element, ctx } = await open("crop", { answers: answeringLookup(refuse) });

  await lookUp(element, "   ");
  assert.equal(lookupCalls(ctx).length, 0);
  await lookUp(element, "Lactuca sativa");

  assert.equal(lookupCalls(ctx).length, 1);
  const box = byClass(element, "guide-lookup-box")[0];
  assert.ok(byClass(box, "form-status-error").some((el) => !el.hidden), "the refusal is shown in the lookup box");
});

test("without NCBI on the deployment the crop card has no lookup box, only the link out", async () => {
  const view = { ...session(["question"]), sheet: { ...BASE.sheet, lookup: false } };
  const { element } = await open("crop", { view });

  assert.equal(lookupInput(element), undefined);
  assert.equal(byClass(element, "guide-lookup").length, 1);
});

test("a second Enter while a lookup is on its way sends nothing more", async () => {
  let answer = null;
  const pending = new Promise((resolve) => {
    answer = resolve;
  });
  const { element, ctx } = await open("crop", { answers: answeringLookup(() => pending) });
  change(lookupInput(element), "Lactuca sativa var. longifolia");
  const enter = () => {
    const event = new Event("keydown", { cancelable: true });
    event.key = "Enter";
    lookupInput(element).dispatchEvent(event);
  };

  enter();
  enter();
  answer({ seq: 7, options: [ROMAINE], dropped: [], error: null });
  await flush();

  assert.equal(lookupCalls(ctx).length, 1);
  assert.deepEqual(checkedIds(element), ["ncbi-1759395"]);
});
