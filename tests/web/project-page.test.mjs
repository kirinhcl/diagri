// The projects list and the project page: names instead of ids, the page's order and folds, the
// budget's numbers, and save notices that say what was saved.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { saveDraft } from "../../src/growbridge/web/workbench/drafts.js";
import en from "../../src/growbridge/web/workbench/i18n/en.js";
import zh from "../../src/growbridge/web/workbench/i18n/zh.js";
import { budgetView } from "../../src/growbridge/web/workbench/pages/project.js";
import { analysisSection } from "../../src/growbridge/web/workbench/pages/round-analysis.js";
import { bindFormContext, formControls } from "../../src/growbridge/web/workbench/ui/forms.js";
import { answerNextDialog, assertNoPendingDialogAnswers, resetDialogs } from "./support/dialogs.mjs";
import { visibleText, visibleTextIncludingDetails } from "./support/leaks.mjs";
import { FIXTURES, renderPage, testCtx } from "./support/render-page.mjs";

afterEach(() => {
  assertNoPendingDialogAnswers();
  resetDialogs();
});

const PROJECT = FIXTURES["project.json"];
const ROUND = PROJECT.rounds[0];
const PARAMS = { projectId: PROJECT.project_id };

function elements(node, name) {
  const own = node.localName === name ? [node] : [];
  return [...own, ...[...(node.children || [])].flatMap((child) => elements(child, name))];
}
const hasClass = (node, name) => (node.getAttribute("class") || "").split(/\s+/).includes(name);
const settle = () => new Promise((resolve) => setImmediate(resolve));
const sectionTitled = (root, title) => elements(root, "section").find((node) => elements(node, "h2")[0]?.textContent === title);
const formIn = (root, title) => elements(sectionTitled(root, title), "form")[0];

// A page rendered as main.js does, with the notices it gives kept.
async function withNotices(page, params, options = {}) {
  const notices = [];
  const ctx = { ...testCtx(options), notify: (message, tone) => notices.push({ message, tone }) };
  bindFormContext(ctx);
  const module = await import(`../../src/growbridge/web/workbench/pages/${page}.js`);
  const { element } = await module.render(ctx, params);
  return { element, ctx, notices };
}

async function submit(form, values = {}) {
  if (Object.keys(values).length) formControls(form).set(values);
  form.dispatchEvent(new Event("submit"));
  await settle();
  await settle();
}

// --- the projects list -------------------------------------------------------------------------

test("the projects list has no id column and names the latest round", async () => {
  const { element } = await renderPage("projects", {}, { lang: "zh" });
  const heads = elements(element, "th").map((th) => th.textContent);
  assert.deepEqual(heads, ["名称", "轮次数", "最近一轮", "创建时间"]);
  const links = elements(element, "a").map((a) => a.textContent);
  assert.deepEqual(links, ["Lettuce light series", "第 1 轮", "dev light stage", "第 1 轮"]);
  const all = visibleTextIncludingDetails(element);
  for (const project of FIXTURES["projects.json"].projects) {
    assert.ok(!visibleText(element).includes(project.project_id));
    assert.ok(all.includes(project.project_id) && all.includes(project.latest_round.round_id));
  }
});

test("a new project is announced by its name and opens directly in the workspace", async () => {
  const went = [];
  const { element, ctx, notices } = await withNotices("projects", {}, {
    lang: "zh",
    answers: { "/projects": () => ({ project_id: "project-new-1" }) },
  });
  ctx.navigate = (href) => went.push(href);
  const form = formIn(element, zh["projects.new"]);
  const nameInput = elements(form, "input").find((node) => node.getAttribute("name") === "name");
  assert.equal(nameInput.getAttribute("placeholder"), zh["ws.quickstart.placeholder"]);
  await submit(form, { name: "Basil trial" });
  assert.deepEqual(notices, [{ message: "已创建项目 Basil trial。", tone: "ok" }]);
  const post = ctx.api.calls.find((call) => call.method === "POST" && call.path === "/projects");
  assert.deepEqual(post.body, { name: "Basil trial", language: "zh", welcome: true });
  assert.deepEqual(went, ["#/workspace?project=project-new-1"]);
  const advanced = elements(element, "details").find((node) => hasClass(node, "projects-advanced-new"));
  assert.ok(advanced);
  assert.equal(advanced.open, false);
});

// --- the project page ----------------------------------------------------------------------------

test("the project page puts the conversation and rounds first, then tasks, protocols, budget and holdouts", async () => {
  const { element } = await renderPage("project", PARAMS, { lang: "zh" });
  const titles = elements(element, "h2").map((h2) => h2.textContent);
  assert.deepEqual(titles, ["对话", "轮次", "目标与任务", "研究协议", "模型调用预算", "留出批次"]);
  const tasks = sectionTitled(element, "目标与任务");
  const region = elements(tasks, "div").find((node) => hasClass(node, "table-wrap"));
  assert.equal(region.getAttribute("aria-label"), "目标与任务");
});

test("the three editors are closed folds titled Edit…", async () => {
  const { element } = await renderPage("project", PARAMS, { lang: "zh" });
  for (const title of ["研究协议", "模型调用预算", "留出批次"]) {
    const folds = elements(sectionTitled(element, title), "details").filter((node) => !hasClass(node, "tech-details"));
    const editor = folds.find((node) => elements(node, "form").length > 0);
    assert.ok(editor, title);
    assert.equal(editor.open, false, title);
    assert.equal(elements(editor, "summary")[0].textContent, "编辑…", title);
  }
  const rounds = sectionTitled(element, "轮次");
  assert.equal(elements(rounds, "details").filter((node) => elements(node, "form").length > 0).length, 0);
  const english = await renderPage("project", PARAMS, { lang: "en" });
  const summaries = elements(sectionTitled(english.element, en["project.budget.title"]), "summary").map((s) => s.textContent);
  assert.ok(summaries.includes("Edit…"), summaries.join(", "));
});

test("an editor that brings back an unsent draft opens by itself", async () => {
  saveDraft(`budget:${PROJECT.project_id}`, { max_calls: "5", max_cost: "1" });
  const { element } = await renderPage("project", PARAMS, { lang: "zh" });
  const fold = (title) => elements(sectionTitled(element, title), "details").find((node) => hasClass(node, "edit-fold"));
  assert.equal(fold("模型调用预算").open, true);
  assert.equal(formControls(formIn(element, "模型调用预算")).get("max_calls"), "5");
  assert.equal(fold("研究协议").open, false);
});

test("rounds are named and their protocol read as a version; the round id is in the row's details", async () => {
  const { element } = await renderPage("project", PARAMS, { lang: "zh" });
  const rounds = sectionTitled(element, "轮次");
  assert.deepEqual(elements(rounds, "a").map((a) => a.textContent), ["第 1 轮"]);
  const text = visibleText(rounds);
  assert.ok(text.includes("协议「protocol-lettuce-light」，第 1 版"), text); // an id a person typed is their name for it
  assert.ok(!text.includes(ROUND.round_id), text);
  assert.ok(visibleTextIncludingDetails(rounds).includes(ROUND.round_id));
  const options = elements(rounds, "option").map((option) => option.textContent);
  assert.deepEqual(options, ["协议「protocol-lettuce-light」，第 1 版"]);
});

// A protocol the protocol form saved: its id is "protocol-<number>-<the project id's last six characters>".
const MADE_ID = "protocol-2-9abf5a";
const MADE = { "project.json": { ...PROJECT, rounds: [{ ...ROUND, protocol_id: MADE_ID }], protocols: [{ ...PROJECT.protocols[0], protocol_id: MADE_ID }] } };

test("a protocol the console saved is called by its number everywhere on the project page; its id is only in the details", async () => {
  for (const [lang, name] of [["zh", "协议 2，第 1 版"], ["en", "Protocol 2, version 1"]]) {
    const { element } = await renderPage("project", PARAMS, { lang, fixtures: MADE });
    const text = visibleText(element);
    assert.ok(!text.includes(MADE_ID), `${lang}: ${text}`);
    assert.ok(text.includes(name), `${lang}: ${text}`);
    const rounds = sectionTitled(element, (lang === "zh" ? zh : en)["project.rounds.title"]);
    assert.deepEqual(elements(rounds, "option").map((option) => option.textContent), [name]);
    assert.ok(visibleTextIncludingDetails(rounds).includes(MADE_ID), "the round row's details hold the protocol id");
    const protocols = sectionTitled(element, (lang === "zh" ? zh : en)["project.protocols.title"]);
    const table = elements(protocols, "table")[0];
    assert.ok(!visibleText(table).includes(MADE_ID) && visibleTextIncludingDetails(table).includes(MADE_ID));
  }
});

test("a round waiting for a choice says a stage stopped, with the stage id in the row's details", async () => {
  const stageId = `stage-${ROUND.round_id}-1`;
  const waiting = { ...PROJECT, rounds: [{ ...ROUND, state: "running", awaiting_choice: stageId }] };
  const { element } = await renderPage("project", PARAMS, { lang: "zh", fixtures: { "project.json": waiting } });
  const rounds = sectionTitled(element, "轮次");
  const text = visibleText(rounds);
  assert.ok(text.includes("阶段已停止，等待选择"), text);
  assert.ok(!text.includes(stageId), text);
  const folds = elements(rounds, "details").filter((node) => hasClass(node, "tech-details"));
  assert.equal(folds.length, 1);
  assert.ok(visibleTextIncludingDetails(folds[0]).includes(stageId));
  const english = await renderPage("project", PARAMS, { lang: "en", fixtures: { "project.json": waiting } });
  assert.ok(visibleText(english.element).includes(en["project.rounds.awaiting"]));
});

test("a round from before rounds had numbers is called an unnamed round", async () => {
  const unnumbered = (round) => Object.fromEntries(Object.entries(round).filter(([key]) => key !== "round_number"));
  const projects = { projects: FIXTURES["projects.json"].projects.map((row) => ({ ...row, latest_round: unnumbered(row.latest_round) })) };
  const list = await renderPage("projects", {}, { lang: "zh", fixtures: { "projects.json": projects } });
  assert.deepEqual(elements(list.element, "a").map((a) => a.textContent).filter((text) => text.includes("轮")), ["未命名轮次", "未命名轮次"]);
  const old = { ...PROJECT, rounds: [unnumbered(ROUND)] };
  const { element } = await renderPage("project", PARAMS, { lang: "en", fixtures: { "project.json": old } });
  assert.deepEqual(elements(sectionTitled(element, en["project.rounds.title"]), "a").map((a) => a.textContent), [en["name.round.unnamed"]]);
});

test("the task table names the owner role", async () => {
  const { element } = await renderPage("project", PARAMS, { lang: "zh" });
  const tasks = elements(sectionTitled(element, "目标与任务"), "table")[0];
  const owners = elements(tasks, "tr").slice(1).map((tr) => elements(tr, "td")[1].textContent);
  assert.deepEqual(owners, PROJECT.tasks.map((task) => zh[`chat.role.${task.owner_role}`] ?? "missing"));
});

const DEADLINE = 1_800_000_000;
const WAIT = { task_id: "task_lit", owner_role: "literature", state: "in_progress", deadline: DEADLINE };

function waitingCells(element) {
  const tasks = elements(sectionTitled(element, "目标与任务"), "table")[0];
  return elements(tasks, "tr").slice(1).map((tr) => elements(tr, "td")[3]);
}

test("the task table shows what a task waits for", async () => {
  const [first, ...rest] = PROJECT.tasks;
  const project = { ...PROJECT, tasks: [{ ...first, waiting_for: [WAIT] }, ...rest] };
  const { element } = await renderPage("project", PARAMS, { lang: "zh", fixtures: { "project.json": project } });
  const [waiting, ...others] = waitingCells(element);
  const text = visibleText(waiting);
  assert.ok(text.includes(zh["chat.role.literature"]), text);
  assert.ok(text.includes(zh["state.in_progress"]), text);
  assert.ok(text.includes("交给人"), text);
  assert.ok(visibleTextIncludingDetails(waiting).includes("task_lit"));
  assert.ok(others.length > 0 && others.every((cell) => visibleText(cell).trim() === "—"));
});

test("a dependency with no task shows its id", async () => {
  const [first, ...rest] = PROJECT.tasks;
  const gone = { task_id: "task_gone", owner_role: null, state: null, deadline: null };
  const project = { ...PROJECT, tasks: [{ ...first, waiting_for: [gone] }, ...rest] };
  const { element } = await renderPage("project", PARAMS, { lang: "en", fixtures: { "project.json": project } });
  const tasks = elements(sectionTitled(element, en["project.goals.title"]), "table")[0];
  const cell = elements(elements(tasks, "tr")[1], "td")[3];
  assert.ok(visibleTextIncludingDetails(cell).includes("task_gone"));
});

test("budget numbers carry no float noise", () => {
  const ctx = testCtx({ lang: "zh" });
  const view = budgetView(ctx, { budget: { calls_left: 1234, cost_left: 1.8300000000000001 } });
  const text = visibleText(view);
  assert.ok(text.includes("1.83") && !text.includes("1.8300000000000001"), text);
  assert.ok(text.includes("1,234"), text);
  assert.ok(text.includes(zh["project.budget.help"]), text);
  const english = visibleText(budgetView(testCtx({ lang: "en" }), { budget: { calls_left: 37, cost_left: 97.06714 } }));
  assert.ok(english.includes("37") && english.includes("97.07") && !english.includes("97.06714"), english);
  assert.equal(visibleText(budgetView(ctx, {})), zh["project.budget.none"]);
});

test("the budget reads as used of total, and an overspent cost is shown as it is", () => {
  const usage = { calls_left: 7, cost_left: 3.75, used_calls: 3, used_cost: 1.25, max_calls: 10, max_cost: 5 };
  const text = visibleText(budgetView(testCtx({ lang: "zh" }), { budget: usage }));
  assert.ok(text.includes(zh["project.budget.callsUsed"]) && text.includes("3 / 10"), text);
  assert.ok(text.includes(zh["project.budget.costUsed"]) && text.includes("1.25") && text.includes("5.00"), text);
  const over = visibleText(budgetView(testCtx({ lang: "en" }), { budget: { ...usage, used_cost: 5.5, cost_left: 0 } }));
  assert.ok(over.includes(en["project.budget.costUsed"]) && over.includes("5.50") && over.includes("5.00"), over);
  // an old server without the new fields keeps the left-over display
  const old = visibleText(budgetView(testCtx({ lang: "en" }), { budget: { calls_left: 37, cost_left: 97.06714 } }));
  assert.ok(old.includes(en["project.budget.callsLeft"]) && !old.includes(en["project.budget.callsUsed"]), old);
});

test("holdouts keep their id in the details and say how often they were read", async () => {
  const holdout = {
    holdout_id: "holdout_5c987768a8b544ad80c4af4c0af9a962",
    project_id: PROJECT.project_id,
    batch_ids: ["batch-3"],
    development_batch_ids: ["batch-1", "batch-2"],
    outcome_fields: ["canopy area"],
    registered_at: 1796594700,
    registered_by: "dev",
    reads: [
      { reader: "dev", at: 1796594710, label: "confirmatory", model_sha: "" },
      { reader: "dev", at: 1796594720, label: "exploratory", model_sha: "" },
    ],
  };
  const fixtures = { "holdouts.json": { holdouts: [holdout] } };
  const { element } = await renderPage("project", PARAMS, { lang: "zh", fixtures });
  const block = sectionTitled(element, "留出批次");
  const text = visibleText(block);
  assert.ok(text.includes("已读取 2 次"), text);
  assert.ok(text.includes(zh["project.holdouts.readsHelp"]), text);
  assert.ok(zh["project.holdouts.readsHelp"].includes("只有第一次读取（不论哪个模型）算确认性，之后都算探索性。"));
  assert.match(en["project.holdouts.readsHelp"], /only the first read, by any model, is confirmatory/i);
  assert.ok(!text.includes(holdout.holdout_id), text);
  assert.ok(visibleTextIncludingDetails(block).includes(holdout.holdout_id));
  assert.ok(!elements(block, "th").some((th) => th.textContent === zh["col.id"]));
});

test("the project page has no goal JSON editor; the goals section still lists tasks", async () => {
  const { element } = await renderPage("project", PARAMS, { lang: "zh" });
  const tasks = sectionTitled(element, "目标与任务");
  assert.equal(elements(tasks, "form").length, 0);
  assert.equal(elements(tasks, "textarea").length, 0);
  assert.ok(elements(tasks, "div").some((node) => hasClass(node, "table-wrap")));
  for (const key of ["project.goals.json", "project.goals.submit", "project.goals.saved"]) assert.ok(!(key in zh) && !(key in en), key);
  assert.ok(zh["project.goals.title"] && en["project.goals.title"]);
});

test("the protocol fold keeps the JSON editor under Advanced, and an old JSON draft still opens the fold", async () => {
  saveDraft(`protocol:${PROJECT.project_id}`, { text: "{}" });
  const { element } = await renderPage("project", PARAMS, { lang: "zh" });
  const section = sectionTitled(element, "研究协议");
  const fold = elements(section, "details").find((node) => hasClass(node, "edit-fold"));
  assert.equal(fold.open, true);
  const advanced = elements(fold, "details").find((node) => node !== fold && hasClass(node, "edit-fold"));
  assert.equal(elements(advanced, "summary")[0].textContent, zh["forms.advanced"]);
  assert.equal(advanced.open, true);
  assert.equal(elements(advanced, "textarea").length, 1);
});

// --- save notices that say what was saved (P-08) -------------------------------------------------

test("saving the budget or a holdout says what was saved", async () => {
  const { element, notices } = await withNotices("project", PARAMS, { lang: "zh" });
  await submit(formIn(element, "模型调用预算"), { max_calls: 50, max_cost: 20 });
  await submit(formIn(element, "留出批次"), { batch_ids: ["b-1"], development_batch_ids: ["d-1"], outcome_fields: ["fresh_mass"] });
  assert.deepEqual(
    notices.map((notice) => notice.message),
    ["已设置预算：50 次调用，费用上限 20.00", "已登记留出批次"],
  );
  const english = await withNotices("project", PARAMS, { lang: "en" });
  await submit(formIn(english.element, en["project.budget.title"]), { max_calls: 1500, max_cost: 2.5 });
  assert.equal(english.notices[0].message, "Budget set: 1,500 calls, cost limit 2.50");
});

test("starting a round does not name it by id", async () => {
  const { element, notices } = await withNotices("project", PARAMS, { lang: "zh" });
  await submit(formIn(element, "轮次"));
  assert.equal(notices.length, 1);
  assert.ok(!/round_|undefined/.test(notices[0].message), notices[0].message);
  assert.equal(notices[0].message, zh["project.roundStarted"]);
});

test("compute, round and analysis writes say what was done", async () => {
  const compute = await withNotices("compute", {}, { lang: "zh" });
  const forms = elements(compute.element, "form");
  const withButton = (label) => forms.find((form) => elements(form, "button").some((b) => b.textContent === label));
  await submit(withButton(zh["compute.balance.record"]), { cpu_hours: 120 });
  await submit(withButton(zh["compute.budget.set"]), { task_id: "task-1", cpu_hours: 10, storage_gb: 5 });
  assert.deepEqual(compute.notices.map((n) => n.message), ["已记录计算余额", "已设置任务预算"]);

  const stage = FIXTURES["round.json"].stages[0];
  const waiting = { ...FIXTURES["round.json"], state: "running", awaiting_choice: stage.stage_id };
  const round = await withNotices("round", { roundId: waiting.round_id }, { lang: "zh", fixtures: { "round.json": waiting } });
  answerNextDialog(true);
  await submit(formIn(round.element, zh["round.choiceTitle"]), { choice: "redo" });
  assert.deepEqual(round.notices.map((n) => n.message), [`已选择：${zh["round.choice.redo"]}`]);

  const notices = [];
  const ctx = { ...testCtx({ lang: "zh" }), notify: (message) => notices.push(message) };
  bindFormContext(ctx);
  const [freeze, run] = elements(await analysisSection(ctx, FIXTURES["round.json"]), "form");
  answerNextDialog(true);
  await submit(freeze, { script: "print(1)" });
  answerNextDialog(true);
  await submit(run, { snapshot_id: FIXTURES["analysis.json"].snapshots[0].snapshot_id });
  assert.deepEqual(notices, ["已锁定分析脚本", "已运行确认性分析"]);
});

test("every new save notice exists in both languages", () => {
  const keys = ["project.budget.saved", "project.holdouts.saved", "compute.balance.saved", "compute.budget.saved", "analysis.frozen", "analysis.ran", "round.chosen", "round.aborted"];
  for (const key of keys) assert.ok(zh[key] && en[key], key);
  assert.equal(zh["analysis.frozen"], "已锁定分析脚本");
  assert.equal(zh["analysis.ran"], "已运行确认性分析");
  assert.equal(zh["round.aborted"], "已中止本轮");
});

// --- the export buttons -------------------------------------------------------------------------

test("the project head has the project export button and each round row its own", async () => {
  const { element } = await renderPage("project", PARAMS, { lang: "en" });
  const head = elements(element, "header").find((node) => hasClass(node, "page-head"));
  const button = elements(head, "button").find((node) => node.textContent === "Export the whole project");
  assert.ok(button, "no export button in the page head");
  assert.equal(button.disabled, false);
  const rounds = sectionTitled(element, en["project.rounds.title"]);
  assert.ok(elements(rounds, "th").some((th) => th.textContent === "Export"));
  const rowButtons = elements(rounds, "button").filter((node) => node.getAttribute("aria-label") === "Export round");
  assert.equal(rowButtons.length, PROJECT.rounds.length);
});

test("a project with nothing frozen shows a disabled project button and says why", async () => {
  const fixtures = { "project.json": { ...PROJECT, export_ready: false } };
  const { element } = await renderPage("project", PARAMS, { lang: "zh", fixtures });
  const head = elements(element, "header").find((node) => hasClass(node, "page-head"));
  const button = elements(head, "button").find((node) => node.textContent === "导出整个项目");
  assert.equal(button.disabled, true);
  assert.match(head.textContent, /这个项目还没有任何一轮/);
});

// --- design checks on the protocols ------------------------------------------------------------

const CHECKED = PROJECT.protocols[0];
const BOOK = FIXTURES["rulebook.json"];
const ruleOf = (id) => BOOK.rules.find((rule) => rule.id === id);

test("a protocol row shows its design check", async () => {
  for (const lang of ["zh", "en"]) {
    const { element } = await renderPage("project", PARAMS, { lang });
    const t = (key, params) => (lang === "zh" ? zh : en)[key].replace(/\{(\w+)\}/g, (_, k) => params[k]);
    const shown = visibleText(sectionTitled(element, (lang === "zh" ? zh : en)["project.protocols.title"]));
    assert.ok(shown.includes(t("project.protocols.checkSummary", { n: 1 })));
    const all = visibleTextIncludingDetails(element);
    assert.ok(all.includes(t("project.protocols.checkVersion", { version: CHECKED.check.rulebook_version })));
    assert.ok(all.includes("R-001") && all.includes(lang === "zh" ? ruleOf("R-001").text_zh : ruleOf("R-001").text_en));
    assert.ok(!visibleText(element).includes("missing_control"));
  }
});

test("a protocol saved before checks existed says it was not checked", async () => {
  for (const lang of ["zh", "en"]) {
    const unchecked = { ...PROJECT, protocols: [{ ...CHECKED, check: null }] };
    const { element } = await renderPage("project", PARAMS, { lang, fixtures: { "project.json": unchecked } });
    const text = visibleText(sectionTitled(element, (lang === "zh" ? zh : en)["project.protocols.title"]));
    assert.ok(text.includes((lang === "zh" ? zh : en)["project.protocols.noCheck"]));
  }
});

test("protocol review rules are listed beside the editor", async () => {
  for (const lang of ["zh", "en"]) {
    const { element } = await renderPage("project", PARAMS, { lang });
    const text = visibleText(sectionTitled(element, (lang === "zh" ? zh : en)["project.protocols.title"]));
    assert.ok(text.includes("R-005") && text.includes(lang === "zh" ? ruleOf("R-005").text_zh : ruleOf("R-005").text_en));
    assert.ok(!text.includes("R-004"));
  }
});

test("the project page renders without a rulebook", async () => {
  const { element } = await renderPage("project", PARAMS, { lang: "en", fixtures: { "rulebook.json": null } });
  const text = visibleText(element);
  assert.ok(!text.includes("R-005") && !text.includes("null"));
  assert.ok(text.includes(en["project.protocols.checkSummary"].replace("{n}", "1")));
});
