// The guide page: the one-page draft of the protocol (guide-sheet.js), or the round step (step 8) once a
// protocol is saved and nothing was chosen since, until the person asks to change the protocol. Every answer
// is kept on the server; this page only picks which of the two to show for the view it was given. Asking to
// change the protocol is kept in the address (`?change=1`), so a reload shows the sheet still; a save takes it
// out again. While the server says a draft is being made, the page asks again every few seconds until it lands.
import { hrefFor } from "../router.js";
import { h } from "../ui/dom.js";
import { pageHead, section } from "../ui/section.js";
import { roundStep, savedUnchanged } from "./guide-review.js";
import { sheetPage } from "./guide-sheet.js";

const POLL_SECONDS = 4; // how soon a draft made before a reload, or in another tab, is shown once it lands
const CHANGING = "1";
const array = (value) => (Array.isArray(value) ? value : []);
const enc = encodeURIComponent;
const isView = (view) => Boolean(view) && Array.isArray(view.steps);
const drafting = (view) => Boolean(view && view.sheet && view.sheet.drafting === true);

export async function render(ctx, { sessionId, change = null }) {
  const base = `/guide/sessions/${enc(sessionId)}`;
  ctx.setBreadcrumbs([{ label: ctx.t("nav.projects"), href: hrefFor("projects") }, { label: ctx.t("crumb.guide") }]);
  const body = h("div", { class: "guide-body" });
  let sheet = null;
  let changing = change === CHANGING; // the person asked to change the saved protocol: the sheet shows until the next save
  let latest = null; // the last view shown
  let shown = 0; // how many views were shown: a poll's answer is dropped when another view came while it was asked

  // Each view the server gives: the round step after a save with no choice since, otherwise the sheet.
  async function show(view) {
    if (!isView(view)) return;
    latest = view;
    shown += 1;
    if (savedUnchanged(view) && !changing) {
      sheet = null;
      const onChange = () => changeProtocol(view);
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

  // The round step's "change the protocol": the same session's sheet, nothing sent; the address says so.
  function changeProtocol(view) {
    changing = true;
    ctx.replaceHash(hrefFor("guide", { sessionId, change: true }));
    return show(view);
  }

  // A protocol saved from the sheet: the round step comes back, and the address no longer says "change".
  function saved(view) {
    if (changing) ctx.replaceHash(hrefFor("guide", { sessionId }));
    changing = false;
    return show(view);
  }

  // Polled: asks only while the last view says a draft is being made, and draws the answer only when it differs
  // from what is shown and no other view came meanwhile (the page's own draft request, say).
  async function poll() {
    if (!drafting(latest)) return;
    const asked = shown;
    const view = await ctx.api.get(base);
    if (asked !== shown || JSON.stringify(view) === JSON.stringify(latest)) return;
    await show(view);
  }

  await show(await ctx.api.get(base));
  const element = h("div", { class: "page guide" }, pageHead(ctx.t("guide.title"), ctx.t("guide.lead")), body);
  return { element, refresh: poll, pollSeconds: POLL_SECONDS };
}
