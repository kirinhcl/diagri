// The stage's manual tasks: every daily occurrence the run sheet plans, its state, and the buttons
// that record it. A planned irrigation (an irrigation task with seconds) is started here by a
// person on the on-site entry; the stage keeps running. Records are appended, the latest counts.
import { formatDuration } from "../format.js";
import { hasLabel, labelOr } from "../i18n.js";
import { messageParts } from "../messages.js";
import { askReason, confirmAction } from "../ui/dialog.js";
import { h } from "../ui/dom.js";
import { displayName } from "../ui/names.js";
import { errorBox, note, showErrors, techDetails, timeText } from "../ui/section.js";
import { table } from "../ui/table.js";

const REASON_CHARS = 200; // the server keeps a note up to this long
export const AHEAD_SECONDS = 86400; // upcoming occurrences are listed one day ahead
export const SHOWN_ROWS = 9; // three days of a typical sheet; older occurrences fold away
const DONE = new Set(["done", "late"]);
const ON_SITE = "lan"; // the entry (`me.entry`) a planned irrigation may be started from
// a planned irrigation runs once per occurrence and never after its deadline (then "missed"); one
// the system did not run ("not_run") stays open to a person until its deadline, as on the server
const RUNNABLE = new Set(["upcoming", "open"]);
const PILL = { done: "pill-active", late: "pill-waiting", open: "pill-waiting", missed: "pill-onsite", skipped: "pill-onsite", not_run: "pill-onsite", partial: "pill-onsite", upcoming: "" };

// Newest first, without what is more than a day away.
export function visibleRows(body) {
  const rows = Array.isArray(body && body.occurrences) ? body.occurrences : [];
  const until = (body.now || 0) + AHEAD_SECONDS;
  return rows.filter((row) => row.due_at <= until).reverse();
}

// What the row offers: record it (due within the hour or past), and run a planned irrigation, which
// only the on-site entry offers (the server refuses it elsewhere; an unknown entry offers none).
export function rowActions(row, body, entry) {
  const due = (body.now || 0) >= row.due_at - (body.early_seconds || 0);
  const started = body.stage_state !== "pending_review";
  const record = due && started;
  const onSite = entry === ON_SITE;
  const irrigate = record && onSite && row.kind === "irrigation" && Boolean(row.seconds) && body.stage_state === "running" && runnable(row, body);
  return { record, irrigate };
}

// A not_run row's deadline: the stage end plus the on-time window when it may be made up, else
// its own window, which has passed by the time the system says it did not run.
function runnable(row, body) {
  if (RUNNABLE.has(row.status)) return true;
  return row.status === "not_run" && typeof row.deadline_at === "number" && (body.now || 0) <= row.deadline_at;
}

// After a planned run: done, partial (cut short or not confirmed), or nothing recorded (it never
// reached the device). The notice names the task; the request id is in the activity log's details.
export function irrigationNotice(answer) {
  const task = answer && answer.task;
  if (!task) return { key: "tasks.irrigateUnconfirmed", tone: "error" };
  if (task.status === "partial") return { key: "tasks.irrigatePartial", tone: "error" };
  return { key: "tasks.irrigated", tone: "ok" };
}

// How long the pump ran, then why it stopped (the task_end message) and what to do. Without a code
// (an old record) it reads "ended early"; the server's English stays in the details.
function partialParts(ctx, record) {
  const ran = typeof record.ran_seconds === "number" ? ctx.t("tasks.partialRan", { duration: formatDuration(ctx.t, record.ran_seconds) }) : ctx.t("tasks.partialUnconfirmed");
  const code = record.ended_early_code || "other";
  const parts = messageParts(ctx, "task_end", code, record.ended_early_params);
  const details = record.ended_early_code ? parts.details : [];
  return { lines: [ran, parts.text, parts.action].filter(Boolean), details: [...details, [ctx.t("tech.serverMessage"), record.ended_early]] };
}

// A fold's key across the minute's redraw: the tasks' own folds by name, a row's by its occurrence.
const foldKey = (fold, key) => {
  if (fold) fold.setAttribute("data-fold", key);
  return fold;
};

// The planned task's id, and the record's id and pump request once there is a record.
function taskDetails(ctx, row) {
  const record = row.record || {};
  const fold = techDetails(ctx.t, [
    [ctx.t("tech.id.task_id"), row.task_id],
    [ctx.t("tech.recordId"), record.id],
    [ctx.t("receipt.requestId"), record.irrigation_request_id],
    ...(record.outcome === "not_run" ? [[ctx.t("tech.notRunReason"), record.not_run_reason]] : []),
    ...(record.outcome === "partial" ? partialParts(ctx, record).details : []),
  ]);
  return foldKey(fold, `task:${row.task_id}@${row.due_at}`);
}

// Why the system did not run it: a named condition's own text when the catalog has one, else the
// generic line (the condition name stays in the technical details).
function notRunText(ctx, record) {
  return hasLabel(ctx.t, "tasks.notRun", record.not_run_reason) ? labelOr(ctx.t, "tasks.notRun", record.not_run_reason) : ctx.t("tasks.notRunGeneric");
}

function recordMeta(ctx, record) {
  if (!record) return [];
  const when = record.done_at ? ctx.t("tasks.doneAt", { time: timeText(ctx, record.done_at), who: record.operator }) : ctx.t("tasks.by", { who: record.operator });
  const meta = [h("span", { class: "task-meta", text: when })];
  if (record.outcome === "skipped" && record.note) meta.push(h("span", { class: "task-meta", text: record.note }));
  if (record.outcome === "not_run") meta.push(h("span", { class: "task-meta", text: notRunText(ctx, record) }));
  if (record.outcome === "partial") meta.push(...partialParts(ctx, record).lines.map((text) => h("span", { class: "task-meta", text })));
  return meta;
}

function statusCell(ctx, row) {
  const pill = h("span", { class: ["pill", PILL[row.status]], text: labelOr(ctx.t, "tasks.status", row.status) });
  return h("div", { class: "cell-stack" }, pill, ...recordMeta(ctx, row.record), taskDetails(ctx, row));
}

function kindCell(ctx, row) {
  const kind = labelOr(ctx.t, "tasks.kind", row.kind);
  return row.seconds ? ctx.t("tasks.pumpRun", { kind, duration: formatDuration(ctx.t, row.seconds) }) : kind;
}

function button(label, tone, run, box) {
  const element = h("button", { class: ["button", `button-${tone}`], attrs: { type: "button" }, text: label });
  element.addEventListener("click", async () => {
    box.hidden = true;
    element.disabled = true;
    try {
      await run();
    } catch {
      // already shown under the buttons by wrap()
    } finally {
      element.disabled = false;
    }
  });
  return element;
}

// The planned run's button label and what its confirmation says, the pump time written as a duration.
export function irrigationPrompt(ctx, row) {
  const duration = formatDuration(ctx.t, row.seconds);
  const title = ctx.t("tasks.irrigate", { duration });
  return { title, lines: [ctx.t("tasks.irrigateLine", { duration }), ctx.t("tasks.irrigateOnSite")], confirmLabel: title };
}

// Runs a confirmed planned irrigation. Its receipt is followed in the page's activity log, where
// the item's details hold the request id; the notice names the task.
export async function plannedIrrigation(env, row) {
  const { ctx, stage, log, onChanged } = env;
  const name = displayName(ctx, "manualTask", row);
  const path = `/stages/${encodeURIComponent(stage.stage_id)}/manual-tasks/irrigate`;
  const answer = await ctx.api.post(path, { task_id: row.task_id, due_at: row.due_at }, { action: irrigationPrompt(ctx, row).title });
  if (answer && answer.action) log.track(name, answer.action, { channel: "pump" });
  const notice = irrigationNotice(answer);
  ctx.notify(ctx.t(notice.key, { name }), notice.tone);
  await onChanged();
}

function actionsCell(env, body, row) {
  const { ctx, stage, onChanged } = env;
  const allowed = rowActions(row, body, ctx.me && ctx.me.entry);
  if (!allowed.record) return "—";
  const box = errorBox();
  const base = `/stages/${encodeURIComponent(stage.stage_id)}/manual-tasks`;
  const occurrence = { task_id: row.task_id, due_at: row.due_at };
  const name = displayName(ctx, "manualTask", row);
  const send = async (extra, label) => {
    await ctx.api.post(base, { ...occurrence, ...extra }, { action: label });
    ctx.notify(ctx.t("tasks.recorded", { name }), "ok");
    await onChanged();
  };
  const record = (outcome, label) => () => send({ outcome }, label);
  // Skipping asks first, with an optional reason sent as the note; a later record supersedes it.
  const skip = async () => {
    const label = ctx.t("tasks.markSkipped");
    const prompt = { title: ctx.t("tasks.skipTitle"), lines: [ctx.t("tasks.skipLine")], label: ctx.t("tasks.skipReason"), maxlength: REASON_CHARS, confirmLabel: label };
    const reason = await askReason(ctx.t, prompt);
    if (reason !== null) await send(reason ? { outcome: "skipped", note: reason } : { outcome: "skipped" }, label);
  };
  const prompt = irrigationPrompt(ctx, row);
  const irrigate = async () => {
    if (await confirmAction(ctx.t, prompt)) await plannedIrrigation(env, row);
  };
  const wrap = (run) => async () => {
    try {
      await run();
    } catch (error) {
      showErrors(box, error, ctx);
      throw error;
    }
  };
  const buttons = [];
  if (allowed.irrigate) buttons.push(button(prompt.title, "primary", wrap(irrigate), box));
  if (!DONE.has(row.status)) buttons.push(button(ctx.t("tasks.markDone"), allowed.irrigate ? "quiet" : "primary", wrap(record("done", ctx.t("tasks.markDone"))), box));
  if (row.status !== "skipped" && !DONE.has(row.status)) buttons.push(button(ctx.t("tasks.markSkipped"), "quiet", wrap(skip), box));
  return h("div", { class: "task-actions" }, h("div", { class: "task-buttons" }, buttons), box);
}

export function tasksView(env, body) {
  const { ctx } = env;
  const rows = visibleRows(body);
  if (!rows.length) return note(ctx.t(body.occurrences && body.occurrences.length ? "tasks.noneYet" : "tasks.empty"));
  const columns = [
    { label: ctx.t("tasks.due"), cell: (row) => timeText(ctx, row.due_at) },
    { label: ctx.t("tasks.kindTitle"), cell: (row) => kindCell(ctx, row) },
    { label: ctx.t("col.state"), cell: (row) => statusCell(ctx, row) },
    { label: ctx.t("tasks.actions"), cell: (row) => actionsCell(env, body, row) },
  ];
  const recent = rows.slice(0, SHOWN_ROWS);
  const older = rows.slice(SHOWN_ROWS);
  const more = older.length
    ? h("details", { class: "tasks-older", attrs: { "data-fold": "tasks:older" } }, h("summary", { text: ctx.t("tasks.older", { count: older.length }) }), table(columns, older, { label: ctx.t("tasks.list") }))
    : null;
  const rules = h("details", { class: "tasks-rules", attrs: { "data-fold": "tasks:rules" } }, h("summary", { text: ctx.t("tasks.rules") }), h("p", { text: ctx.t("tasks.rulesText") }));
  return h("div", { class: "tasks" }, note(ctx.t("tasks.lead")), rules, table(columns, recent, { label: ctx.t("tasks.list") }), more);
}
