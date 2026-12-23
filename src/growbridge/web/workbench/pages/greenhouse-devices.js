// The manual device panel on the Greenhouses page (design 2026-12-07): the holder takes the
// greenhouse's devices by hand, sets the light, exhaust and fan, switches the power outlets and runs
// the pump. Next to each control the controller's read-back; every write is an action record.
import { ApiError } from "../api.js";
import { belowMinimum, minimumOf } from "../capabilities.js";
import { levelText } from "../format.js";
import { labelOr } from "../i18n.js";
import { answerLost, newRequestId, receiptOutcome, sleep } from "../receipts.js";
import { hrefFor } from "../router.js";
import { confirmAction } from "../ui/dialog.js";
import { h } from "../ui/dom.js";
import { errorBox, errorParts, note, showErrors, timeText } from "../ui/section.js";

const LEVEL_CHANNELS = ["light", "exhaust", "fan"];
const PUMP_SECONDS = 3; // what the seconds field starts at, kept under max_pump_seconds
const PUMP_STEP = 0.5;
export const PUMP_OFF_MERGE_MS = 3000; // how long a pump-off without an answer holds the next one back
// Catalog keys by server value, written out so every key is a literal.
const ROLE_KEYS = { with_light: "devices.outlet.withLight", pump: "devices.outlet.pump", none: "devices.outlet.none" };
const OUTCOME_KEYS = { applied: "receipt.applied", unknown: "receipt.unknown", failed: "receipt.failed" };

const base = (row) => `/greenhouses/${encodeURIComponent(row.id)}`;

// A refusal of the view (code, reason, params, message) as the error a write would have thrown.
const asError = (refusal) => new ApiError(403, refusal.code, refusal.message, [], { reason: refusal.reason, params: refusal.params || {} });

// Whether a row gets the panel: the caller's own greenhouse, driven by this installation.
export function hasDevices(row) {
  return row.state === "mine" && row.controlled === true;
}

// One write in flight per control: a value set meanwhile waits, and only the latest one is sent.
// drop() forgets the waiting value; the write in flight still finishes.
export function latestOnly(send) {
  let busy = false;
  let waiting = null;
  const write = async (value) => {
    waiting = { value };
    if (busy) return;
    busy = true;
    try {
      while (waiting) {
        const next = waiting.value;
        waiting = null;
        await send(next);
      }
    } finally {
      busy = false;
      waiting = null; // a refused write drops what waited behind it
    }
  };
  write.drop = () => {
    waiting = null;
  };
  return write;
}

// The panel's state across re-reads: its writers and how many writes are under way.
function makePanel(ctx, row) {
  const box = errorBox();
  const body = h("div", { class: "device-panel-body" });
  const title = h("h3", { text: ctx.t("devices.title", { name: row.name }) });
  const writers = new Map();
  let busy = 0;
  const element = h("div", { class: "device-panel" });
  const panel = {
    ctx,
    element,
    show: (view) => body.replaceChildren(...content(panel, view).filter(Boolean)),
    refresh: async () => {
      try {
        panel.show(await ctx.api.get(`${base(row)}/devices`));
      } catch (error) {
        showErrors(box, error, ctx);
      }
    },
    // Runs a write; the panel is read again once nothing is being written any more.
    run: async (work) => {
      box.hidden = true;
      busy += 1;
      try {
        await work();
      } catch (error) {
        showErrors(box, error, ctx);
      } finally {
        busy -= 1;
        await panel.settled();
      }
    },
    // Reads the panel again, unless a write is under way: that one does it when it ends.
    settled: async () => {
      if (busy === 0) await panel.refresh();
    },
    // Taking and handing back change more than the panel (the device tests follow), so the whole
    // page is read again; a refusal stays under the panel.
    turn: async (path, label) => {
      box.hidden = true;
      try {
        await ctx.api.post(`${base(row)}${path}`, {}, { action: label });
        ctx.reload();
      } catch (error) {
        showErrors(box, error, ctx);
      }
    },
    post: (path, fields, label) => ctx.api.post(`${base(row)}${path}`, { ...fields, request_id: newRequestId() }, { action: label }),
    writer: (key, send) => {
      if (!writers.has(key)) writers.set(key, latestOnly(send));
      return writers.get(key);
    },
  };
  element.append(title, body, pumpOffRow(panel), box);
  return panel;
}

function actionButton(label, onClick, { tone = "quiet", disabled = false, aria } = {}) {
  const button = h("button", { class: ["button", `button-${tone}`], attrs: { type: "button", disabled, "aria-label": aria }, text: label });
  button.addEventListener("click", onClick);
  return button;
}

function refreshButton(panel) {
  return h("div", { class: "device-actions-row" }, actionButton(panel.ctx.t("devices.refresh"), () => panel.run(async () => {})));
}

function stageLink(ctx, stageId) {
  return stageId ? h("a", { attrs: { href: hrefFor("stage", { stageId }) }, text: ctx.t("devices.openStage") }) : null;
}

function refusalNote(ctx, refusal, extra = []) {
  return h("div", { class: "block-note warn" }, ...errorParts(ctx, asError(refusal)), ...extra);
}

function closedBody(panel, view) {
  const { ctx } = panel;
  const refusal = view.refusal || {};
  if (refusal.reason === "hand_not_taken") {
    const take = actionButton(ctx.t("devices.take"), () => panel.turn("/hand", ctx.t("devices.take")), { tone: "primary" });
    return [note(ctx.t("devices.takeLead")), h("div", { class: "device-actions-row" }, take)];
  }
  return [refusalNote(ctx, refusal, [stageLink(ctx, view.stage_id)]), refreshButton(panel)];
}

function modeLine(panel, view) {
  const { ctx } = panel;
  if (view.mode === "takeover") return h("p", { class: "block-note" }, ctx.t("devices.takeover"), " ", stageLink(ctx, view.stage_id));
  const back = actionButton(ctx.t("devices.back"), () => panel.turn("/hand/back", ctx.t("devices.back")));
  const since = view.session ? ctx.t("devices.since", { time: timeText(ctx, view.session.started_at) }) : "";
  return h("div", { class: "device-actions-row" }, h("span", { text: since }), back);
}

function switchOutlet(view, channel) {
  return (view.outlets || []).find((outlet) => outlet.channel === channel && outlet.role === "switch") || null;
}

// Said, and nothing sent, while the slider stands between off and the controller's minimum (design
// 2026-12-07-exhaust-minimum): the controller would run the channel at its minimum instead.
function minimumNote(ctx, label, minimum, shown) {
  const element = h("p", { class: "block-note warn", attrs: { role: "status", hidden: true } });
  const judge = (level) => {
    const below = belowMinimum(level, minimum);
    element.hidden = !below;
    element.textContent = below ? ctx.t("devices.belowMinimum", { channel: label, min: shown(minimum) }) : "";
    return below;
  };
  return { element, judge };
}

function levelRow(panel, view, channel) {
  const { ctx } = panel;
  const range = view.ranges[channel];
  const current = view.state.levels[channel];
  const held = (view.protected || []).includes(channel);
  const label = labelOr(ctx.t, "channel", channel);
  const shown = (level) => levelText(ctx.t, channel, level, range);
  const attrs = { type: "range", name: channel, min: range[0], max: range[1], step: 1, value: current ?? range[0], disabled: held, "aria-label": label };
  const slider = h("input", { attrs });
  const chosen = h("output", { class: "cell-sub", text: ctx.t("devices.chosen", { level: shown(Number(slider.value)) }) });
  const send = panel.writer(channel, (level) => panel.post(`/devices/level/${channel}`, { level }, label));
  const tooLow = minimumNote(ctx, label, minimumOf(view, channel), shown);
  slider.addEventListener("input", () => {
    chosen.textContent = ctx.t("devices.chosen", { level: shown(Number(slider.value)) });
    tooLow.judge(Number(slider.value));
  });
  slider.addEventListener("change", () => {
    const level = Number(slider.value);
    // A held-back level replaces the choice, so a level still waiting is not sent after it.
    if (tooLow.judge(level)) send.drop();
    else panel.run(() => send(level));
  });
  const outlet = switchOutlet(view, channel);
  const notes = [
    held ? note(ctx.t("devices.protected")) : null,
    outlet && outlet.on === false ? h("p", { class: "block-note warn", text: ctx.t("devices.outletOff") }) : null,
  ];
  const readback = h("span", { class: "device-readback", text: ctx.t("devices.readback", { level: shown(current) }) });
  return h("div", { class: "device-row" }, h("span", { class: "device-name", text: label }), slider, chosen, tooLow.element, readback, ...notes.filter(Boolean));
}

function outletName(ctx, number, channel) {
  if (!channel) return ctx.t("devices.outlet.free", { number });
  return ctx.t("devices.outlet.label", { number, device: labelOr(ctx.t, "channel", channel) });
}

function outletState(ctx, on) {
  if (on === true) return ctx.t("devices.outlet.on");
  return ctx.t(on === false ? "devices.outlet.off" : "devices.outlet.unknown");
}

function switchButton(panel, view, outlet, name) {
  const { ctx } = panel;
  const turnOn = outlet.on !== true; // unread too: off would cut the device's air and its safety rules
  const label = ctx.t(turnOn ? "devices.outlet.switchOn" : "devices.outlet.switchOff");
  const aria = ctx.t(turnOn ? "devices.outlet.switchOnLabel" : "devices.outlet.switchOffLabel", { outlet: name });
  const send = async () => {
    if (!turnOn) {
      const lines = [ctx.t("devices.outlet.offLine"), ctx.t("devices.outlet.offSafety")];
      if (!(await confirmAction(ctx.t, { title: ctx.t("devices.outlet.offTitle", { outlet: name }), lines, confirmLabel: label }))) return;
    }
    await panel.run(() => panel.post(`/devices/outlet/${outlet.number}`, { on: turnOn }, aria));
  };
  return actionButton(label, send, { disabled: (view.protected || []).includes(outlet.channel), aria });
}

function outletRow(panel, view, outlet) {
  const { ctx } = panel;
  const name = outletName(ctx, outlet.number, outlet.channel);
  const what = outlet.role === "switch" ? switchButton(panel, view, outlet, name) : h("span", { class: "cell-sub", text: ctx.t(ROLE_KEYS[outlet.role] || ROLE_KEYS.none) });
  return h("li", { class: "device-outlet" }, h("span", { class: "device-name", text: name }), h("span", { class: "cell-sub", text: outletState(ctx, outlet.on) }), what);
}

// What came of an operator's pump-off: read back as off, sent and not confirmed (the system goes on
// repeating it), refused before it was sent, or no answer. Never "off" without the read-back.
export function pumpOffLines(ctx, { record = null, error = null }) {
  if (error && answerLost(error)) return [h("p", { text: ctx.t("devices.pump.result.lost") })];
  if (error) return [h("p", { text: ctx.t("devices.pump.result.refused") }), ...errorParts(ctx, error)];
  const confirmed = receiptOutcome(record) === "applied";
  return [h("p", { text: ctx.t(confirmed ? "devices.pump.result.confirmed" : "devices.pump.result.unconfirmed") })];
}

// Waits for a pump-off's answer, but no longer than the next press may be held back.
export async function answeredOrOverdue(answered) {
  const done = new AbortController();
  try {
    await Promise.race([answered, sleep(PUMP_OFF_MERGE_MS, done.signal)]);
  } finally {
    done.abort();
  }
}

// Outside the panel's body: the button is there however the panel is open, also when it could not be
// read, and the result stays when the panel is read again. Every press is a new request, since the
// same id again would only fetch the earlier result. Presses made while one is under way (a key held
// down) become one more once it is answered, or after PUMP_OFF_MERGE_MS without an answer: none is
// lost, and a request that hangs holds none back for longer. The latest one sent has the last word.
function pumpOffRow(panel) {
  const { ctx } = panel;
  const label = ctx.t("devices.pump.off");
  const result = h("div", { class: "block-note", attrs: { role: "status", "aria-live": "polite" } });
  let sent = 0; // the number of the latest request
  let shown = 0; // the latest request whose result is shown
  let busy = false;
  let again = false;
  const underWay = () => (shown < sent ? [h("p", { text: ctx.t("devices.pump.sending") })] : []);
  const send = async () => {
    sent += 1;
    const number = sent;
    result.replaceChildren(...underWay());
    const outcome = await panel.post("/devices/pump/off", {}, label).then((record) => ({ record }), (error) => ({ error }));
    if (number < shown) return; // a newer one was answered first
    shown = number;
    result.replaceChildren(...pumpOffLines(ctx, outcome), ...underWay());
    await panel.settled(); // an answer later than the press was waited for
  };
  const press = async () => {
    again = true;
    if (busy) return;
    busy = true;
    try {
      while (again) {
        again = false;
        await answeredOrOverdue(send());
      }
    } finally {
      busy = false;
    }
  };
  return h("div", { class: "device-actions-row" }, actionButton(label, () => panel.run(press)), result);
}

function pumpRun(panel, view) {
  const { ctx } = panel;
  const max = view.max_pump_seconds;
  const hint = h("p", { class: "cell-sub", attrs: { role: "status" } });
  const field = ctx.t("devices.pump.seconds", { max });
  const input = h("input", { attrs: { type: "number", name: "seconds", min: PUMP_STEP, max, step: PUMP_STEP, value: Math.min(PUMP_SECONDS, max), "aria-label": field } });
  const label = ctx.t("devices.pump.run");
  const run = async () => {
    const seconds = Number(input.value);
    hint.textContent = seconds > 0 && seconds <= max ? "" : ctx.t("devices.pump.secondsFirst", { max });
    if (hint.textContent) return;
    const lines = [ctx.t("devices.pump.warn")];
    if (!(await confirmAction(ctx.t, { title: ctx.t("devices.pump.runTitle", { seconds }), lines, confirmLabel: label }))) return;
    await panel.run(() => panel.post("/devices/pump", { seconds }, label));
  };
  const button = actionButton(label, run, { tone: "primary", disabled: (view.protected || []).includes("pump") });
  return [h("label", { class: "device-pump-field" }, h("span", { text: field }), input), button, hint];
}

function pumpBlock(panel, view) {
  const { ctx } = panel;
  const rest = view.pump_cooldown_seconds > 0 ? note(ctx.t("devices.pump.rest", { seconds: view.pump_cooldown_seconds })) : null;
  const row = h("div", { class: "device-actions-row" }, ...pumpRun(panel, view));
  return h("div", { class: "device-pump" }, h("h4", { text: ctx.t("devices.pump") }), row, note(ctx.t("devices.pump.warn")), note(ctx.t("devices.pump.onSite")), rest);
}

function controls(panel, view) {
  const { ctx } = panel;
  if (!view.state) return [view.state_error ? refusalNote(ctx, view.state_error) : null];
  const levels = h("div", { class: "device-levels" }, h("h4", { text: ctx.t("devices.levels") }), ...LEVEL_CHANNELS.map((channel) => levelRow(panel, view, channel)));
  const outlets = h("div", {}, h("h4", { text: ctx.t("devices.outlets") }), h("ul", { class: "device-outlets" }, ...(view.outlets || []).map((outlet) => outletRow(panel, view, outlet))));
  const readAt = note(ctx.t("devices.readAt", { time: timeText(ctx, view.state.at) }));
  return [readAt, levels, outlets, pumpBlock(panel, view)];
}

function actionText(ctx, view, record) {
  const channel = labelOr(ctx.t, "channel", record.channel);
  if (record.outlet !== null && record.outlet !== undefined) {
    const state = ctx.t(record.planned_level > 0 ? "devices.outlet.on" : "devices.outlet.off");
    return ctx.t("devices.action.outlet", { outlet: outletName(ctx, record.outlet, record.channel), state });
  }
  if (record.channel === "pump" && record.planned_level > 0 && Number.isFinite(record.ran_seconds)) return ctx.t("devices.action.pumpRan", { seconds: record.ran_seconds });
  return ctx.t("devices.action.level", { channel, level: levelText(ctx.t, record.channel, record.planned_level, view.ranges[record.channel]) });
}

function actionsList(ctx, view) {
  if (view.mode !== "hand") return null;
  const outcome = (record) => ctx.t(OUTCOME_KEYS[receiptOutcome(record)] || "receipt.pending");
  const items = (view.actions || []).map((record) => h("li", { text: [timeText(ctx, record.created_at), actionText(ctx, view, record), outcome(record)].join(" · ") }));
  const list = items.length ? h("ul", { class: "device-writes" }, ...items) : note(ctx.t("devices.noWrites"));
  return h("div", {}, h("h4", { text: ctx.t("devices.recent") }), list);
}

// A switch outlet read as off, shown however the panel is open: its device cannot run, not even
// for a safety rule, and no other page shows the outlets.
function offWarnings(ctx, view) {
  const off = (view.outlets || []).filter((outlet) => outlet.role === "switch" && outlet.on === false);
  return off.map((outlet) => note(ctx.t("devices.outlet.offWarning", { outlet: outletName(ctx, outlet.number, outlet.channel) })));
}

function content(panel, view) {
  const { ctx } = panel;
  if (!view) return [note(ctx.t("devices.unavailable")), refreshButton(panel)];
  if (view.mode === "closed") return [...offWarnings(ctx, view), ...closedBody(panel, view)];
  return [modeLine(panel, view), ...controls(panel, view), actionsList(ctx, view), refreshButton(panel)];
}

// The panel of one greenhouse from its GET …/devices answer (null when that read failed).
export function devicesSection(ctx, row, view) {
  const panel = makePanel(ctx, row);
  panel.show(view);
  return panel.element;
}
