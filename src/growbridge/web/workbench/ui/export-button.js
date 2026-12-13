// One button that downloads a round's or a whole project's results as a zip. Not ready: disabled,
// with the reason beside it. While packing it ignores further clicks; a refusal is shown beside it.
import { textOr } from "../i18n.js";
import { h } from "./dom.js";
import { errorBox, showErrors } from "./section.js";

const LABELS = { round: "export.round", project: "export.project" };
const SCOPES = { round: "rounds", project: "projects" };

function pathOf(ctx, scope, id) {
  return `/${SCOPES[scope]}/${encodeURIComponent(id)}/export?lang=${encodeURIComponent(ctx.lang)}`;
}

function notReadyText(ctx, reason) {
  return textOr(ctx.t, "export.notReady", reason) || ctx.t("export.notReady.other");
}

// Through a temporary link, which the browser saves under the server's file name.
export function save(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = h("a", { attrs: { href: url, download: filename, hidden: true } });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

function makeButton(ctx, scope, compact, label) {
  const attrs = { type: "button" };
  if (compact) Object.assign(attrs, { "aria-label": ctx.t("export.roundShort"), title: ctx.t("export.roundShort") });
  const classes = ["button", compact ? "button-quiet" : "button-primary", "export-button"];
  return h("button", { class: classes, attrs, text: compact ? "⤓" : label });
}

export function exportButton(ctx, { scope, id, state, compact = false }) {
  const label = ctx.t(LABELS[scope]);
  const button = makeButton(ctx, scope, compact, label);
  const box = errorBox();
  const ready = Boolean(state && state.ready);
  button.disabled = !ready;
  const why = ready ? null : h("p", { class: "export-note", text: notReadyText(ctx, state && state.reason) });
  let busy = false;
  button.addEventListener("click", async () => {
    if (busy || !ready) return;
    busy = true;
    box.hidden = true;
    button.disabled = true;
    if (!compact) button.textContent = ctx.t("export.busy");
    try {
      const { blob, filename } = await ctx.api.download(pathOf(ctx, scope, id));
      save(blob, filename);
    } catch (error) {
      showErrors(box, error, ctx);
    } finally {
      busy = false;
      button.disabled = false;
      if (!compact) button.textContent = label;
    }
  });
  return h("div", { class: ["export-action", compact ? "export-compact" : null] }, button, why, box);
}
