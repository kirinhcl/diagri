// The project page's autonomy switch: models may fill gaps in the design for some days. The server
// sends project.autonomy only where the deployment has the switch; without it nothing is shown.
import { labelOr } from "../i18n.js";
import { h } from "../ui/dom.js";
import { simpleForm } from "../ui/forms.js";
import { afterWrite, confirmedButton, keyValues, note, section, timeText } from "../ui/section.js";

const SECONDS_PER_DAY = 86400;

// Each length with the date it ends on, counted on the server's clock.
function dayOptions(ctx, view) {
  return Array.from({ length: view.max_days }, (_, index) => {
    const days = index + 1;
    const until = timeText(ctx, view.now + days * SECONDS_PER_DAY);
    const label = days === 1 ? ctx.t("project.autonomy.oneDay", { until }) : ctx.t("project.autonomy.days", { days, until });
    return { value: days, label };
  });
}

// Who switched it on and until when, and after its end when and why.
function stateRows(ctx, view) {
  const rows = [[ctx.t("project.autonomy.state"), labelOr(ctx.t, "project.autonomy.state", view.state)]];
  if (!view.switched_by) return rows;
  rows.push(
    [ctx.t("project.autonomy.by"), view.switched_by],
    [ctx.t("project.autonomy.since"), timeText(ctx, view.switched_at)],
    [ctx.t("project.autonomy.until"), timeText(ctx, view.until)],
  );
  if (!view.end_reason) return rows;
  rows.push(
    [ctx.t("project.autonomy.endedAt"), timeText(ctx, view.ended_at)],
    [ctx.t("project.autonomy.ended"), labelOr(ctx.t, "project.autonomy.ended", view.end_reason)],
  );
  if (view.ended_by) rows.push([ctx.t("project.autonomy.endedBy"), view.ended_by]);
  return rows;
}

function controls(ctx, project, view) {
  if (!view.can_switch) return [note(ctx.t("project.autonomy.ownerOnly"))];
  const path = `/projects/${encodeURIComponent(project.project_id)}/autonomy`;
  const open = view.state !== "off";
  const submitLabel = ctx.t(open ? "project.autonomy.newDate" : "project.autonomy.on");
  const field = {
    name: "days",
    label: ctx.t("project.autonomy.length"),
    type: "select",
    options: dayOptions(ctx, view),
    value: view.default_days,
    required: true,
    parse: (text) => ({ value: Number(text) }),
  };
  const onSubmit = async ({ days }) => {
    const saved = await ctx.api.post(path, { on: true, days }, { action: submitLabel });
    afterWrite(ctx, ctx.t(saved?.state === "on" ? "project.autonomy.savedOn" : "project.autonomy.savedUnsure"));
  };
  const form = simpleForm({ fields: [field], submitLabel, onSubmit, ctx });
  if (!open) return [form];
  const label = ctx.t("project.autonomy.off");
  const run = async () => {
    await ctx.api.post(path, { on: false }, { action: label });
    afterWrite(ctx, ctx.t("project.autonomy.savedOff"));
  };
  const title = ctx.t("project.autonomy.offTitle");
  return [form, confirmedButton(ctx, { label, title, lines: [ctx.t("project.autonomy.offLine")], run })];
}

export function autonomySection(ctx, project) {
  const view = project.autonomy;
  if (!view) return null;
  return section(
    ctx.t("project.autonomy.title"),
    h("p", { class: "block-note warn", text: ctx.t("project.autonomy.noEffect") }),
    note(ctx.t("project.autonomy.meaning")),
    view.notifies ? null : note(ctx.t("project.autonomy.notPushed")),
    keyValues(stateRows(ctx, view)),
    ...controls(ctx, project, view),
  );
}
