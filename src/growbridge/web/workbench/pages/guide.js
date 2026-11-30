// The guide page: the one-page draft of the protocol (guide-sheet.js), or the round step (step 8) once a
// protocol is saved and nothing was chosen since, until the person asks to change the protocol. Every answer
// is kept on the server; this page only picks which of the two to show for the view it was given.
import { hrefFor } from "../router.js";
import { h } from "../ui/dom.js";
import { pageHead, section } from "../ui/section.js";
import { roundStep } from "./guide-review.js";
import { sheetPage } from "./guide-sheet.js";

const array = (value) => (Array.isArray(value) ? value : []);
const enc = encodeURIComponent;
const isView = (view) => Boolean(view) && Array.isArray(view.steps);

// The latest save came after every choice, so the protocol saved is what the choices make: there is nothing
// new to save until something is chosen again.
export function savedUnchanged(session) {
  const last = array(session.saved).at(-1);
  if (!last || !Number.isInteger(last.seq)) return false;
  return array(session.steps).every((entry) => !entry.chosen || entry.chosen.seq < last.seq);
}

export async function render(ctx, { sessionId }) {
  const base = `/guide/sessions/${enc(sessionId)}`;
  ctx.setBreadcrumbs([{ label: ctx.t("nav.projects"), href: hrefFor("projects") }, { label: ctx.t("crumb.guide") }]);
  const body = h("div", { class: "guide-body" });
  let sheet = null;
  let changing = false; // the person asked to change the saved protocol: the sheet shows until the next save

  // Each view the server gives: the round step after a save with no choice since, otherwise the sheet.
  async function show(view) {
    if (!isView(view)) return;
    if (savedUnchanged(view) && !changing) {
      sheet = null;
      const onChange = () => change(view);
      body.replaceChildren(section(ctx.t("guide.step.round"), roundStep(ctx, { session: view, saved: array(view.saved).at(-1), onChange })));
      return;
    }
    if (sheet) {
      await sheet.redraw(view);
      return;
    }
    sheet = await sheetPage(ctx, { session: view, base, onView: show, onSaved: saved });
    body.replaceChildren(sheet.element);
  }

  // The round step's "change the protocol": the same session's sheet, nothing sent.
  function change(view) {
    changing = true;
    return show(view);
  }

  // A protocol saved from the sheet: the round step comes back.
  function saved(view) {
    changing = false;
    return show(view);
  }

  await show(await ctx.api.get(base));
  const element = h("div", { class: "page guide" }, pageHead(ctx.t("guide.title"), ctx.t("guide.lead")), body);
  const refresh = async () => show(await ctx.api.get(base));
  return { element, refresh };
}
