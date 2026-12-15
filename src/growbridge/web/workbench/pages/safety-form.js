// The safety limits as a form: protection rules as rows, a frozen-reading check per sensor. It never
// invents a safety value: it starts from the latest approved set, or empty, and builds the same
// config the JSON editor would send (the approver, with its confirmation, takes it unchanged).
import { belowMinimum, minimumOf } from "../capabilities.js";
import { labelOr } from "../i18n.js";
import { h } from "../ui/dom.js";
import { rowGroup } from "../ui/field-forms.js";
import { simpleForm } from "../ui/forms.js";
import { unitText } from "./safety-text.js";

const OPS = [">", ">=", "<", "<="];
const CHANNELS = ["light", "exhaust", "fan"];
// The server's own limits for the frozen-reading check (archive/models.py); rules have none to mirror.
const MAX_FROZEN_MINUTES = 1440;
const MAX_FROZEN_GAP_SECONDS = 3600;

const array = (value) => (Array.isArray(value) ? value : []);
const unique = (values) => [...new Set(values)];

// sensor -> unit for the rule sensors on offer: the device's sensors, and any sensor an approved rule already uses.
function sensorUnits(current, capabilities) {
  const fromRules = Object.fromEntries(array(current?.rules).filter((rule) => rule?.sensor).map((rule) => [rule.sensor, rule.unit]));
  return { ...fromRules, ...(capabilities?.sensors || {}) };
}

const frozenSensors = (current, units) => unique([...Object.keys(units), ...Object.keys(current?.frozen?.minutes || {})]).sort();

// A number above 0 and at most `max`.
const positive = (max) => (text, t) => {
  const number = Number(text);
  if (!Number.isFinite(number) || number <= 0) return { error: t("safety.form.positive") };
  return number > max ? { error: t("form.tooBig", { max }) } : { value: number };
};

const levelParse = (range, minimum = 0) => (text, t) => {
  const number = Number(text);
  if (!Number.isInteger(number)) return { error: t("safety.form.levelWhole") };
  if (range && number < range[0]) return { error: t("form.tooSmall", { min: range[0] }) };
  if (range && number > range[1]) return { error: t("form.tooBig", { max: range[1] }) };
  if (belowMinimum(number, minimum)) return { error: t("form.belowMinimum", { min: minimum }) };
  return { value: number };
};

function frozenFields(ctx, sensors, current) {
  const { t } = ctx;
  const gap = {
    name: "max_gap_seconds", type: "number", required: true, label: t("safety.frozenGap"), unit: t("safety.form.seconds"),
    hint: t("safety.form.gapHint", { max: MAX_FROZEN_GAP_SECONDS }), value: current?.frozen?.max_gap_seconds, parse: positive(MAX_FROZEN_GAP_SECONDS),
  };
  const perSensor = sensors.map((sensor) => ({
    name: sensor, type: "number", label: t("safety.form.frozenMinutes", { sensor: labelOr(t, "metric", sensor) }), unit: t("safety.form.minutes"),
    hint: t("safety.form.frozenHint", { max: MAX_FROZEN_MINUTES }), value: current?.frozen?.minutes?.[sensor], parse: positive(MAX_FROZEN_MINUTES),
  }));
  return [gap, ...perSensor];
}

function levelOverview(t, capabilities, channels) {
  const ranges = channels.filter((channel) => capabilities?.level_ranges?.[channel]).map((channel) => {
    const [min, max] = capabilities.level_ranges[channel];
    return t("safety.form.rangeItem", { channel: labelOr(t, "channel", channel), min, max });
  });
  return ranges.length ? t("safety.form.levelRanges", { ranges: ranges.join("; ") }) : undefined;
}

function ruleFields(ctx, { sensors, channels, capabilities }) {
  const { t } = ctx;
  const choice = (name, label, options) => ({ name, label, type: "select", required: true, options: [{ value: "", label: t("form.choose") }, ...options] });
  const seconds = (name, label) => ({ name, label, type: "number", required: true, min: 0, unit: t("safety.form.seconds"), hint: t("safety.form.secondsHint") });
  return [
    { name: "id", label: t("safety.form.ruleName"), hint: t("safety.form.ruleNameHint") },
    choice("sensor", t("safety.sensor"), sensors.map((value) => ({ value, label: labelOr(t, "metric", value) }))),
    choice("op", t("safety.form.op"), OPS.map((value) => ({ value, label: labelOr(t, "safety.op", value) }))),
    { name: "value", label: t("safety.form.value"), type: "number", required: true, unit: "" },
    seconds("duration_seconds", t("safety.form.duration")),
    seconds("validity_seconds", t("safety.form.validity")),
    choice("channel", t("safety.form.channel"), channels.map((value) => ({ value, label: labelOr(t, "channel", value) }))),
    { name: "level", label: t("safety.form.level"), type: "number", step: 1, required: true, hint: levelOverview(t, capabilities, channels) },
  ];
}

function findByClass(node, name) {
  if (node.classList && node.classList.contains(name)) return node;
  for (const child of node.children || []) {
    const found = findByClass(child, name);
    if (found) return found;
  }
  return null;
}

// A row's unit follows its sensor and its level range follows its output; the person types neither.
function linkRow(ctx, capabilities, units, channels) {
  return (entries) => {
    const named = (name) => entries.find((entry) => entry.field.name === name);
    const [sensor, channel, value, level] = ["sensor", "channel", "value", "level"].map(named);
    const unit = findByClass(value.row, "field-unit");
    const hint = findByClass(level.row, "field-hint");
    const sync = () => {
      unit.textContent = unitText(units[sensor.input.value]);
      const range = capabilities?.level_ranges?.[channel.input.value];
      const minimum = minimumOf(capabilities, channel.input.value);
      level.field = { ...level.field, parse: levelParse(range, minimum) };
      for (const [attr, at] of [["min", 0], ["max", 1]]) {
        if (range) level.input.setAttribute(attr, String(range[at]));
        else level.input.removeAttribute(attr);
      }
      const overview = levelOverview(ctx.t, capabilities, channels);
      const runsFrom = minimum ? ` ${ctx.t("form.runsFrom", { min: minimum })}` : "";
      if (hint) hint.textContent = range ? ctx.t("safety.form.levelRange", { min: range[0], max: range[1] }) + runsFrom : overview || "";
    };
    sensor.input.addEventListener("change", sync);
    channel.input.addEventListener("change", sync);
    sync();
  };
}

const ruleRow = (rule) => ({
  id: rule?.id, sensor: rule?.sensor, op: rule?.trigger?.op, value: rule?.trigger?.value,
  duration_seconds: rule?.duration_seconds, validity_seconds: rule?.validity_seconds, channel: rule?.action?.channel, level: rule?.action?.level,
});

// The smallest "<sensor>-<channel>-<n>" no other rule (typed, kept or generated) already uses.
function ruleIds(rows) {
  const taken = new Set(rows.map((row) => row.id?.trim()).filter(Boolean));
  return rows.map((row) => {
    const typed = row.id?.trim();
    if (typed) return typed;
    let n = 1;
    while (taken.has(`${row.sensor}-${row.channel}-${n}`)) n += 1;
    const id = `${row.sensor}-${row.channel}-${n}`;
    taken.add(id);
    return id;
  });
}

// Exactly the object the JSON editor would send for the same content (no approver, no time stamp).
// `latest` is the approved set as read when the person submits, so the version never repeats.
export function buildConfig(latest, values, units, frozen) {
  const minutes = Object.fromEntries(frozen.filter((sensor) => values[sensor] !== undefined).map((sensor) => [sensor, values[sensor]]));
  const ids = ruleIds(values.rules);
  const rules = values.rules.map((row, index) => ({
    id: ids[index],
    sensor: row.sensor,
    unit: units[row.sensor],
    validity_seconds: row.validity_seconds,
    trigger: { op: row.op, value: row.value },
    duration_seconds: row.duration_seconds,
    action: { channel: row.channel, level: row.level },
  }));
  return { version: (latest?.version ?? 0) + 1, rules, frozen: { minutes, max_gap_seconds: values.max_gap_seconds } };
}

// A typed name that another rule already has: the executor keeps one state per name.
function duplicateIds(t) {
  return (rows) => {
    const seen = new Set();
    return rows.flatMap((row, index) => {
      const id = row.id?.trim();
      if (!id) return [];
      if (!seen.has(id)) {
        seen.add(id);
        return [];
      }
      return [{ row: index, field: "id", error: t("safety.form.duplicateId") }];
    });
  };
}

// A refusal of the whole action (the output's level does not fit it) belongs beside the level field.
const actionToLevel = (problem) => (problem.loc.at(-1) === "action" ? { ...problem, loc: [...problem.loc, "level"] } : problem);

const versionText = (ctx, latest) => ctx.t("safety.form.version", { version: (latest?.version ?? 0) + 1 });

function leadLines(ctx, current, capabilities, versionNote) {
  const lines = [versionNote];
  if (!current) lines.push(h("p", { class: "note", text: ctx.t("safety.form.noneLead") }));
  if (!capabilities) lines.push(h("p", { class: "note", text: ctx.t("safety.form.noCaps") }));
  return lines;
}

// capabilities is null when they could not be read: then only the sensors of the approved set are offered, and no range is shown.
// onSubmit(build) gets a function: build(latest) makes the config from the approved set as it is at send time.
// The returned element has showVersion(latest) to keep the shown version number current.
export function safetyForm(ctx, { current, capabilities, onSubmit }) {
  const units = sensorUnits(current, capabilities);
  const frozen = frozenSensors(current, units);
  if (frozen.length === 0) return h("p", { class: "note", text: ctx.t("safety.form.useJson") });
  const rules = array(current?.rules);
  const channels = unique([...CHANNELS, ...rules.map((rule) => rule?.action?.channel).filter(Boolean)]);
  const group = rowGroup({
    ctx, name: "rules", label: ctx.t("safety.form.rules"), fields: ruleFields(ctx, { sensors: Object.keys(units).sort(), channels, capabilities }),
    rows: rules.map(ruleRow), addLabel: ctx.t("safety.form.addRule"), removeLabel: ctx.t("safety.form.removeRule"),
    maxRows: Object.keys(units).length ? Infinity : 0, onRow: linkRow(ctx, capabilities, units, channels), crossCheck: duplicateIds(ctx.t),
  });
  const part = { ...group, placeErrors: (problems) => group.placeErrors(problems.map(actionToLevel)) };
  const form = simpleForm({
    fields: frozenFields(ctx, frozen, current), parts: [part], ctx, draftKey: "safety-form", submitLabel: ctx.t("safety.approve"),
    onSubmit: (values) => onSubmit((latest) => buildConfig(latest, values, units, frozen)),
  });
  const versionNote = h("p", { class: "note", text: versionText(ctx, current) });
  const element = h("div", { class: "safety-form" }, leadLines(ctx, current, capabilities, versionNote), form);
  element.showVersion = (latest) => {
    versionNote.textContent = versionText(ctx, latest);
  };
  return element;
}
