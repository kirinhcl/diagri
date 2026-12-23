import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { enterFields } from "../../src/growbridge/web/workbench/pages/evidence.js";
import { answerNextDialog, assertNoPendingDialogAnswers, openDialogs, resetDialogs } from "./support/dialogs.mjs";
import { visibleText, visibleTextIncludingDetails } from "./support/leaks.mjs";
import { FIXTURES, renderPage, testCtx } from "./support/render-page.mjs";
import { bindFormContext, formControls } from "../../src/growbridge/web/workbench/ui/forms.js";
import { versionMismatch } from "../../src/growbridge/web/workbench/pages/round-analysis.js";
import { stuckSentences } from "../../src/growbridge/web/workbench/pages/compute-stuck.js";

const ctx = { t: (key) => `t:${key}` };

afterEach(() => {
  assertNoPendingDialogAnswers();
  resetDialogs();
});

test("entering evidence makes the operator choose whether it was calibrated: no default", () => {
  const calibrated = enterFields(ctx).find((field) => field.name === "calibrated");
  assert.equal(calibrated.required, true);
  assert.equal(calibrated.value, undefined);
  assert.deepEqual(
    calibrated.options.map((option) => option.value),
    ["", "yes", "no"],
  );
});

test("the analysis block says when the protocol's latest version is not the round's", () => {
  assert.equal(versionMismatch({ version: 2 }, { protocol_version: 2 }), null);
  assert.deepEqual(versionMismatch({ version: 3 }, { protocol_version: 2 }), { latest: 3, round: 2 });
});

const walk = (node) => [node, ...[...(node.children || [])].flatMap(walk)];
const NOW = 1796594627;

// Sends the round page's choice form and confirms it: the dialog's text and what was posted.
async function choose(choice, afterChoice, lang) {
  const round = FIXTURES["round.json"];
  const waiting = { ...round, state: "stage_running", awaiting_choice: round.stages[0].stage_id, after_choice: afterChoice };
  const { element, ctx: page } = await renderPage("round", { roundId: round.round_id }, { lang, fixtures: { "round.json": waiting }, now: NOW });
  const form = walk(element).find((el) => el.localName === "form" && walk(el).some((node) => node.localName === "option" && node.getAttribute("value") === "redo"));
  formControls(form).set({ choice });
  form.dispatchEvent(new Event("submit", { cancelable: true }));
  await settle();
  const text = openDialogs()[0].textContent;
  answerNextDialog(true);
  await settle();
  await settle();
  return { text, posted: page.api.calls.filter((call) => call.method === "POST").map((call) => call.body) };
}

test("a choice says which stage the next new run sheet is for, and names the stage it answers", async () => {
  const stage_id = FIXTURES["round.json"].stages[0].stage_id;
  const after = { redo: { stage_index: 1, phase: "vegetative" }, next: null };
  const zh = await choose("redo", after, "zh");
  assert.ok(zh.text.includes("下一份新运行单是：第 1 阶段 · vegetative。"), zh.text);
  const en = await choose("redo", after, "en");
  assert.ok(en.text.includes("The next new run sheet is for: Stage 1 · vegetative."), en.text);
  assert.deepEqual(en.posted, [{ choice: "redo", stage_id }]);
  for (const [choice, known] of [["next", after], ["verify", after], ["redo", null]]) {
    const { text } = await choose(choice, known, "en");
    assert.ok(!text.includes("The next new run sheet"), text);
  }
});
const CARD = { id: "card_1a2b3c4d5e6f", source_class: "paper", citation: "Smith 2020", claim: "Blue light shortens lettuce", value: 12.5, unit: "cm", calibrated: false, source: "model:planner", added_at: NOW - 600, verified_by: null, verified_at: null, note: null };
const cards = (rows) => ({ "evidence.json": { cards: rows } });

test("an evidence card is titled by its claim and keeps its id in the details", async () => {
  const { element } = await renderPage("evidence", {}, { fixtures: cards([CARD, { ...CARD, id: "card_9", claim: "Second", source: "lab-b" }]), now: NOW });
  const heads = walk(element).filter((el) => el.localName === "h3" || (el.getAttribute("class") || "").includes("evidence-claim"));
  assert.equal(heads[0].textContent, CARD.claim);
  const text = visibleText(element);
  assert.match(text, /计划 Agent/);
  assert.match(text, /lab-b/);
  assert.doesNotMatch(text, / · /);
  assert.doesNotMatch(text, /card_1a2b3c4d5e6f/);
  assert.match(visibleTextIncludingDetails(element), /card_1a2b3c4d5e6f/);
});

test("an evidence card entered by the signed-in operator says you", async () => {
  const me = testCtx().me.operator;
  const { element } = await renderPage("evidence", {}, { fixtures: cards([{ ...CARD, source: me }]), now: NOW });
  assert.match(visibleText(element), /录入人.*你|你/);
});

test("compute usage reads as hours", async () => {
  const { element } = await renderPage("compute", {}, { now: NOW });
  const text = visibleText(element);
  assert.match(text, /已用 1\.00 小时，预留 2\.00 小时，共 10\.00 小时/);
  assert.match(text, /已用 0\.40 GB，预留 1\.00 GB，共 5\.00 GB/);
  assert.match(text, /my\.csc\.fi|修改预算/);
  assert.doesNotMatch(text, /att_7d2e4f6a|28471953/);
});

test("the change-budget button fills the task field", async () => {
  const { element } = await renderPage("compute", {}, { now: NOW });
  const button = walk(element).find((el) => el.localName === "button" && el.textContent === "修改预算");
  const field = () => walk(element).find((el) => el.getAttribute && el.getAttribute("name") === "task_id");
  assert.equal(field().value, "");
  button.dispatchEvent(new Event("click"));
  assert.match(field().value, /^task_3f1c/);
  assert.match(visibleText(element), /已选择任务 3f1c9a7e…/);
});

test("a task reads the same in every table, and a new budget row does not rename another", async () => {
  const base = (await renderPage("compute", {}, { now: NOW })).element;
  const label = /任务 3f1c9a7e…/;
  assert.equal((visibleText(base).match(/任务 3f1c9a7e…/g) || []).length >= 3, true);
  const { FIXTURES } = await import("./support/render-page.mjs");
  const compute = FIXTURES["compute.json"];
  const other = { ...compute.tasks[0], task_id: "task_0000aaaa1111bbbb2222cccc3333dddd" };
  const more = await renderPage("compute", {}, { now: NOW, fixtures: { "compute.json": { ...compute, tasks: [other, ...compute.tasks] } } });
  assert.match(visibleText(more.element), label);
  assert.match(visibleText(more.element), /任务 0000aaaa…/);
});

test("an evidence value is shown exactly as entered", async () => {
  for (const [value, shown] of [[0.0035, "0.0035"], [12.345, "12.345"]]) {
    const { element } = await renderPage("evidence", {}, { fixtures: cards([{ ...CARD, value, unit: "cm" }]), now: NOW, lang: "en" });
    assert.match(visibleText(element), new RegExp(`${shown} cm`));
    assert.match(visibleTextIncludingDetails(element), new RegExp(`Value as entered.*${shown}`, "s"));
  }
});

// --- final review: evidence notices name the card by its claim (F2) ---------------------------
const LONG_CLAIM = "Blue light at 450 nm shortens the hypocotyl of lettuce seedlings grown at 22 °C";
const settle = () => new Promise((resolve) => setImmediate(resolve));

async function evidenceWithNotices(rows) {
  const notices = [];
  const ctx = { ...testCtx({ fixtures: cards(rows), now: NOW }), notify: (message) => notices.push(message) };
  bindFormContext(ctx);
  const { render } = await import("../../src/growbridge/web/workbench/pages/evidence.js");
  const { element } = await render(ctx, {});
  return { element, notices };
}

async function submitForm(form, values = {}) {
  if (Object.keys(values).length) formControls(form).set(values);
  form.dispatchEvent(new Event("submit"));
  await settle();
  await settle();
}

test("the verify and enter notices name the card by its claim, cut to 40 characters", async () => {
  const card = { ...CARD, id: "card_5c987768a8b544ad80c4af4c0af9a962", claim: LONG_CLAIM };
  const cut = `${[...LONG_CLAIM].slice(0, 40).join("")}…`;
  const { element, notices } = await evidenceWithNotices([card]);
  const forms = walk(element).filter((el) => el.localName === "form");
  answerNextDialog(true);
  await submitForm(forms[0]);
  assert.equal(notices[0], `证据卡“${cut}”已核实。`);
  answerNextDialog(true);
  await submitForm(forms[1], { source_class: "paper", citation: "Smith 2020", claim: "Short claim", calibrated: "yes" });
  assert.equal(notices[1], "证据卡“Short claim”已录入并核实。");
  for (const message of notices) assert.ok(!message.includes("card_") && !message.includes("undefined"), message);
});

// --- stuck compute attempts say why and what to do (CMP-04) -------------------------------------

test("a stuck attempt says why and what to do; the server's words are in the details", async () => {
  const { element } = await renderPage("compute", {}, { now: NOW });
  const text = visibleText(element);
  assert.match(text, /集群还没有确认这次计算是否提交成功，已等了90 分钟，仍在核对/);
  assert.match(text, /可以再等一等；确定不会有结果时再结算/);
  assert.match(text, /这次计算已有2 小时没有刷新/);
  assert.match(text, /这次计算出错了（具体错误见下一行）/);
  assert.match(text, /输出超过了上限（9,000,000,000 字节，上限 5,000,000,000 字节）/);
  assert.match(text, /结算它；按未知用量计费/);
  assert.doesNotMatch(text, /waiting for reconciliation|not refreshed for|output limit:|scheduler unreachable/);
  const all = visibleTextIncludingDetails(element);
  assert.match(all, /waiting for reconciliation: the outcome of the submit is unknown/);
  assert.match(all, /output_limit/);
});

test("a stuck error without a known error code says unknown and keeps the English in the details", async () => {
  const { element } = await renderPage("compute", {}, { now: NOW });
  assert.match(visibleText(element), /未知（技术详情）/);
  assert.match(visibleTextIncludingDetails(element), /error: scheduler unreachable/);
});

test("a stuck error with an unknown or empty code keeps that code and its params in the fold", () => {
  const zhCtx = testCtx({ lang: "zh" });
  const row = { reason: "error: x", reason_code: "error", reason_params: {}, error_code: "brand_new_code", error_params: { n: 7 } };
  const entry = (entries, key) => entries.find(([label]) => label === zhCtx.t(key));
  const unknown = stuckSentences(zhCtx, row);
  assert.ok(unknown.lines.includes(zhCtx.t("common.unknown")));
  assert.deepEqual(entry(unknown.entries, "compute.tech.errorCode"), [zhCtx.t("compute.tech.errorCode"), "brand_new_code"]);
  assert.deepEqual(entry(unknown.entries, "compute.tech.errorParams"), [zhCtx.t("compute.tech.errorParams"), { n: 7 }]);
  const empty = stuckSentences(zhCtx, { ...row, error_code: "", error_params: { n: 8 } });
  assert.ok(empty.lines.includes(zhCtx.t("common.unknown")));
  assert.deepEqual(entry(empty.entries, "compute.tech.errorParams"), [zhCtx.t("compute.tech.errorParams"), { n: 8 }]);
});

test("an old stuck attempt without a code shows a generic line", async () => {
  const { element } = await renderPage("compute", {}, { now: NOW });
  assert.match(visibleText(element), /这次计算卡住了，原因见技术详情。/);
  assert.match(visibleTextIncludingDetails(element), /No result after 2 h on the cluster/);
});

test("entering evidence asks first and says the card cannot be changed; cancelling sends nothing", async () => {
  const { element, ctx } = await renderPage("evidence", {}, { fixtures: cards([CARD]), now: NOW, lang: "en" });
  const form = walk(element).filter((el) => el.localName === "form")[1];
  const posts = () => ctx.api.calls.filter((call) => call.method === "POST");
  const values = { source_class: "paper", citation: "Smith 2020", claim: "Short claim", calibrated: "yes" };
  formControls(form).set(values);
  form.dispatchEvent(new Event("submit", { cancelable: true }));
  await settle();
  const [dialog] = openDialogs();
  assert.ok(dialog.textContent.includes("cannot be changed"), dialog.textContent);
  answerNextDialog(false);
  await settle();
  await settle();
  assert.equal(posts().length, 0, "cancelling sends nothing");
  answerNextDialog(true);
  form.dispatchEvent(new Event("submit", { cancelable: true }));
  await settle();
  await settle();
  assert.equal(posts().length, 1);
});

test("verifying evidence is a check box that starts unticked, and asks because it cannot change later", async () => {
  const { element, ctx } = await renderPage("evidence", {}, { fixtures: cards([CARD]), now: NOW, lang: "en" });
  const notices = [];
  ctx.notify = (message) => notices.push(message);
  const form = walk(element).filter((el) => el.localName === "form")[0];
  const box = walk(form).find((el) => el.localName === "input" && el.getAttribute("type") === "checkbox");
  assert.ok(box, "the attestation is a check box");
  assert.equal(Boolean(box.checked), false);
  assert.equal(walk(form).some((el) => el.localName === "select"), false);
  const posts = () => ctx.api.calls.filter((call) => call.method === "POST");
  form.dispatchEvent(new Event("submit", { cancelable: true }));
  await settle();
  const [dialog] = openDialogs();
  assert.ok(dialog.textContent.includes("Once verified, this card cannot be changed."), dialog.textContent);
  answerNextDialog(false);
  await settle();
  await settle();
  assert.equal(posts().length, 0, "cancelling sends nothing");
  assert.deepEqual(notices, [], "cancelling announces nothing");
  answerNextDialog(true);
  form.dispatchEvent(new Event("submit", { cancelable: true }));
  await settle();
  await settle();
  assert.deepEqual(posts().map((call) => call.body), [{ note: "", calibrated: false }]);
  assert.equal(notices.length, 1, "the confirmed verification is announced once");
  formControls(form).set({ calibrated: "true" });
  answerNextDialog(true);
  form.dispatchEvent(new Event("submit", { cancelable: true }));
  await settle();
  await settle();
  assert.deepEqual(posts().map((call) => call.body.calibrated), [false, true]);
  assert.equal(notices.length, 2);
});
