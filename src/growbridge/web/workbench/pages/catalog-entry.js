// What the guide's measures gap and the catalog page share: an entry as one summary, the form that proposes one,
// and a proposal's state with the buttons its viewer may press. The server decides who may confirm, reject or
// withdraw (`can_review`, `can_withdraw`) and checks every proposal; nothing here decides either. A server
// problem is shown under its field in this page's words (never as the raw code), the server's own message
// standing in for a code the page has no text for.
import { ApiError } from "../api.js";
import { labelOr, textOr } from "../i18n.js";
import { h } from "../ui/dom.js";
import { confirmOrCancel, convert, fieldRow, setFieldError, simpleForm } from "../ui/forms.js";
import { afterWrite, confirmedButton, errorBox, keyValues, showErrors, techDetails, timeText } from "../ui/section.js";

const LABEL_CHARS = 80;
const METHOD_CHARS = 500;
const UNIT_CHARS = 32;
const REASON_CHARS = 500;
const INVALID = "catalog_proposal_invalid";
const STATE_PILL = { pending: "pill-waiting", confirmed: "pill-active", released: "pill-active", conflict: "pill-onsite", rejected: "pill-onsite", withdrawn: "pill-onsite" };
const REVIEW_KEYS = {
  confirmed: { label: "vocab.confirm", title: "vocab.confirmTitle", line: "vocab.confirmLine", done: "vocab.confirmed", by: "vocab.confirmedBy" },
  rejected: { label: "vocab.reject", title: "vocab.rejectTitle", line: "vocab.rejectLine", done: "vocab.rejected", by: "vocab.rejectedBy" },
};
const IN_EFFECT = new Set(["confirmed", "released"]);
const OPERATOR = "operator:";
const base = (id) => `/catalog/proposals/${encodeURIComponent(id)}`;
const present = (value) => value !== null && value !== undefined && value !== "";

// Who proposed, reviewed or withdrew: the ledger records an operator as `operator:<id>`; the page shows the id.
export const operatorName = (source) => (typeof source === "string" && source.startsWith(OPERATOR) ? source.slice(OPERATOR.length) : source || "—");

// Whether a proposal's entry is in the catalog of this deployment now: confirmed, released, or in a conflict that
// kept the local entry (an ID or alias clash). An entry left out of the catalog (an `invalid` clash) is not.
export function inEffect(proposal) {
  if (IN_EFFECT.has(proposal.state)) return true;
  return proposal.state === "conflict" && Boolean(proposal.conflict) && ["id", "alias"].includes(proposal.conflict.clash);
}

// --- one entry -----------------------------------------------------------------------------------------

function rangeText(ctx, entry) {
  if (!present(entry.min) && !present(entry.max)) return "—";
  return ctx.t("vocab.entry.rangeText", { min: present(entry.min) ? entry.min : "—", max: present(entry.max) ? entry.max : "—" });
}

// The ID, both names, the quantity, unit, range and method of an entry, as the catalog would hold it; a factor's
// device channel and the measure it is applied by follow.
export function entrySummary(ctx, entry) {
  // The server's proposal carries the link nested as `applies`; a form's own values carry it flat.
  const channel = entry.applies?.channel ?? entry.applies_channel;
  const measure = entry.applies?.measure ?? entry.applies_measure;
  const names = ctx.t("vocab.entry.names", { zh: entry.label_zh || "—", en: entry.label_en || "—" });
  const facts = keyValues([
    [ctx.t("vocab.field.kind"), present(entry.kind) ? labelOr(ctx.t, "vocab.kind", entry.kind) : null],
    [ctx.t("vocab.entry.quantity"), present(entry.quantity) ? labelOr(ctx.t, "vocab.quantity", entry.quantity) : null],
    [ctx.t("vocab.entry.unit"), entry.unit],
    [ctx.t("vocab.entry.range"), rangeText(ctx, entry)],
    [ctx.t("vocab.entry.method"), entry.method],
    [ctx.t("vocab.field.applies_channel"), present(channel) ? labelOr(ctx.t, "channel", channel) : null],
    [ctx.t("vocab.field.applies_measure"), present(measure) ? labelOr(ctx.t, "vocab.measure", measure) : null],
  ]);
  return h("div", { class: "catalog-entry" }, h("p", { class: "catalog-entry-head" }, h("code", { text: entry.id || "—" }), h("span", { text: ` · ${names}` })), facts);
}

// --- the quantities ------------------------------------------------------------------------------------

// The quantities the server accepts, read when a form opens; [] when the answer holds none (the form then says the
// catalog could not be read). A request that fails throws, and the caller shows why.
export async function loadQuantities(ctx) {
  const data = await ctx.api.get("/catalog");
  return Array.isArray(data && data.quantities) ? data.quantities : [];
}

// --- the form ------------------------------------------------------------------------------------------

function entryFields(ctx, quantities) {
  const choose = { value: "", label: ctx.t("form.choose") };
  const options = [choose, ...quantities.map((value) => ({ value, label: labelOr(ctx.t, "vocab.quantity", value) }))];
  return [
    { name: "id", label: ctx.t("vocab.field.id"), type: "text", required: true },
    { name: "label_zh", label: ctx.t("vocab.field.label_zh"), type: "text", required: true, maxlength: LABEL_CHARS },
    { name: "label_en", label: ctx.t("vocab.field.label_en"), type: "text", required: true, maxlength: LABEL_CHARS },
    { name: "quantity", label: ctx.t("vocab.field.quantity"), type: "select", required: true, options },
    { name: "unit", label: ctx.t("vocab.field.unit"), type: "text", required: true, maxlength: UNIT_CHARS },
    { name: "method", label: ctx.t("vocab.field.method"), type: "textarea", required: true, maxlength: METHOD_CHARS },
    { name: "min", label: ctx.t("vocab.field.min"), type: "number" },
    { name: "max", label: ctx.t("vocab.field.max"), type: "number" },
  ];
}

// The pump is left out: any automatic pump start is blocked on a run sheet (planning/validate.py), so a
// pump factor could never be applied.
const CHANNELS = ["light", "exhaust", "fan"];
const MEASURES = ["level", "daily_hours"];
const KINDS = ["manual", "factor"];

// A required select over fixed values, each named by `${prefix}.${value}` (this page's words, never the value).
function chooseField(ctx, { name, label, values, prefix }) {
  const options = [{ value: "", label: ctx.t("form.choose") }, ...values.map((value) => ({ value, label: labelOr(ctx.t, prefix, value) }))];
  return { name, label, type: "select", required: true, options };
}

// What a treatment factor adds to an entry: the device channel and the way it applies the factor.
const appliesFields = (ctx) => [
  chooseField(ctx, { name: "applies_channel", label: ctx.t("vocab.field.applies_channel"), values: CHANNELS, prefix: "channel" }),
  chooseField(ctx, { name: "applies_measure", label: ctx.t("vocab.field.applies_measure"), values: MEASURES, prefix: "vocab.measure" }),
];

const numberOrNull = (text) => (text === "" || Number.isNaN(Number(text)) ? null : Number(text));
const readText = (entry) => entry.input.value;

// The entry as the fields hold it now, for the preview (nothing is checked here).
function previewOf(entries) {
  const at = (name) => {
    const found = entries.find((entry) => entry.field.name === name);
    return found ? readText(found) : "";
  };
  return {
    id: at("id"), label_zh: at("label_zh"), label_en: at("label_en"), quantity: at("quantity"),
    unit: at("unit"), method: at("method"), min: numberOrNull(at("min")), max: numberOrNull(at("max")),
    applies_channel: at("applies_channel"), applies_measure: at("applies_measure"),
  };
}

// A problem's text: this page's words for its code (with the form the server expects, when it names one), else the
// server's own message.
function problemText(ctx, problem) {
  const vars = { expected: present(problem.expected) ? problem.expected : "—" };
  return textOr(ctx.t, "vocab.problem", problem.code, vars) || problem.message || ctx.t("common.unknown");
}

// Each server problem under its field; those for a field the form lacks (the kind, say) are returned as lines.
function placeProblems(ctx, entries, problems) {
  const byName = new Map(entries.map((entry) => [entry.field.name, entry]));
  const rest = [];
  for (const problem of problems) {
    const entry = byName.get(problem.field);
    if (entry) setFieldError(entry, problemText(ctx, problem));
    else rest.push(problemText(ctx, problem));
  }
  return rest;
}

const problemsOf = (error) => (error instanceof ApiError && error.reason === INVALID && Array.isArray(error.params && error.params.problems) ? error.params.problems : null);

// The proposal form: the fields of an entry, the entry as it will read, and a send button. `kind` is what the
// entry is: "manual" (a measurement, the default) or "factor" (a treatment a device applies, which adds the
// channel and the measure it is applied by); null asks first, and the two device fields show for a factor only.
// The values sent carry the kind. `initial` fills the fields (a drafted entry); `onSubmit(values)` sends them
// and may throw a refusal, which is shown here; `onCancel` adds a cancel button. With no quantities to choose
// from, the form says the catalog could not be read (the server still checks whatever is sent).
export function entryForm(ctx, { initial = {}, quantities, onSubmit, onCancel = null, kind = "manual" }) {
  const unread = quantities.length ? null : h("p", { class: "block-note warn", attrs: { role: "status" }, text: ctx.t("catalog.loadFailed") });
  const row = (field) => fieldRow(field, present(initial[field.name]) ? String(initial[field.name]) : "", "UTC");
  const entries = entryFields(ctx, quantities).map(row);
  const asked = kind === null ? row(chooseField(ctx, { name: "kind", label: ctx.t("vocab.field.kind"), values: KINDS, prefix: "vocab.kind" })) : null;
  const applies = kind === "manual" ? [] : appliesFields(ctx).map(row);
  const kindNow = () => (asked ? readText(asked) : kind);
  const active = () => [...(asked ? [asked] : []), ...entries, ...(kindNow() === "factor" ? applies : [])];
  // The device fields count for a factor only: hidden otherwise, and then neither required nor enabled, so the
  // browser's own check never stops a measurement over a field nobody can see.
  const showApplies = () => {
    const on = kindNow() === "factor";
    for (const entry of applies) {
      if (on) entry.row.removeAttribute("hidden");
      else entry.row.setAttribute("hidden", "");
      if (on) entry.input.setAttribute("required", "");
      else entry.input.removeAttribute("required");
      if (on) entry.input.removeAttribute("disabled");
      else entry.input.setAttribute("disabled", "");
    }
  };
  const preview = h("div", { class: "catalog-preview", attrs: { "aria-live": "polite" } });
  const status = errorBox();
  const drawPreview = () => preview.replaceChildren(h("p", { class: "cell-sub", text: ctx.t("vocab.form.preview") }), entrySummary(ctx, previewOf(active())));
  for (const entry of [...entries, ...applies]) for (const event of ["input", "change"]) entry.input.addEventListener(event, drawPreview);
  const send = h("button", { class: ["button", "button-primary"], attrs: { type: "submit" }, text: ctx.t("vocab.propose") });
  const cancel = onCancel ? h("button", { class: ["button", "button-quiet"], attrs: { type: "button" }, text: ctx.t("vocab.form.cancel"), on: { click: onCancel } }) : null;
  if (asked) for (const event of ["input", "change"]) asked.input.addEventListener(event, () => {
    showApplies();
    drawPreview();
  });
  showApplies();
  drawPreview();
  const form = h("form", { class: "form catalog-form" }, unread, asked && asked.row, entries.map((entry) => entry.row), applies.map((entry) => entry.row), preview, status, h("div", { class: "form-actions" }, send, cancel));
  const attempt = async () => {
    status.hidden = true;
    for (const entry of [...(asked ? [asked] : []), ...entries, ...applies]) setFieldError(entry, "");
    const values = convert(active(), "UTC", ctx.t);
    if (!values) return;
    try {
      await onSubmit({ min: null, max: null, ...values, kind: kindNow() });
    } catch (error) {
      const problems = problemsOf(error);
      const rest = problems ? placeProblems(ctx, active(), problems) : null;
      if (rest && rest.length === 0) return;
      if (rest) status.replaceChildren(...rest.map((line) => h("p", { text: line })));
      else showErrors(status, error, ctx);
      status.hidden = false;
    }
  };
  let busy = false;
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy) return;
    busy = true;
    send.disabled = true;
    try {
      await attempt();
    } finally {
      busy = false;
      send.disabled = false;
    }
  });
  return form;
}

// --- a proposal's state and buttons ----------------------------------------------------------------------

function reviewButton(ctx, proposal, decision, noteEntry, onChange) {
  const keys = REVIEW_KEYS[decision];
  const label = ctx.t(keys.label);
  const run = async () => {
    const values = convert([noteEntry], "UTC", ctx.t);
    if (!values) return;
    await ctx.api.post(`${base(proposal.id)}/review`, { decision, note: values.note ?? "" }, { action: label });
    await onChange(ctx.t(keys.done));
  };
  return confirmedButton(ctx, { label, title: ctx.t(keys.title), lines: [ctx.t(keys.line)], tone: decision === "rejected" ? "quiet" : "primary", run });
}

function reviewRow(ctx, proposal, onChange) {
  const note = fieldRow({ name: "note", label: ctx.t("vocab.reviewNote"), type: "textarea", maxlength: REASON_CHARS }, "", "UTC");
  const buttons = h("div", { class: "action-row" }, reviewButton(ctx, proposal, "confirmed", note, onChange), reviewButton(ctx, proposal, "rejected", note, onChange));
  return h("div", { class: "action" }, note.row, buttons, h("p", { class: "cell-sub", text: ctx.t("vocab.confirmNote") }));
}

function withdrawForm(ctx, proposal, onChange) {
  const submitLabel = ctx.t("vocab.withdraw");
  const fields = [{ name: "reason", label: ctx.t("vocab.withdrawReason"), type: "textarea", required: true, maxlength: REASON_CHARS }];
  const onSubmit = async ({ reason }) => {
    await confirmOrCancel(ctx, { title: ctx.t("vocab.withdrawTitle"), lines: [ctx.t("vocab.withdrawLine")], confirmLabel: submitLabel });
    await ctx.api.post(`${base(proposal.id)}/withdraw`, { reason }, { action: submitLabel });
    await onChange(ctx.t("vocab.withdrawn"));
  };
  return simpleForm({ fields, submitLabel, onSubmit, draftKey: `catalog-withdraw:${proposal.id}`, ctx });
}

function reviewLine(ctx, review) {
  const keys = Object.hasOwn(REVIEW_KEYS, review.decision) ? REVIEW_KEYS[review.decision] : null;
  const vars = { name: operatorName(review.reviewer), time: timeText(ctx, review.at) };
  return keys ? ctx.t(keys.by, vars) : ctx.t("vocab.reviewedBy", vars);
}

function historyLines(ctx, proposal) {
  const { review, withdrawal } = proposal;
  return [
    review ? reviewLine(ctx, review) : null,
    review && review.note ? ctx.t("vocab.note", { note: review.note }) : null,
    withdrawal ? ctx.t("vocab.withdrawnBy", { name: operatorName(withdrawal.actor), reason: withdrawal.reason }) : null,
  ].filter(Boolean);
}

// A conflict with the packaged catalog: whether the entry is still in effect here, and both definition digests
// with what the check said, in the technical details (they are for whoever folds the entry in).
function conflictParts(ctx, proposal) {
  const conflict = proposal.state === "conflict" ? proposal.conflict : null;
  if (!conflict) return [];
  const line = h("p", { class: ["block-note", "warn", "catalog-conflict"], text: labelOr(ctx.t, "vocab.clash", conflict.clash) });
  const rows = [
    [ctx.t("vocab.conflict.local"), conflict.local_digest],
    [ctx.t("vocab.conflict.packaged"), present(conflict.packaged_digest) ? conflict.packaged_digest : ctx.t("vocab.conflict.none")],
    [ctx.t("vocab.conflict.detail"), conflict.detail],
  ];
  return [line, techDetails(ctx.t, rows, { summary: ctx.t("vocab.conflict.digests") })];
}

// The state of a proposal as a label with its review or withdrawal, and, when the viewer may, the buttons to
// confirm, reject or withdraw it. `onChange(message)` runs after the server took a button's request (the page
// then reads again); a refusal is written under the button.
export function proposalStatus(ctx, proposal, { onChange }) {
  const pill = h("span", { class: ["pill", STATE_PILL[proposal.state]], text: labelOr(ctx.t, "vocab.state", proposal.state) });
  const lines = historyLines(ctx, proposal).map((line) => h("p", { class: "cell-sub", text: line }));
  const withdraw = proposal.can_withdraw ? h("details", { class: "row-form" }, h("summary", { text: ctx.t("vocab.withdraw") }), withdrawForm(ctx, proposal, onChange)) : null;
  return h("div", { class: "catalog-status" }, pill, lines, conflictParts(ctx, proposal), proposal.can_review ? reviewRow(ctx, proposal, onChange) : null, withdraw);
}

// The usual onChange of a page: say it was done and read the page again.
export const noticeAndReload = (ctx) => async (message) => afterWrite(ctx, message);
