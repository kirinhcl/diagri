// The manual device panel on the Greenhouses page (design 2026-12-07).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test, { afterEach } from "node:test";

import { ApiError } from "../../src/growbridge/web/workbench/api.js";
import en from "../../src/growbridge/web/workbench/i18n/devices.en.js";
import zh from "../../src/growbridge/web/workbench/i18n/devices.zh.js";
import { devicesSection, hasDevices, PUMP_OFF_MERGE_MS } from "../../src/growbridge/web/workbench/pages/greenhouse-devices.js";
import { hrefFor } from "../../src/growbridge/web/workbench/router.js";
import { answerNextDialog, assertNoPendingDialogAnswers, openDialogs, resetDialogs } from "./support/dialogs.mjs";
import { visibleText } from "./support/leaks.mjs";
import { FIXTURES, renderPage, testCtx } from "./support/render-page.mjs";

const VIEW = FIXTURES["greenhouse-devices.json"];
const ROW = { id: "gh-01", name: "Greenhouse 1", state: "mine", controlled: true };
const REQUEST_ID = /^[a-zA-Z0-9_-]{8,100}$/;
const SOURCE = new URL("../../src/growbridge/web/workbench/pages/greenhouse-devices.js", import.meta.url);

const descendants = (node) => [...(node.children || [])].flatMap((child) => [child, ...descendants(child)]);
const sliders = (element) => descendants(element).filter((el) => el.getAttribute("type") === "range");
const buttons = (element) => descendants(element).filter((el) => el.nodeName === "BUTTON");
const button = (element, text) => buttons(element).find((el) => el.textContent === text);
const posts = (ctx) => ctx.api.calls.filter((call) => call.method === "POST");
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
const closed = (reason, params = {}) => ({
  ...VIEW,
  mode: "closed",
  session: null,
  actions: [],
  stage_id: params.stage_id ?? null,
  refusal: { code: "state", reason, params: { greenhouse_id: "gh-01", ...params }, message: "refused" },
});

afterEach(() => {
  try {
    assertNoPendingDialogAnswers();
  } finally {
    resetDialogs();
  }
});

test("closed reason replaces the controls", async () => {
  const ctx = testCtx({ lang: "en" });
  const free = devicesSection(ctx, ROW, closed("hand_not_taken"));

  assert.equal(sliders(free).length, 0);
  button(free, "Take the devices by hand").dispatchEvent(new Event("click"));
  await flush();
  assert.deepEqual(posts(ctx).map((call) => call.path), ["/greenhouses/gh-01/hand"]);

  const running = devicesSection(ctx, ROW, closed("devices_stage_running", { stage_id: "stage-1" }));
  assert.equal(sliders(running).length, 0);
  assert.equal(button(running, "Take the devices by hand"), undefined);
  assert.match(visibleText(running), /A stage is running in this greenhouse/);
  const link = descendants(running).find((el) => el.nodeName === "A");
  assert.equal(link.getAttribute("href"), hrefFor("stage", { stageId: "stage-1" }));
});

test("a closed panel still says which power outlets are off", () => {
  const ctx = testCtx({ lang: "en" });
  for (const view of [closed("hand_not_taken"), closed("devices_stage_running", { stage_id: "stage-1" })]) {
    const text = visibleText(devicesSection(ctx, ROW, view));
    assert.match(text, /O3 Fan: the power outlet is off\. Safety rules cannot run it until it is switched on\./);
    assert.doesNotMatch(text, /O2 Exhaust: the power outlet is off/);
  }
});

test("an outlet whose state was not read offers to switch it on, the direction that keeps air moving", () => {
  const ctx = testCtx({ lang: "en" });
  const unread = { ...VIEW, outlets: VIEW.outlets.map((outlet) => (outlet.number === 2 ? { ...outlet, on: null } : outlet)) };
  const element = devicesSection(ctx, ROW, unread);

  const labels = buttons(element).map((el) => el.getAttribute("aria-label")).filter(Boolean);
  assert.ok(labels.includes("O2 Exhaust: switch on"), labels.join(", "));
});

test("taking and handing back read the whole page again, so the device tests follow", async () => {
  const ctx = testCtx({ lang: "en" });
  let reloads = 0;
  ctx.reload = () => (reloads += 1);

  button(devicesSection(ctx, ROW, closed("hand_not_taken")), "Take the devices by hand").dispatchEvent(new Event("click"));
  await flush();
  button(devicesSection(ctx, ROW, VIEW), "Hand back").dispatchEvent(new Event("click"));
  await flush();

  assert.equal(reloads, 2);
  assert.deepEqual(posts(ctx).map((call) => call.path), ["/greenhouses/gh-01/hand", "/greenhouses/gh-01/hand/back"]);
  assert.equal(ctx.api.calls.filter((call) => call.method === "GET").length, 0);
});

test("renders three sliders with their ranges and read-back", () => {
  const element = devicesSection(testCtx({ lang: "en" }), ROW, VIEW);
  const shown = sliders(element).map((el) => [el.getAttribute("name"), el.getAttribute("min"), el.getAttribute("max"), el.value]);

  assert.deepEqual(shown, [
    ["light", "0", "100", "60"],
    ["exhaust", "0", "100", "30"],
    ["fan", "0", "10", "4"],
  ]);
  const text = visibleText(element);
  assert.match(text, /Controller: 60 %/);
  assert.match(text, /Controller: 4 \/ 10/);
  assert.match(text, /Hand back/);
});

test("power outlet is off under exhaust and fan", () => {
  const ctx = testCtx({ lang: "en" });
  const both = { ...VIEW, outlets: VIEW.outlets.map((row) => (row.number === 2 ? { ...row, on: false } : row)) };
  const count = (view) => (visibleText(devicesSection(ctx, ROW, view)).match(/Power outlet is off/g) || []).length;

  assert.equal(count(VIEW), 1); // O3, the fan's
  assert.equal(count(both), 2);
});

test("only switch outlets get a switch", () => {
  const element = devicesSection(testCtx({ lang: "en" }), ROW, VIEW);
  const switches = buttons(element).filter((el) => /^Switch (on|off)$/.test(el.textContent));
  const text = visibleText(element);

  assert.deepEqual(switches.map((el) => el.getAttribute("aria-label")), ["O2 Exhaust: switch off", "O3 Fan: switch on"]);
  assert.match(text, /O1 .*Switches with the light/);
  assert.match(text, /O4 .*Runs the pump/);
  assert.match(text, /O5 .*Not in use/);
});

test("switching an outlet off asks first", async () => {
  const ctx = testCtx({ lang: "en" });
  const element = devicesSection(ctx, ROW, VIEW);
  const off = button(element, "Switch off");

  off.dispatchEvent(new Event("click"));
  await flush();
  const [dialog] = openDialogs();
  assert.match(dialog.textContent, /Switch off O2 Exhaust\?/);
  assert.match(dialog.textContent, /safety rules cannot run it either/);
  answerNextDialog(false);
  await flush();
  assert.equal(posts(ctx).length, 0);

  answerNextDialog(true);
  off.dispatchEvent(new Event("click"));
  await flush();
  button(element, "Switch on").dispatchEvent(new Event("click")); // on: no question
  await flush();
  const [first, second] = posts(ctx);
  assert.deepEqual([first.path, first.body.on], ["/greenhouses/gh-01/devices/outlet/2", false]);
  assert.deepEqual([second.path, second.body.on], ["/greenhouses/gh-01/devices/outlet/3", true]);
  assert.match(first.body.request_id, REQUEST_ID);
});

test("queues only the latest value while one is in flight", async () => {
  let release;
  const answers = { "/greenhouses/gh-01/devices/level/light": () => new Promise((resolve) => (release = resolve)) };
  const ctx = testCtx({ lang: "en", answers });
  const light = sliders(devicesSection(ctx, ROW, VIEW)).find((el) => el.getAttribute("name") === "light");
  const levels = () => posts(ctx).map((call) => call.body.level);

  for (const value of ["10", "20", "30"]) {
    light.value = value;
    light.dispatchEvent(new Event("change"));
  }
  await flush();
  assert.deepEqual(levels(), [10]);
  release({});
  await flush();
  assert.deepEqual(levels(), [10, 30]);
  release({});
  await flush();
  assert.deepEqual(levels(), [10, 30]);
  const ids = posts(ctx).map((call) => call.body.request_id);
  assert.ok(ids.every((id) => REQUEST_ID.test(id)) && ids[0] !== ids[1]);
  assert.ok(ctx.api.calls.some((call) => call.method === "GET" && call.path === "/greenhouses/gh-01/devices"));
});

const exhaustSlider = (element) => sliders(element).find((el) => el.getAttribute("name") === "exhaust");
const withMinimum = { ...VIEW, min_running_levels: { exhaust: 25 } };

test("the exhaust slider sends nothing between off and the controller's minimum", async () => {
  const ctx = testCtx({ lang: "en" });
  const element = devicesSection(ctx, ROW, withMinimum);
  const exhaust = exhaustSlider(element);
  const levels = () => posts(ctx).map((call) => call.body.level);

  exhaust.value = "20";
  exhaust.dispatchEvent(new Event("input"));
  exhaust.dispatchEvent(new Event("change"));
  await flush();
  assert.deepEqual(levels(), []);
  assert.match(visibleText(element), /The controller runs Exhaust only from 25 %/);

  for (const value of ["25", "0"]) {
    exhaust.value = value;
    exhaust.dispatchEvent(new Event("change"));
    await flush();
  }
  assert.deepEqual(levels(), [25, 0]);
});

test("letting go below the minimum drops a queued level but lets the write in flight finish", async () => {
  let release;
  const answers = { "/greenhouses/gh-01/devices/level/exhaust": () => new Promise((resolve) => (release = resolve)) };
  const ctx = testCtx({ lang: "en", answers });
  const exhaust = exhaustSlider(devicesSection(ctx, ROW, withMinimum));
  const levels = () => posts(ctx).map((call) => call.body.level);

  for (const value of ["40", "50", "20"]) {
    exhaust.value = value;
    exhaust.dispatchEvent(new Event("change"));
  }
  await flush();
  assert.deepEqual(levels(), [40]);
  release({});
  await flush();
  assert.deepEqual(levels(), [40]);
  assert.ok(ctx.api.calls.some((call) => call.method === "GET" && call.path === "/greenhouses/gh-01/devices"));

  exhaust.value = "60";
  exhaust.dispatchEvent(new Event("change"));
  await flush();
  assert.deepEqual(levels(), [40, 60]);
});

test("moving the exhaust slider back to a level it runs at clears the minimum note", () => {
  const element = devicesSection(testCtx({ lang: "en" }), ROW, withMinimum);
  const exhaust = exhaustSlider(element);

  exhaust.value = "20";
  exhaust.dispatchEvent(new Event("input"));
  exhaust.value = "40";
  exhaust.dispatchEvent(new Event("input"));

  assert.doesNotMatch(visibleText(element), /only from/);
});

test("without a stated minimum every exhaust level is sent", async () => {
  const ctx = testCtx({ lang: "en" });
  const exhaust = exhaustSlider(devicesSection(ctx, ROW, VIEW));

  exhaust.value = "20";
  exhaust.dispatchEvent(new Event("change"));
  await flush();

  assert.deepEqual(posts(ctx).map((call) => call.body.level), [20]);
});

test("the minimum note reads in Chinese", () => {
  const element = devicesSection(testCtx({ lang: "zh" }), ROW, withMinimum);
  const exhaust = exhaustSlider(element);

  exhaust.value = "20";
  exhaust.dispatchEvent(new Event("input"));

  assert.match(visibleText(element), /控制器只从 25 % 起运行排风/);
});

test("the pump runs at most max_pump_seconds and asks first", async () => {
  const ctx = testCtx({ lang: "en" });
  const element = devicesSection(ctx, ROW, VIEW);
  const seconds = descendants(element).find((el) => el.getAttribute("name") === "seconds");

  assert.equal(seconds.getAttribute("max"), "5");
  seconds.value = "2";
  answerNextDialog(true);
  button(element, "Run the pump").dispatchEvent(new Event("click"));
  await flush();
  button(element, "Pump off").dispatchEvent(new Event("click"));
  await flush();
  const [run, off] = posts(ctx);
  assert.deepEqual([run.path, run.body.seconds], ["/greenhouses/gh-01/devices/pump", 2]);
  assert.equal(off.path, "/greenhouses/gh-01/devices/pump/off");
});

test("a device that cannot be read keeps the controls closed but the pump can go off", () => {
  const unread = { code: "state", reason: "state_unreadable", params: {}, message: "no answer" };
  const element = devicesSection(testCtx({ lang: "en" }), ROW, { ...VIEW, state: null, state_error: unread });
  const text = visibleText(element);

  assert.equal(sliders(element).length, 0);
  assert.equal(button(element, "Switch off"), undefined);
  assert.match(text, /The device state could not be read/);
  assert.ok(button(element, "Pump off") && button(element, "Refresh"));
});

const OFF = "/greenhouses/gh-01/devices/pump/off";
const pressOff = async (element, label = "Pump off") => {
  button(element, label).dispatchEvent(new Event("click"));
  await flush();
  await flush();
};
const refuses = (status, code, details = {}) => () => {
  throw new ApiError(status, code, "said by the server", [], details);
};

test("the pump can be switched off however the panel is open, with one button", async () => {
  const unread = { code: "state", reason: "state_unreadable", params: {}, message: "no answer" };
  const views = [
    VIEW,
    { ...VIEW, mode: "takeover", session: null },
    { ...VIEW, state: null, state_error: unread },
    closed("hand_not_taken"),
    closed("hand_taken"),
    closed("devices_stage_running", { stage_id: "stage-1" }),
    closed("devices_not_idle"),
    null, // the panel's own read failed
  ];
  for (const view of views) {
    const ctx = testCtx({ lang: "en", answers: { [OFF]: () => ({ state: "confirmed" }) } });
    const element = devicesSection(ctx, ROW, view);
    const name = view ? view.refusal?.reason || view.mode : "unread";
    assert.equal(buttons(element).filter((el) => el.textContent === "Pump off").length, 1, name);
    await pressOff(element);
    assert.deepEqual(posts(ctx).map((call) => call.path), [OFF], name);
    assert.match(visibleText(element), /The read-back shows the pump is off\./, name);
  }
});

test("what came of a pump-off is said in one of four ways, in both languages", async () => {
  const cases = [
    [() => ({ state: "confirmed" }), /The read-back shows the pump is off\./, /回读显示水泵已关。/],
    [() => ({ state: "unknown" }), /not confirmed.*may still be on.*keeps repeating.*on site/, /没有确认水泵已关，水泵可能还开着。.*自动重复关泵。请到现场查看水泵。/],
    [() => ({ state: "failed" }), /not confirmed.*may still be on/, /没有确认水泵已关/],
    [() => ({}), /not confirmed.*may still be on/, /没有确认水泵已关/],
    [refuses(403, "not_connected", { reason: "no_live_link", params: { device_id: "x" } }), /No pump-off was sent\./, /没有发出关泵。/],
    [refuses(0, "network"), /not known.*press again.*on site/, /不知道水泵是否已关。可以再按一次；请到现场查看水泵。/],
    [refuses(502, "server_error"), /not known.*press again/, /没有收到结果/],
  ];
  const kinds = [/The read-back shows|回读显示/, /was not confirmed|没有确认/, /No pump-off was sent|没有发出/, /is not known|不知道/];
  for (const [answer, en_, zh_] of cases) {
    for (const [lang, expected, label] of [["en", en_, "Pump off"], ["zh", zh_, "关闭水泵"]]) {
      const ctx = testCtx({ lang, answers: { [OFF]: answer } });
      const element = devicesSection(ctx, ROW, closed("hand_not_taken"));
      await pressOff(element, label);
      const text = visibleText(element);
      assert.match(text, expected);
      assert.equal(kinds.filter((kind) => kind.test(text)).length, 1, text);
    }
  }
});

test("a refused pump-off names the server's reason", async () => {
  const answers = { [OFF]: refuses(403, "not_connected", { reason: "no_live_link", params: { device_id: "x" } }) };
  const ctx = testCtx({ lang: "en", answers });
  const element = devicesSection(ctx, ROW, closed("hand_not_taken"));
  await pressOff(element);

  assert.ok(visibleText(element).includes(ctx.t("msg.denial.no_live_link")), visibleText(element));
});

test("the result of a pump-off stays when the panel is read again", async () => {
  const ctx = testCtx({ lang: "en", answers: { [OFF]: () => ({ state: "unknown" }) } });
  const element = devicesSection(ctx, ROW, VIEW);
  await pressOff(element);
  button(element, "Refresh").dispatchEvent(new Event("click"));
  await flush();
  await flush();

  assert.ok(ctx.api.calls.filter((call) => call.method === "GET").length >= 2);
  assert.match(visibleText(element), /may still be on/);
});

test("every pump-off is a new request, also after no answer came", async () => {
  let presses = 0;
  const answer = () => {
    presses += 1;
    if (presses === 1) throw new ApiError(0, "network", "offline");
    return { state: "confirmed" };
  };
  const ctx = testCtx({ lang: "en", answers: { [OFF]: answer } });
  const element = devicesSection(ctx, ROW, VIEW);
  await pressOff(element);
  await pressOff(element);

  const [first, second] = posts(ctx).map((call) => call.body.request_id);
  assert.match(first, REQUEST_ID);
  assert.match(second, REQUEST_ID);
  assert.notEqual(first, second);
  assert.match(visibleText(element), /The read-back shows the pump is off\./);
  assert.doesNotMatch(visibleText(element), /is not known/);
});

test("a key held down sends one pump-off after the one under way, and none is lost", async () => {
  const ends = [];
  const ctx = testCtx({ lang: "en", answers: { [OFF]: () => new Promise((resolve) => ends.push(resolve)) } });
  const element = devicesSection(ctx, ROW, VIEW);
  for (let i = 0; i < 30; i += 1) await pressOff(element);
  assert.equal(posts(ctx).length, 1);
  ends[0]({ state: "confirmed" });
  await flush();
  assert.equal(posts(ctx).length, 2, "the presses made meanwhile are one more pump-off");
  ends[1]({ state: "unknown" });
  await flush();
  await flush();

  assert.equal(posts(ctx).length, 2);
  assert.notEqual(posts(ctx)[0].body.request_id, posts(ctx)[1].body.request_id);
  assert.match(visibleText(element), /may still be on/);
  assert.doesNotMatch(visibleText(element), /The read-back shows/);
  await pressOff(element);
  assert.equal(posts(ctx).length, 3, "and the button works again");
});

// The panel with every pump-off held until the test answers it, on a clock the test moves.
function heldPumpOffs(t) {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const ends = [];
  const ctx = testCtx({ lang: "en", answers: { [OFF]: () => new Promise((resolve) => ends.push(resolve)) } });
  const element = devicesSection(ctx, ROW, VIEW);
  const later = async () => {
    for (let i = 0; i < 3; i += 1) await new Promise((resolve) => setImmediate(resolve));
  };
  return {
    text: () => visibleText(element),
    press: () => (button(element, "Pump off").dispatchEvent(new Event("click")), later()),
    pass: (ms) => (t.mock.timers.tick(ms), later()),
    answer: (index, state) => (ends[index]({ state }), later()),
    sent: () => posts(ctx).filter((call) => call.path === OFF).length,
    reads: () => ctx.api.calls.filter((call) => call.method === "GET").length,
  };
}

test("a pump-off that never gets an answer holds the next press back for a few seconds at most", async (t) => {
  const panel = heldPumpOffs(t);
  await panel.press();
  await panel.press();
  assert.equal(panel.sent(), 1, "pressed twice at once: the second waits");
  await panel.pass(PUMP_OFF_MERGE_MS);
  assert.equal(panel.sent(), 2, "and is sent although the first has no answer");
  await panel.pass(PUMP_OFF_MERGE_MS);
  assert.equal(panel.sent(), 2, "nothing is sent that nobody pressed");
  await panel.press();
  assert.equal(panel.sent(), 3, "later presses go out at once");
  await panel.answer(2, "confirmed");
  assert.match(panel.text(), /The read-back shows the pump is off\./);
  assert.ok(PUMP_OFF_MERGE_MS <= 5000);
});

test("an earlier press that ends late does not replace the latest one's result", async (t) => {
  const panel = heldPumpOffs(t);
  await panel.press();
  await panel.pass(PUMP_OFF_MERGE_MS);
  await panel.press();
  await panel.answer(1, "unknown");
  await panel.answer(0, "confirmed");

  assert.match(panel.text(), /may still be on/);
  assert.doesNotMatch(panel.text(), /The read-back shows/);
});

test("the panel says that a pump-off is being sent until the latest one is answered", async (t) => {
  const panel = heldPumpOffs(t);
  assert.doesNotMatch(panel.text(), /being sent/);
  await panel.press();
  assert.match(panel.text(), /The pump-off is being sent/);
  await panel.pass(PUMP_OFF_MERGE_MS);
  await panel.press();
  await panel.answer(0, "unknown");
  assert.match(panel.text(), /may still be on/, "the earlier answer is news until the latest comes");
  assert.match(panel.text(), /The pump-off is being sent/);
  await panel.answer(1, "confirmed");
  assert.doesNotMatch(panel.text(), /being sent|may still be on/);
  assert.match(panel.text(), /The read-back shows the pump is off\./);
});

test("a pump-off without an answer does not keep the panel from being read again", async (t) => {
  const panel = heldPumpOffs(t);
  await panel.press();
  assert.equal(panel.reads(), 0);
  await panel.pass(PUMP_OFF_MERGE_MS);
  assert.equal(panel.reads(), 1);
  await panel.answer(0, "confirmed");
  assert.equal(panel.reads(), 2, "and it is read once more when the answer comes late");
});

test("a channel a safety rule holds cannot be set", () => {
  const element = devicesSection(testCtx({ lang: "en" }), ROW, { ...VIEW, protected: ["fan"] });
  const fan = sliders(element).find((el) => el.getAttribute("name") === "fan");

  assert.ok(fan.disabled);
  assert.match(visibleText(element), /A safety rule controls this device now/);
});

test("the session's latest writes are listed with their outcome", () => {
  const text = visibleText(devicesSection(testCtx({ lang: "en" }), ROW, VIEW));

  assert.match(text, /Recent writes/);
  assert.match(text, /O3 Fan off · Applied/);
  assert.match(text, /Light 60 % · Applied/);
});

test("only own greenhouses this installation drives get the panel", async () => {
  assert.equal(hasDevices(ROW), true);
  assert.equal(hasDevices({ ...ROW, controlled: false }), false);
  assert.equal(hasDevices({ ...ROW, state: "taken" }), false);

  const { element, ctx } = await renderPage("greenhouses", {}, { lang: "zh" });
  const reads = ctx.api.calls.filter((call) => call.method === "GET" && /\/devices$/.test(call.path));
  assert.deepEqual(reads.map((call) => call.path), ["/greenhouses/gh-01/devices"]);
  assert.match(visibleText(element), /手动控制设备/);
});

test("every devices.* key exists in both catalogs and the panel uses no other", () => {
  const placeholders = (text) => [...text.matchAll(/\{(\w+)\}/g)].map((found) => found[1]).sort();
  assert.deepEqual(Object.keys(zh).sort(), Object.keys(en).sort());
  // texts of the stage page and the task list that are kept beside the panel's own
  const elsewhere = ["stage.pumpOff.note", "tasks.notRun.pump_off_command", "tasks.notRun.window_passed"];
  for (const key of elsewhere) {
    assert.ok(en[key] && testCtx({ lang: "en" }).t(key) === en[key], key);
    assert.ok(zh[key] && testCtx({ lang: "zh" }).t(key) === zh[key], key);
  }
  for (const [key, text] of Object.entries(en)) {
    assert.ok(key.startsWith("devices.") || elsewhere.includes(key), key);
    assert.ok(text.trim() && zh[key].trim(), key);
    assert.deepEqual(placeholders(zh[key]), placeholders(text), key);
  }
  const used = [...readFileSync(SOURCE, "utf8").matchAll(/"(devices\.[A-Za-z.]+)"/g)].map((found) => found[1]);
  assert.ok(used.length > 10);
  assert.deepEqual(used.filter((key) => !Object.hasOwn(en, key)), []);
});
