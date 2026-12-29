// Console pages rendered from the captured fixtures, scanned for internal text (ids, codes, epochs,
// raw payloads, catalog keys) that a person should never have to read.
import assert from "node:assert/strict";
import test, { afterEach } from "node:test";

import { ApiError } from "../../src/growbridge/web/workbench/api.js";
import { PAGES } from "../../src/growbridge/web/workbench/router.js";
import { makeT } from "../../src/growbridge/web/workbench/i18n.js";
import { askSecret } from "../../src/growbridge/web/workbench/ui/dialog.js";
import { h } from "../../src/growbridge/web/workbench/ui/dom.js";
import { formControls } from "../../src/growbridge/web/workbench/ui/forms.js";
import { assertNoPendingDialogAnswers, openDialogs, resetDialogs } from "./support/dialogs.mjs";
import { assertNoLeaks, exemptStrings, findLeaks, visibleText } from "./support/leaks.mjs";
import { EXEMPTIONS } from "./support/leak-exemptions.mjs";
import { FIXTURES, installFakeDom, renderPage, testCtx } from "./support/render-page.mjs";

// A stage read from before the server named stages: no number, phase, round number or project name.
const NAMES = new Set(["stage_index", "round_number", "project_name", "phase", "sheet_number", "attempt"]);
const OLD_STAGE = Object.fromEntries(Object.entries(FIXTURES["stage.json"]).filter(([key]) => !NAMES.has(key)));

// The project pages in states the captured reads lack: rounds from before rounds had numbers, one of
// them waiting for a choice, and a registered holdout that was read once.
const unnumbered = (round) => Object.fromEntries(Object.entries(round).filter(([key]) => key !== "round_number"));
const PROJECT = FIXTURES["project.json"];
const OLD_PROJECTS = { projects: FIXTURES["projects.json"].projects.map((row) => ({ ...row, latest_round: unnumbered(row.latest_round) })) };
const WAITING_ROUND = { ...unnumbered(PROJECT.rounds[0]), state: "running", awaiting_choice: `stage-${PROJECT.rounds[0].round_id}-1` };
const READ_ONCE = { reader: "dev", at: 1796594710, label: "confirmatory", model_sha: "" };
const HOLDOUT = {
  holdout_id: "holdout_5c987768a8b544ad80c4af4c0af9a962",
  project_id: PROJECT.project_id,
  batch_ids: ["batch-3"],
  development_batch_ids: ["batch-1", "batch-2"],
  outcome_fields: ["canopy_area_growth"],
  registered_at: 1796594700,
  registered_by: "dev",
  reads: [READ_ONCE],
};
const BUSY_PROJECT = { "project.json": { ...PROJECT, rounds: [WAITING_ROUND] }, "holdouts.json": { holdouts: [HOLDOUT] } };

// Inbox items of the kinds the captured read lacks: a stage waiting for review, a round waiting for a
// choice, a stuck compute attempt and a research task, plus a kind this console does not know.
const INBOX = FIXTURES["inbox.json"];
const MORE_ITEMS = [
  { kind: "round_choice", id: "round_9d38ffa4ca3049948194e0b60315c650", project_id: PROJECT.project_id, project_name: "dev light stage", round_number: 2, since: 1794821386, detail: { awaiting_choice: "stage-round_9d38ffa4ca3049948194e0b60315c650-1", since_from: "round_created" } },
  { kind: "compute_stuck", id: "attempt_9d38ffa4ca3049948194e0b60315c650", project_id: null, round_id: null, since: 1794821386, detail: { phase: "running", reason: "No result after 2 h on the cluster", task_id: "task_9d38ffa4ca3049948194e0b60315c650" } },
  { kind: "task", id: "task_9d38ffa4ca3049948194e0b60315c650", project_id: PROJECT.project_id, project_name: "dev light stage", since: 1794821386, detail: { question: "Which light level keeps the lettuce compact?", state: "needs_review", owner_role: "researcher" } },
  { kind: "brand_new_kind", id: "thing_1", project_id: null, round_id: null, since: 1794821386, detail: {} },
];
const BUSY_INBOX = { "inbox.json": { ...INBOX, items: [...INBOX.items, ...MORE_ITEMS], truncated: { alert: 12, task: 3 } } };
const OLD_INBOX = { "inbox.json": { items: INBOX.items.filter((item) => item.kind === "stage_review").map((item) => Object.fromEntries(Object.entries(item).filter(([key]) => !NAMES.has(key)))), truncated: {} } };

const RUNNING_STAGE = {
  stage_id: FIXTURES["stage.json"].stage_id,
  state: "running",
  sampling_seconds: 300,
  project_name: "dev light stage",
  round_number: 2,
  stage_index: 1,
  phase: "vegetative",
  channels: { fan: { ownership: "host", expected: 1 }, pump: { ownership: "host", expected: null } },
};

// Each page task adds its pages here: { page, params, fixtures? }; `fixtures` overrides files by name.
// Two evidence cards: one entered by an operator and verified, one by an agent and not yet verified.
const CARD = { source_class: "paper", citation: "Smith 2020, table 2", claim: "Blue light shortens lettuce", value: 12.5, unit: "cm", calibrated: false, added_at: 1796594000 };
const EVIDENCE_CARDS = [
  { ...CARD, id: "card_5c987768a8b544ad80c4af4c0af9a962", source: "dev", calibrated: true, verified_by: "dev", verified_at: 1796594100, note: "checked" },
  { ...CARD, id: "card_6d098879b9c655be91d5b0d1b0ba0a073", source: "model:planner", value: null, unit: null, verified_by: null, verified_at: null, note: null },
];

// The guide page with answers given: carried and system sources, a measures answer that keeps a variable the
// catalog no longer offers (shown ticked by its own id), and the scale step with a seed of ten digits.
const GUIDE = FIXTURES["guide-session.json"];
const GUIDE_ANSWERS = {
  question: { question: "Does more light speed up growth?", hypothesis: "" },
  crop: { crop: "Lettuce", crop_taxon: "NCBITaxon:4236" },
  treatments: { treatments: [{ id: "control", name: "Light 40", description: "", factors: { light: 40 } }, { id: "high", name: "Light 70", description: "", factors: { light: 70 } }], control_treatment_id: "control" },
  measures: { variables: ["canopy_area_growth", "retired_height"], primary_endpoint: "retired_height" },
  analysis: { target_effect: 0.15, method: "paired_block", exclusion_rules: [], max_missing_fraction: 0.2, max_deviation_fraction: 0.1 },
};
const GUIDE_SOURCES = { question: "own", crop: "system", treatments: "carried", measures: "carried", analysis: "own" };
const guideSession = (status) => ({
  ...GUIDE,
  steps: GUIDE.steps.map(({ step }, index) =>
    GUIDE_ANSWERS[step] ? { step, status: status[step] || "done", chosen: { step, answer: GUIDE_ANSWERS[step], source: GUIDE_SOURCES[step], option_ids: [], seq: index + 2 } } : { step, status: "pending", chosen: null },
  ),
});
const GUIDE_OPTION = (id, zh, en, value) => ({ id, value, label_zh: zh, label_en: en });
const GUIDE_MEASURES = { step: "measures", options: [GUIDE_OPTION("canopy_area_growth", "冠层面积增长", "Canopy area growth", { variable: "canopy_area_growth", kind: "manual", unit: "cm2" })], defaults: {} };
const GUIDE_SCALE = { step: "scale", options: [GUIDE_OPTION("series", "连续轮次", "Run in series", { layout: "series" })], defaults: { randomization_seed: 1234567890, experimental_unit: "tent" } };
const GUIDE_KEPT_VARIABLE = { "guide-session.json": guideSession({ measures: "needs_review" }), "guide-options-measures.json": GUIDE_MEASURES };
const GUIDE_TEN_DIGIT_SEED = { "guide-session.json": guideSession({}), "guide-options-scale.json": GUIDE_SCALE };
const WORKSPACE_AGENTS = {
  "agents.json": {
    project_id: PROJECT.project_id,
    project_name: "dev light stage",
    team_spec: "classic-5",
    harness: { name: "builtin", mode: "single_queue", autonomy_enabled: false, autonomy_switch_on: false, autonomy_level: "L0", switchable: false },
    budget: { calls_left: 18, cost_left: 4.5, used_calls: 2, used_cost: 0.5, max_calls: 20, max_cost: 5.0 },
    chambers: [{ device_id: "SIMULATED", greenhouse_id: "gh-01", name: "Greenhouse 1", stage_id: FIXTURES["stage.json"].stage_id, stage_state: "running", control_mode: "stage", has_agent_write_right: false, latest: { timestamp: 1796594600, age_seconds: 12, sensors: { temperature_c: 23.4, humidity_percent: 62, vpd_kpa: 1.05, ppfd_umol_m2_s: 320 } } }],
    agents: [
      { role: "orchestrator", is_lead: true, enabled: true, state: "working", queue_position: null, current_task: { task_id: "task_1", question: "Track seedling growth", state: "in_progress", started_at: 1796594500, deadline: null }, started_at: 1796594500, budget_used: { used_calls: 2, used_cost: 0.5, max_calls: 20, max_cost: 5.0 }, chambers: ["SIMULATED"], has_agent_write_right: false, holds_chamber_right: false, recent_actions: [], pending: { out_of_scope_actions: 0, protocol_deviations: 0, questions: 0, attention_tasks: 0, review_tasks: 0, total: 0 }, task_counts: { in_progress: 1, waiting: 0, done: 0, needs_attention: 0, needs_review: 0 }, last_activity_at: 1796594500 },
      { role: "planner", is_lead: false, enabled: true, state: "idle", queue_position: null, current_task: null, started_at: null, budget_used: { used_calls: 2, used_cost: 0.5, max_calls: 20, max_cost: 5.0 }, chambers: [], has_agent_write_right: false, holds_chamber_right: false, recent_actions: [], pending: { out_of_scope_actions: 0, protocol_deviations: 0, questions: 0, attention_tasks: 0, review_tasks: 0, total: 0 }, task_counts: { in_progress: 0, waiting: 0, done: 0, needs_attention: 0, needs_review: 0 }, last_activity_at: null },
      { role: "climate", is_lead: false, enabled: false, state: "off", queue_position: null, current_task: null, started_at: null, budget_used: null, chambers: ["SIMULATED"], has_agent_write_right: false, holds_chamber_right: true, recent_actions: [], pending: { out_of_scope_actions: 0, protocol_deviations: 0, questions: 0, attention_tasks: 0, review_tasks: 0, total: 0 }, task_counts: { in_progress: 0, waiting: 0, done: 0, needs_attention: 0, needs_review: 0 }, last_activity_at: null },
    ],
    generated_at: 1796594612,
  },
};

const PAGES_CHECKED = [
  { page: "inbox" },
  { page: "inbox", fixtures: BUSY_INBOX },
  { page: "inbox", fixtures: OLD_INBOX },
  { page: "workspace", fixtures: WORKSPACE_AGENTS },
  { page: "stage", params: { stageId: FIXTURES["stage.json"].stage_id } },
  { page: "stage", params: { stageId: FIXTURES["stage-pending.json"].stage_id } },
  { page: "stage", params: { stageId: FIXTURES["stage.json"].stage_id }, fixtures: { "stage.json": OLD_STAGE } },
  { page: "round", params: { roundId: FIXTURES["round.json"].round_id } },
  { page: "projects" },
  { page: "projects", fixtures: { "projects.json": OLD_PROJECTS } },
  { page: "project", params: { projectId: PROJECT.project_id } },
  { page: "project", params: { projectId: PROJECT.project_id }, fixtures: BUSY_PROJECT },
  { page: "environment" },
  { page: "guide", params: { sessionId: "guide-1" } },
  { page: "guide", params: { sessionId: "guide-1" }, fixtures: GUIDE_KEPT_VARIABLE },
  { page: "guide", params: { sessionId: "guide-1" }, fixtures: GUIDE_TEN_DIGIT_SEED },
  { page: "safety" },
  { page: "greenhouses" },
  { page: "admin" },
  { page: "environment", fixtures: { "environment.json": { ...FIXTURES["environment.json"], stage: RUNNING_STAGE } } },
  { page: "alerts" },
  { page: "evidence" },
  { page: "rulebook", params: {} },
  { page: "evidence", fixtures: { "evidence.json": { cards: EVIDENCE_CARDS } } },
  { page: "compute" },
  { page: "catalog" },
  { page: "login" },
];

const BATCH_1_PAGES = ["inbox", "projects", "project", "round", "stage", "environment", "safety", "alerts", "evidence", "compute"];
const PARAMS = {
  project: { projectId: FIXTURES["project.json"].project_id },
  round: { roundId: FIXTURES["round.json"].round_id },
  stage: { stageId: FIXTURES["stage.json"].stage_id },
};

const unanswered = (ctx) => ctx.api.calls.filter((call) => call.method === "GET" && !call.fixture).map((call) => call.path);

test("findLeaks names each kind of internal text", () => {
  assert.deepEqual(findLeaks("阶段 stage-round_9d38ffa4ca3049948194e0b60315c650-1").map((l) => l.kind), ["snake", "hexId"]);
  assert.deepEqual(findLeaks("ends at 1796594627").map((l) => l.kind), ["epoch"]);
  assert.deepEqual(findLeaks('detail {"seconds": 412.6}').map((l) => l.kind), ["payload"]);
  assert.deepEqual(findLeaks("请求 wb-3f2a9c1e-0b4d-4e1a-9f2c-1a2b3c4d5e6f").map((l) => l.kind), ["uuid"]);
  assert.deepEqual(findLeaks("显示 report.labels.undefined").map((l) => l.kind), ["i18nKey"]);
  assert.deepEqual(findLeaks("第 1 轮 · 已结束，共 21 天"), []);
  assert.deepEqual(findLeaks("message: data_gap seen", ["message: data_gap seen"]), []);
});

test("findLeaks lists every match of each kind in pattern order", () => {
  assert.deepEqual(findLeaks("at 1796594627 a_b then c_d see my.csc.fi"), [
    { kind: "snake", match: "a_b" },
    { kind: "snake", match: "c_d" },
    { kind: "epoch", match: "1796594627" },
  ]);
});

test("visibleText skips technical details but keeps aria-label", () => {
  const dom = installFakeDom();
  try {
    const node = h(
      "div",
      { attrs: { "aria-label": "x" } },
      h("p", { attrs: { title: "title_text" }, text: "a" }),
      h("details", { class: "tech-details" }, h("summary", { text: "技术详情" }), h("code", { text: "round_1" })),
    );
    assert.equal(visibleText(node), "x a");
    assert.equal(visibleText(h("div", {}, h("p", { text: "a" }), h("details", {}, h("summary", { text: "更多" })))), "a 更多");
  } finally {
    dom.restore();
  }
});

test("visibleText skips what a textarea holds, like any other input value", () => {
  const dom = installFakeDom();
  try {
    const node = h("div", {}, h("label", { text: "草稿" }), h("textarea", { text: '{ "round_id": "round_1" }' }), h("p", { text: "b" }));
    assert.equal(visibleText(node), "草稿 b");
  } finally {
    dom.restore();
  }
});

test("exemptStrings reads strings at a fixture path", () => {
  assert.deepEqual(exemptStrings("p", { "a.json": { rows: [{ m: "x_y" }, { m: "z" }] } }, [{ page: "p", fixture: "a.json", path: "rows[*].m" }]), ["x_y", "z"]);
  assert.deepEqual(exemptStrings("q", { "a.json": { rows: [{ m: "x_y" }] } }, [{ page: "p", fixture: "a.json", path: "rows[*].m" }]), []);
});

test("exemptStrings picks items by a field and gives each value as the page shows it", () => {
  const dom = installFakeDom();
  try {
    const conversation = { entries: [{ kind: "reply", text: "See `a_b`\n\n- **x_y** here" }, { kind: "tool", text: "c_d" }] };
    const replies = [{ page: "p", fixture: "c.json", path: "entries[kind=reply].text", shown: "richText" }];
    assert.deepEqual(exemptStrings("p", { "c.json": conversation }, replies), ["See a_b x_y here"]);
    const long = `${"word ".repeat(60)}x_y`;
    const folded = [{ page: "p", fixture: "t.json", path: "tasks[*].question", shown: "folded" }];
    assert.deepEqual(exemptStrings("p", { "t.json": { tasks: [{ question: long }] } }, folded), [long, long.slice(0, 240).trimEnd()]);
    assert.deepEqual(exemptStrings("p", { "a.json": { m: "a\n\n  b_c " } }, [{ page: "p", fixture: "a.json", path: "m" }]), ["a b_c"]);
    assert.throws(() => exemptStrings("p", { "a.json": { m: "x" } }, [{ page: "p", fixture: "a.json", path: "m", shown: "nope" }]), /shown/);
  } finally {
    dom.restore();
  }
});

test("assertNoLeaks names every leak it finds", () => {
  const dom = installFakeDom();
  try {
    const node = h("div", {}, h("p", { text: "round_1" }), h("p", { text: "1796594627" }));
    assert.throws(() => assertNoLeaks(node), (error) => /snake: round_1/.test(error.message) && /epoch: 1796594627/.test(error.message));
    assert.doesNotThrow(() => assertNoLeaks(node, ["round_1", "1796594627"]));
  } finally {
    dom.restore();
  }
});

test("the fake api answers by path from copies of the fixtures", async () => {
  const ctx = testCtx({ fixtures: { "alerts.json": { alerts: [] } } });
  const pendingRound = FIXTURES["round-pending.json"].round_id;
  assert.deepEqual(await ctx.api.get("/environment?window=3600&points=360"), FIXTURES["environment.json"]);
  assert.deepEqual(await ctx.api.get(`/rounds/${pendingRound}`), FIXTURES["round-pending.json"]);
  assert.deepEqual(await ctx.api.get(`/rounds/${PARAMS.round.roundId}/report`), FIXTURES["report.json"]);
  assert.deepEqual(await ctx.api.get("/stages/stage-dev/history"), FIXTURES["history-pending.json"]);
  assert.deepEqual(await ctx.api.get(`/stages/${PARAMS.stage.stageId}/readings?points=600`), FIXTURES["readings.json"]);
  assert.deepEqual(await ctx.api.get("/alerts"), { alerts: [] });
  const copy = await ctx.api.get("/inbox");
  assert.notEqual(copy, FIXTURES["inbox.json"]);
  assert.equal(Object.isFrozen(copy), false);
  await assert.rejects(ctx.api.get("/receipts/wb-1"), (e) => e instanceof ApiError && e.status === 404 && e.code === null && e.message === "HTTP 404");
  assert.deepEqual(await ctx.api.post("/alerts/a1/read", { x: 1 }, { action: "Read" }), {});
  assert.deepEqual(ctx.api.calls.at(-1), { method: "POST", path: "/alerts/a1/read", body: { x: 1 }, options: { action: "Read" } });
});

test("testCtx keeps an explicitly missing time zone", () => {
  assert.equal(testCtx().me.timezone, "Europe/Helsinki");
  assert.equal(testCtx().lang, "zh");
  assert.equal(testCtx({ lang: "en" }).t("nav.inbox"), "My inbox");
  const ctx = testCtx({ timezone: undefined, now: 1796594627 });
  assert.equal(Object.hasOwn(ctx.me, "timezone"), false);
  assert.equal(ctx.now, 1796594627);
  assert.equal(testCtx().now, undefined);
});

test("every Batch 1 page renders from its fixtures", async () => {
  for (const page of BATCH_1_PAGES) {
    const { element, ctx } = await renderPage(page, PARAMS[page]);
    assert.ok(visibleText(element).length > 20, page);
    assert.deepEqual(unanswered(ctx), [], page);
  }
});

test("the stage waiting for review renders from the -pending fixtures", async () => {
  const { element, ctx } = await renderPage("stage", { stageId: FIXTURES["stage-pending.json"].stage_id });
  assert.ok(visibleText(element).length > 20);
  const files = ctx.api.calls.map((call) => call.fixture);
  // the device's level ranges (for the run-sheet form) and the rulebook are not stage-specific
  assert.ok(files.length > 0 && files.every((file) => /-pending\.json$|^capabilities\.json$|^rulebook\.json$/.test(String(file))), files.join(", "));
});

test("no exemption is left for the second batch", () => {
  assert.ok(EXEMPTIONS.every((exemption) => exemption.batch !== 2));
});

test("no page leaks internal text", async (t) => {
  for (const { page, params, fixtures } of PAGES_CHECKED) {
    for (const lang of ["zh", "en"]) {
      await t.test(`${page} ${JSON.stringify(params || {})} (${lang})`, async () => {
        const { element } = await renderPage(page, params, { lang, fixtures });
        assertNoLeaks(element, exemptStrings(page, { ...FIXTURES, ...fixtures }));
      });
    }
  }
});

// --- dialogs: what a person reads before a consequential action -----------------------------------
// Pages in the states where buttons and forms ask first: every enabled button is pressed and every form
// that asks is sent; each dialog that opens is scanned like a page, then cancelled. `dialogs` is how many
// must open, so a page that stops asking (or a state that stops offering the action) fails here.
const settle = () => new Promise((resolve) => setImmediate(resolve));
const nodesOf = (node) => [node, ...[...(node.children || [])].flatMap(nodesOf)];
const ROUND_READ = FIXTURES["round.json"];
const LIVE_STAGE = { ...FIXTURES["stage.json"], state: "running", ended_at: null, end_pending: false, paused_at: null };
const AFTER_CHOICE = { redo: { stage_index: 1, phase: "vegetative" }, next: null };
const CHOOSING_ROUND = { ...ROUND_READ, state: "running", awaiting_choice: ROUND_READ.stages[0].stage_id, after_choice: AFTER_CHOICE };
// What a form that asks first is sent with; forms without these fields are not sent.
const FORM_VALUES = { choice: "redo", script: "print(1)", snapshot_id: FIXTURES["analysis.json"].snapshots[0].snapshot_id };
const DIALOG_PAGES = [
  { page: "greenhouses", dialogs: 4 }, // release, switching O2 off, running the pump by hand, the pump test
  { page: "admin", dialogs: 2 }, // disable, for each of two accounts
  { page: "stage", params: PARAMS.stage, fixtures: { "stage.json": LIVE_STAGE }, dialogs: 3 }, // stop, take over, pump off
  { page: "round", params: PARAMS.round, fixtures: { "round.json": CHOOSING_ROUND }, dialogs: 4 }, // abort, choice, freeze, run
];

afterEach(() => resetDialogs());

async function dialogsOn(element, exempt) {
  const seen = [];
  const scanOpen = async () => {
    await settle();
    await settle();
    for (const dialog of openDialogs()) {
      assertNoLeaks(dialog, exempt);
      seen.push(visibleText(dialog));
      dialog.close();
    }
    await settle();
  };
  for (const button of nodesOf(element).filter((node) => node.localName === "button")) {
    if (button.getAttribute("type") === "submit" || button.hasAttribute("disabled")) continue;
    button.dispatchEvent(new Event("click"));
    await scanOpen();
  }
  for (const form of nodesOf(element).filter((node) => node.localName === "form")) {
    const names = new Set(nodesOf(form).map((node) => node.getAttribute && node.getAttribute("name")));
    const values = Object.fromEntries(Object.entries(FORM_VALUES).filter(([name]) => names.has(name)));
    if (!Object.keys(values).length) continue;
    formControls(form).set(values);
    form.dispatchEvent(new Event("submit", { cancelable: true }));
    await scanOpen();
  }
  return seen;
}

test("no dialog that asks before an action leaks internal text", async (t) => {
  for (const { page, params, fixtures, dialogs } of DIALOG_PAGES) {
    for (const lang of ["zh", "en"]) {
      await t.test(`${page} (${lang})`, async () => {
        const { element } = await renderPage(page, params, { lang, fixtures });
        const seen = await dialogsOn(element, exemptStrings(page, { ...FIXTURES, ...fixtures }));
        assert.equal(seen.length, dialogs, seen.join(" | "));
        assertNoPendingDialogAnswers();
      });
    }
  }
});

test("the password dialog leaks no internal text", async () => {
  for (const lang of ["zh", "en"]) {
    installFakeDom();
    const answer = askSecret(makeT(lang), makeT(lang)("round.abort"));
    const [dialog] = openDialogs();
    assertNoLeaks(dialog);
    dialog.close();
    assert.equal(await answer, null);
  }
});

// The leak scan above only means something for a form if the form is on the page it scans. Each page
// must show the batch 3 form by its own label (pages also hold unrelated forms, so a count proves nothing).
const BATCH_3_FORMS = [
  { page: "safety", keys: ["safety.frozenGap"] },
  { page: "project", params: { projectId: PROJECT.project_id }, keys: ["protocol.form.saveAs", "project.holdouts.batches"] },
  { page: "stage", params: { stageId: FIXTURES["stage-pending.json"].stage_id }, keys: ["runsheet.form.duration"] },
  { page: "round", params: { roundId: FIXTURES["round.json"].round_id }, keys: ["analysis.form.script", "analysis.snapshot"] },
];

test("the batch 3 form pages show their forms in both languages", async () => {
  const forms = (node) => [...(node.localName === "form" ? [node] : []), ...[...node.children].flatMap(forms)];
  for (const { page, params, keys } of BATCH_3_FORMS) {
    for (const lang of ["zh", "en"]) {
      const { element } = await renderPage(page, params, { lang });
      const t = makeT(lang);
      for (const key of keys) {
        const label = t(key);
        assert.ok(label && label !== key, `${key} has a ${lang} text`);
        assert.ok(forms(element).some((form) => form.textContent.includes(label)), `${page} (${lang}) shows no form with "${label}"`);
      }
    }
  }
});

test("a stage read from before stages had names is called an unnamed stage", async () => {
  const { element, ctx } = await renderPage("stage", PARAMS.stage, { fixtures: { "stage.json": OLD_STAGE } });
  const headings = (node) => [...(node.localName === "h1" ? [node] : []), ...[...node.children].flatMap(headings)];
  assert.deepEqual(headings(element).map((h1) => h1.textContent), ["未命名阶段"]);
  assert.deepEqual(ctx.crumbs.map((crumb) => crumb.label), ["项目", "未命名项目", "未命名轮次", "未命名阶段"]);
});

test("the fake DOM's children and childNodes behave like the browser's collections", () => {
  const parent = document.createElement("div");
  parent.append(document.createElement("a"), "text", document.createElement("b"));
  assert.equal(parent.children.find, undefined);
  assert.equal(parent.children.map, undefined);
  assert.equal(parent.childNodes.find, undefined);
  assert.equal(typeof parent.childNodes.forEach, "function");
  assert.equal(parent.children.length, 2);
  assert.equal(parent.children.item(1).localName, "b");
  assert.equal(parent.children[0].localName, "a");
  assert.deepEqual([...parent.children].map((el) => el.localName), ["a", "b"]);
  assert.equal([...parent.childNodes].length, 3);
});

test("every console page is checked for leaks", () => {
  const checked = new Set(PAGES_CHECKED.map((entry) => entry.page));
  for (const page of [...PAGES, "login"]) assert.ok(checked.has(page), page);
});

test("every exemption names its batch and reason", () => {
  for (const entry of EXEMPTIONS) {
    assert.ok([2, 3, "keep"].includes(entry.batch), entry.path);
    assert.ok(typeof entry.why === "string" && entry.why.trim(), entry.path);
  }
});

test("the sign-in page and its denials call the secret a password", async () => {
  const forbidden = { zh: /口令/, en: /secret/i };
  for (const lang of ["zh", "en"]) {
    const { element } = await renderPage("login", {}, { lang });
    assert.doesNotMatch(visibleText(element), forbidden[lang], lang);
  }
});
