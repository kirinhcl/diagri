// The guide page: the one-page draft of the protocol (guide-sheet.js), or the round step (step 8) once a
// protocol is saved and nothing was chosen since. Every answer is kept on the server; this page only picks
// which of the two to show for the view it was given.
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

  // Each view the server gives: the round step after a save with no choice since, otherwise the sheet.
  async function show(view) {
    if (!isView(view)) return;
    if (savedUnchanged(view)) {
      sheet = null;
      body.replaceChildren(section(ctx.t("guide.step.round"), roundStep(ctx, { session: view, saved: array(view.saved).at(-1) })));
      return;
    }
    if (sheet) {
      await sheet.redraw(view);
      return;
    }
    sheet = await sheetPage(ctx, { session: view, base, onView: show, onSaved: show });
    body.replaceChildren(sheet.element);
  }

  await show(await ctx.api.get(base));
  const element = h("div", { class: "page guide" }, pageHead(ctx.t("guide.title"), ctx.t("guide.lead")), body);
  const refresh = async () => show(await ctx.api.get(base));
  return { element, refresh };
}
