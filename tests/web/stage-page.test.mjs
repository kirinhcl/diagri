import assert from "node:assert/strict";
import test from "node:test";

import { coalesce, FINISHED_REREAD_SECONDS, frozenReadings, keptIsFresh } from "../../src/growbridge/web/workbench/pages/stage.js";
import { timeline } from "../../src/growbridge/web/workbench/pages/stage-history.js";
import { correctionLinks } from "../../src/growbridge/web/workbench/pages/stage-measurements.js";

const finished = { state: "ended", state_at: 200 };
const windowTo = (end) => ({ value: { samples: [], window: { start: 100, end } } });

test("readings are kept only when their window ends at the stage's state_at", () => {
  const read = windowTo(200);
  assert.equal(frozenReadings(finished, read), read);
  assert.equal(frozenReadings({ state: "stopped", state_at: 200 }, read), read);
  assert.equal(frozenReadings(finished, windowTo(150)), null); // a stale running-window curve
  assert.equal(frozenReadings({ state: "running", state_at: 200 }, read), null);
  assert.equal(frozenReadings(finished, { error: new Error("x") }), null);
  assert.equal(frozenReadings(finished, undefined), null);
  assert.equal(frozenReadings(finished, { value: { samples: [], window: null } }), null);
  assert.equal(frozenReadings({ state: "ended" }, windowTo(200)), null); // no state_at to prove it
});

test("kept readings are read again after five minutes", () => {
  assert.equal(FINISHED_REREAD_SECONDS, 300);
  assert.equal(keptIsFresh(null, 1000), false);
  assert.equal(keptIsFresh(1000, 1000 + 299_999), true);
  assert.equal(keptIsFresh(1000, 1000 + 300_000), false);
});

// A run that waits until the test lets it finish.
function gatedRuns() {
  const runs = { started: 0, gates: [] };
  runs.fn = () => {
    runs.started += 1;
    return new Promise((resolve, reject) => runs.gates.push({ resolve, reject }));
  };
  runs.finish = async (index, error) => {
    const gate = runs.gates[index];
    if (error) gate.reject(error);
    else gate.resolve();
    await new Promise((resolve) => setImmediate(resolve)); // after every pending promise job
  };
  return runs;
}

test("coalesce runs once more after the current run, for every call made meanwhile", async () => {
  const runs = gatedRuns();
  const refresh = coalesce(runs.fn);
  const first = refresh();
  const second = refresh();
  const third = refresh();
  assert.equal(runs.started, 1);
  assert.equal(second, third);
  await runs.finish(0);
  await first;
  assert.equal(runs.started, 2); // the queued run reads again after the one in flight
  await runs.finish(1);
  await second;
  assert.equal(runs.started, 2);
});

test("coalesce starts afresh once everything settled, even after a failure", async () => {
  const runs = gatedRuns();
  const refresh = coalesce(runs.fn);
  const failing = assert.rejects(refresh(), /offline/);
  await runs.finish(0, new Error("offline"));
  await failing;
  const next = refresh();
  assert.equal(runs.started, 2);
  await runs.finish(1);
  await next;
});

test("a call queued behind a failed run still runs", async () => {
  const runs = gatedRuns();
  const refresh = coalesce(runs.fn);
  refresh().catch(() => {});
  const queued = refresh();
  await runs.finish(0, new Error("offline"));
  assert.equal(runs.started, 2);
  await runs.finish(1);
  await queued;
});

const move = (at, from, to, event = "e", detail = {}) => ({ at, from, to, event, detail });
const act = (at, kind, extra = {}) => ({ stage_id: "s1", at, kind, operator: "ann", ...extra });

test("timeline merges transitions and interventions by time, newest first", () => {
  const entries = timeline(
    [move(10, "pending_review", "running"), move(30, "running", "manual")],
    [act(20, "takeover"), act(40, "accepted", { differences: [] })],
  );
  assert.deepEqual(
    entries.map((entry) => [entry.at, entry.type]),
    [
      [40, "intervention"],
      [30, "transition"],
      [20, "intervention"],
      [10, "transition"],
    ],
  );
});

test("timeline puts an intervention before a transition of the same second", () => {
  const entries = timeline([move(5, "running", "manual")], [act(5, "takeover")]);
  assert.deepEqual(
    entries.map((entry) => entry.type),
    ["intervention", "transition"],
  );
});

test("an intervention's detail leaves out what the line already says", () => {
  const [entry] = timeline([], [act(1, "accepted", { differences: [], accepted: true })]);
  assert.deepEqual(entry.detail, { differences: [], accepted: true });
  assert.equal(entry.operator, "ann");
  assert.equal(entry.kind, "accepted");
});

test("timeline accepts missing lists and does not change its input", () => {
  assert.deepEqual(timeline(undefined, null), []);
  const history = [move(2, "a", "b"), move(1, "b", "c")];
  const copy = structuredClone(history);
  timeline(history, []);
  assert.deepEqual(history, copy);
});

test("correctionLinks marks both ends of each correction", () => {
  const links = correctionLinks([
    { id: "m1", corrects: null },
    { id: "m2", corrects: "m1" },
    { id: "m3", corrects: "m2" },
    { id: "m4", corrects: "m1" },
  ]);
  assert.deepEqual(links.get("m1"), { corrects: null, correctedBy: ["m2", "m4"] });
  assert.deepEqual(links.get("m2"), { corrects: "m1", correctedBy: ["m3"] });
  assert.deepEqual(links.get("m3"), { corrects: "m2", correctedBy: [] });
  assert.deepEqual(links.get("m4"), { corrects: "m1", correctedBy: [] });
});

test("a correction of a record not in the list still names it", () => {
  const links = correctionLinks([{ id: "m9", corrects: "gone" }]);
  assert.deepEqual(links.get("m9"), { corrects: "gone", correctedBy: [] });
  assert.equal(links.has("gone"), false);
  assert.equal(correctionLinks(undefined).size, 0);
});

// --- final review: a poll that rebuilds the chart or the tasks keeps what the reader opened (F11) --
import { FIXTURES, renderPage } from "./support/render-page.mjs";

const descendantsOf = (node) => [...(node.children || [])].flatMap((child) => [child, ...descendantsOf(child)]);
const classed = (name) => (node) => (node.getAttribute("class") || "").split(/\s+/).includes(name);
const part = (element, name) => descendantsOf(element).find(classed(`stage-part-${name}`));
const folds = (node) => descendantsOf(node).filter((child) => child.localName === "details");

// The running stage page, with the next poll bringing one more sample and a later "now" for the tasks.
const TASKS = FIXTURES["manual-tasks.json"];
const HOURLY = Array.from({ length: 12 }, (_, i) => {
  const due = TASKS.now - (12 - i) * 3600;
  const record = { id: `taskrec_${i}`, task_id: "canopy-photo", kind: "photo", due_at: due, outcome: "done", done_at: due + 60, operator: "dev" };
  return { task_id: "canopy-photo", kind: "photo", due_at: due, make_up_allowed: false, seconds: null, status: "done", record };
});

async function runningStagePage() {
  const stage = { ...FIXTURES["stage.json"], state: "running" };
  const tasks = { ...TASKS, stage_state: "running", occurrences: HOURLY };
  const page = await renderPage("stage", { stageId: stage.stage_id }, { fixtures: { "stage.json": stage, "manual-tasks.json": tasks } });
  const get = page.ctx.api.get;
  page.nextPoll = () => {
    page.ctx.api.get = async (path) => {
      const value = await get(path);
      if (path.includes("/readings")) {
        const last = value.samples[value.samples.length - 1];
        return { ...value, samples: [...value.samples, { ...last, timestamp: last.timestamp + 300 }], total_samples: value.total_samples + 1 };
      }
      return path.endsWith("/manual-tasks") ? { ...value, now: value.now + 120 } : value;
    };
  };
  return page;
}

test("the stage chart's legend and data-table folds stay open when a new sample redraws it", async () => {
  const page = await runningStagePage();
  const readings = part(page.element, "readings");
  const chartFolds = folds(readings).filter((fold) => fold.getAttribute("data-fold"));
  assert.ok(chartFolds.length >= 2, "the chart has a legend and data tables");
  const [legend, table] = [chartFolds.find((fold) => fold.getAttribute("data-fold").endsWith(":legend")), chartFolds.find((fold) => fold.getAttribute("data-fold").endsWith(":table"))];
  legend.setAttribute("open", "");
  table.setAttribute("open", "");
  page.nextPoll();
  await page.refresh();
  const after = folds(readings);
  assert.ok(!after.includes(legend), "the chart was drawn again");
  const open = after.filter((fold) => fold.hasAttribute("open")).map((fold) => fold.getAttribute("data-fold"));
  assert.deepEqual(open.sort(), [legend.getAttribute("data-fold"), table.getAttribute("data-fold")].sort());
});

test("the tasks' row details, earlier tasks and rules stay open when the minute turns", async () => {
  const page = await runningStagePage();
  const tasks = part(page.element, "tasks");
  const rules = folds(tasks).find(classed("tasks-rules"));
  const older = folds(tasks).find(classed("tasks-older"));
  const [rowFold, otherRow] = folds(tasks).filter(classed("tech-details"));
  assert.ok(rules && older && rowFold && otherRow);
  for (const fold of [rules, older, rowFold]) fold.setAttribute("open", "");
  const rowText = rowFold.textContent;
  page.nextPoll();
  await page.refresh();
  const after = folds(tasks);
  assert.ok(!after.includes(rules), "the tasks were drawn again");
  assert.ok(after.find(classed("tasks-rules")).hasAttribute("open"));
  assert.ok(after.find(classed("tasks-older")).hasAttribute("open"));
  const openRows = after.filter(classed("tech-details")).filter((fold) => fold.hasAttribute("open"));
  assert.deepEqual(openRows.map((fold) => fold.textContent), [rowText], "only the same occurrence's details are open again");
});

// --- the pump-off: in every state, a new request each time, its result in the log ------------------
import { ApiError } from "../../src/growbridge/web/workbench/api.js";
import { PUMP_OFF_MERGE_MS } from "../../src/growbridge/web/workbench/pages/greenhouse-devices.js";
import { answerNextDialog, resetDialogs } from "./support/dialogs.mjs";
import { visibleText } from "./support/leaks.mjs";

const settled = () => new Promise((resolve) => setTimeout(resolve, 0));

async function pumpOffPage(state, answer, lang = "en") {
  const stage = { ...FIXTURES["stage.json"], state };
  const page = await renderPage("stage", { stageId: stage.stage_id }, { lang, fixtures: { "stage.json": stage }, answers: { "/pump/off": answer } });
  const label = lang === "en" ? "Switch the pump off" : "关闭水泵";
  page.offButtons = () => descendantsOf(page.element).filter((node) => node.localName === "button" && node.textContent === label);
  page.press = async () => {
    answerNextDialog(true);
    page.offButtons()[0].dispatchEvent(new Event("click"));
    for (let i = 0; i < 5; i += 1) await settled();
    resetDialogs();
  };
  page.sent = () => page.ctx.api.calls.filter((call) => call.method === "POST");
  return page;
}

test("every state of a stage offers one pump-off, sent without the stage", async () => {
  for (const state of ["pending_review", "running", "paused", "manual", "recovery_check", "ended", "stopped"]) {
    const page = await pumpOffPage(state, () => ({ state: "confirmed" }));
    assert.equal(page.offButtons().length, 1, state);
    await page.press();
    assert.deepEqual(page.sent().map((call) => [call.path, Object.keys(call.body)]), [["/pump/off", ["request_id"]]], state);
    assert.match(visibleText(page.element), /The read-back shows the pump is off\./, state);
  }
});

test("the stage page says each result of a pump-off, and keeps it when the page is read again", async () => {
  const refuses = (status, code, details) => () => {
    throw new ApiError(status, code, "said by the server", [], details);
  };
  const cases = [
    [() => ({ state: "unknown" }), "en", /was not confirmed.*may still be on.*on site/],
    [() => ({ state: "failed" }), "zh", /没有确认水泵已关，水泵可能还开着。/],
    [refuses(403, "not_connected", { reason: "no_live_link", params: { device_id: "x" } }), "en", /No pump-off was sent\./],
    [refuses(0, "network", {}), "zh", /没有收到结果，不知道水泵是否已关。/],
  ];
  for (const [answer, lang, expected] of cases) {
    const page = await pumpOffPage("running", answer, lang);
    await page.press();
    await page.refresh();
    assert.match(visibleText(page.element), expected);
  }
});

test("a pump-off that never gets an answer frees the button after a few seconds, and says it is under way", async (t) => {
  const ends = [];
  const page = await pumpOffPage("running", () => new Promise((resolve) => ends.push(resolve)));
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const later = async () => {
    for (let i = 0; i < 10; i += 1) await new Promise((resolve) => setImmediate(resolve));
  };
  const press = async () => {
    answerNextDialog(true);
    page.offButtons()[0].dispatchEvent(new Event("click"));
    await later();
    resetDialogs();
  };
  await press();
  assert.match(visibleText(page.element), /The pump-off is being sent/);
  assert.equal(page.offButtons()[0].disabled, true);
  t.mock.timers.tick(PUMP_OFF_MERGE_MS);
  await later();
  assert.equal(page.offButtons()[0].disabled, false);

  await press();
  assert.equal(page.sent().length, 2);
  ends[1]({ state: "unknown" });
  await later();
  ends[0]({ state: "confirmed" });
  await later();
  const text = visibleText(page.element);
  assert.doesNotMatch(text, /being sent/);
  // each press keeps its own entry, the latest on top: the late answer does not replace it
  const [latest, earlier] = [text.indexOf("may still be on"), text.indexOf("The read-back shows")];
  assert.ok(latest >= 0 && latest < earlier, text);
});

// --- keeping a stage paused whose pause would end by itself ------------------------------------------
const KEEP = {
  en: { label: "Keep paused", reason: "Reason (optional)", note: /This pause may end by itself\. Press this and the stage stays paused until a person resumes it\./, before: /by itself if the conditions are met/, after: /when a person resumes it/ },
  zh: { label: "保持暂停", reason: "原因（可选）", note: /这次暂停可能会自己结束。按下后，阶段一直停到有人恢复它。/, before: /条件满足时自动恢复/, after: /等人恢复/ },
};

async function pausedPage(lang, resumes) {
  const stage = { ...FIXTURES["stage.json"], state: "paused", paused_at: 1796594000, resumes_by_itself: resumes };
  const page = await renderPage("stage", { stageId: stage.stage_id }, { lang, fixtures: { "stage.json": stage } });
  const { get, post } = page.ctx.api;
  let kept = false;
  page.ctx.api.post = async (path, body, ...rest) => {
    const answer = await post(path, body, ...rest);
    kept = kept || path.endsWith("/pause");
    return answer;
  };
  page.ctx.api.get = async (path) => {
    const value = await get(path);
    return kept && path === `/stages/${encodeURIComponent(stage.stage_id)}` ? { ...value, resumes_by_itself: false } : value;
  };
  page.group = () => descendantsOf(page.element).find((node) => node.getAttribute("data-action") === "keep_paused");
  page.path = `/stages/${encodeURIComponent(stage.stage_id)}/pause`;
  return page;
}

for (const lang of ["en", "zh"]) {
  test(`the stage page keeps a stage paused, and then no longer offers it (${lang})`, async () => {
    const words = KEEP[lang];
    const page = await pausedPage(lang, true);
    const first = descendantsOf(part(page.element, "actions")).find((node) => node.getAttribute("data-action"));
    assert.ok(first && first === page.group(), "it is the first control");
    assert.match(visibleText(page.group()), words.note);
    assert.ok(visibleText(page.group()).includes(words.reason));
    assert.match(visibleText(part(page.element, "status")), words.before);
    const inside = descendantsOf(page.group());
    assert.equal(inside.find((node) => node.localName === "button").textContent, words.label);
    inside.find((node) => node.localName === "input").value = "roots";
    inside.find((node) => node.localName === "form").dispatchEvent(new Event("submit", { cancelable: true }));
    for (let i = 0; i < 10; i += 1) await settled();

    const sent = page.ctx.api.calls.filter((call) => call.method === "POST");
    assert.deepEqual(sent.map((call) => [call.path, call.body]), [[page.path, { reason: "roots" }]]);
    assert.equal(page.group(), undefined);
    assert.match(visibleText(part(page.element, "status")), words.after);
    assert.doesNotMatch(visibleText(part(page.element, "status")), words.before);
  });
}

test("a pause that waits for a person anyway offers no such button", async () => {
  const page = await pausedPage("en", false);
  assert.equal(page.group(), undefined);
  assert.doesNotMatch(visibleText(page.element), /Keep paused/);
});

test("pressing again after no answer came is a new request", async () => {
  let presses = 0;
  const page = await pumpOffPage("recovery_check", () => {
    presses += 1;
    if (presses === 1) throw new ApiError(0, "network", "offline");
    return { state: "confirmed" };
  });
  await page.press();
  await page.press();
  const [first, second] = page.sent().map((call) => call.body.request_id);
  assert.match(first, /^[a-zA-Z0-9_-]{8,100}$/);
  assert.ok(second && first !== second);
});
