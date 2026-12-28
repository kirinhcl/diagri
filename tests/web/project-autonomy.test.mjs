// The autonomy switch on the project page: what it says, who may use it, and what it sends.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import en from "../../src/growbridge/web/workbench/i18n/en.js";
import zh from "../../src/growbridge/web/workbench/i18n/zh.js";
import { formControls } from "../../src/growbridge/web/workbench/ui/forms.js";
import { answerNextDialog, assertNoPendingDialogAnswers, resetDialogs } from "./support/dialogs.mjs";
import { visibleText } from "./support/leaks.mjs";
import { autonomySection } from "../../src/growbridge/web/workbench/pages/project-autonomy.js";
import { FIXTURES, renderPage, testCtx } from "./support/render-page.mjs";

afterEach(() => {
  assertNoPendingDialogAnswers();
  resetDialogs();
});

const PROJECT = FIXTURES["project.json"];
const PARAMS = { projectId: PROJECT.project_id };
const PATH = `/projects/${PROJECT.project_id}/autonomy`;
const DAY = 86400;
const NOW = 1798113600; // 2026-12-24 12:00 UTC
const OFF = {
  state: "off", switched_by: null, switched_at: null, until: null, ended_by: null, ended_at: null, end_reason: null,
  can_switch: true, notifies: false, now: NOW, default_days: 14, max_days: 30,
};
const ON = { ...OFF, state: "on", switched_by: "alice", switched_at: NOW - DAY, until: NOW + 13 * DAY };

function elements(node, name) {
  const own = node.localName === name ? [node] : [];
  return [...own, ...[...(node.children || [])].flatMap((child) => elements(child, name))];
}
const settle = () => new Promise((resolve) => setImmediate(resolve));
const TABLES = { en, zh };

async function shown(autonomy, lang = "en") {
  const fixtures = { "project.json": { ...PROJECT, autonomy } };
  const page = await renderPage("project", PARAMS, { lang, fixtures, now: NOW, timezone: "UTC" });
  const title = TABLES[lang]["project.autonomy.title"];
  const block = elements(page.element, "section").find((node) => elements(node, "h2")[0]?.textContent === title);
  return { ...page, block, text: block ? visibleText(block) : "" };
}
const sent = (ctx) => ctx.api.calls.filter((call) => call.method === "POST").map(({ path, body }) => ({ path, body }));
const buttonNamed = (root, text) => elements(root, "button").find((node) => node.textContent === text);

test("a server without the switch sends nothing about it, and the page shows nothing", async () => {
  const { element } = await renderPage("project", PARAMS, { lang: "en" });
  assert.ok(!visibleText(element).includes(en["project.autonomy.title"]));
});

test("the page says plainly that the switch has no effect yet, on or off, in both languages", async () => {
  for (const lang of ["en", "zh"]) {
    for (const state of [OFF, ON]) {
      const { text } = await shown(state, lang);
      assert.ok(text.includes(TABLES[lang]["project.autonomy.noEffect"]), text);
      assert.ok(text.includes(TABLES[lang]["project.autonomy.meaning"]), text);
    }
  }
  assert.match(en["project.autonomy.noEffect"], /no effect yet/);
  assert.match(zh["project.autonomy.noEffect"], /还没有任何作用/);
});

test("it can be switched on for 1 to 30 days, 14 at first, each with its date", async () => {
  const { ctx, block } = await shown(OFF);
  const options = elements(block, "option");
  assert.equal(options.length, 30);
  assert.equal(options[0].textContent, "1 day, until 25 Dec 12:00");
  assert.equal(options[13].textContent, "14 days, until 7 Jan 2027 12:00");
  const form = elements(block, "form")[0];
  assert.equal(formControls(form).get("days"), "14");

  form.dispatchEvent(new Event("submit"));
  await settle();
  await settle();

  assert.deepEqual(sent(ctx), [{ path: PATH, body: { on: true, days: 14 } }]);
});

test("while it is on, the page says who switched it on, when and until when", async () => {
  const { ctx, block, text } = await shown(ON);
  for (const part of ["On", "alice", "23 Dec 12:00", "6 Jan 2027 12:00"]) assert.ok(text.includes(part), `${part}: ${text}`);

  answerNextDialog(true);
  buttonNamed(block, en["project.autonomy.off"]).dispatchEvent(new Event("click"));
  await settle();
  await settle();

  assert.deepEqual(sent(ctx), [{ path: PATH, body: { on: false } }]);
});

test("after its end the page says when and why it ended", async () => {
  const cases = { expired: null, switched_off: "alice", owner_changed: null, account_disabled: null, clock_changed: null, recovery_changed: null };
  for (const lang of ["en", "zh"]) {
    for (const [reason, by] of Object.entries(cases)) {
      const ended = { ...ON, state: "off", ended_at: NOW - 60, ended_by: by, end_reason: reason };
      const { block, text } = await shown(ended, lang);
      assert.ok(text.includes(TABLES[lang][`project.autonomy.ended.${reason}`]), `${lang} ${reason}: ${text}`);
      assert.ok(text.includes("alice"), text);
      assert.ok(!buttonNamed(block, TABLES[lang]["project.autonomy.off"]));
      assert.equal(elements(block, "form").length, 1);
    }
  }
});

test("when the server cannot tell the time, the page says it counts as off and offers both", async () => {
  const { block, text } = await shown({ ...ON, state: "unsure" });
  assert.ok(text.includes(en["project.autonomy.state.unsure"]), text);
  assert.ok(buttonNamed(block, en["project.autonomy.off"]));
});

test("the notice says switched on only when the server says it is on", async () => {
  for (const [state, key] of [["on", "project.autonomy.savedOn"], ["unsure", "project.autonomy.savedUnsure"]]) {
    const notices = [];
    const ctx = { ...testCtx({ lang: "en", now: NOW, answers: { [PATH]: () => ({ ...ON, state }) } }), notify: (text) => notices.push(text) };
    const block = autonomySection(ctx, { ...PROJECT, autonomy: OFF });
    elements(block, "form")[0].dispatchEvent(new Event("submit"));
    await settle();
    await settle();
    assert.deepEqual(notices, [en[key]]);
  }
});

test("only a server without a notification channel says that nothing is sent", async () => {
  assert.ok((await shown(OFF)).text.includes(en["project.autonomy.notPushed"]));
  assert.ok(!(await shown({ ...OFF, notifies: true })).text.includes(en["project.autonomy.notPushed"]));
});

test("someone who is not the owner sees the state and no control", async () => {
  const { block, text } = await shown({ ...ON, can_switch: false });
  assert.ok(text.includes("alice") && text.includes(en["project.autonomy.ownerOnly"]), text);
  assert.equal(elements(block, "form").length + elements(block, "button").length, 0);
});
