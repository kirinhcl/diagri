// The manual device panel on the Greenhouses page (design 2026-12-07).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test, { afterEach } from "node:test";

import en from "../../src/growbridge/web/workbench/i18n/devices.en.js";
import zh from "../../src/growbridge/web/workbench/i18n/devices.zh.js";
import { devicesSection, hasDevices } from "../../src/growbridge/web/workbench/pages/greenhouse-devices.js";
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
  for (const [key, text] of Object.entries(en)) {
    assert.ok(key.startsWith("devices."), key);
    assert.ok(text.trim() && zh[key].trim(), key);
    assert.deepEqual(placeholders(zh[key]), placeholders(text), key);
  }
  const used = [...readFileSync(SOURCE, "utf8").matchAll(/"(devices\.[A-Za-z.]+)"/g)].map((found) => found[1]);
  assert.ok(used.length > 10);
  assert.deepEqual(used.filter((key) => !Object.hasOwn(en, key)), []);
});
