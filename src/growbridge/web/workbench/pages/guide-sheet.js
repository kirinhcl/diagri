// The guide's one-page draft: the state of the newest draft at the top, then one block per answer step, each
// changed in place through that step's own card (guide-steps.js). What a block shows comes from the server's
// `sheet` (a drafted value, or what the person chose); nothing here decides it, and nothing is written but
// what the person sends. Without a model the page has no draft button and says nothing about one. The foot
// holds the review's checks and the one save button, which submits the full protocol form folded below it.
import { ApiError } from "../api.js";
import { labelOr, textOr } from "../i18n.js";
import { h } from "../ui/dom.js";
import { formChanged } from "../ui/forms.js";
import { protocolName } from "../ui/names.js";
import { errorBox, errorParts, showErrors, techDetails } from "../ui/section.js";
import { factorWait, measuresGapParts } from "./guide-gap.js";
import { reviewParts, savedUnchanged } from "./guide-review.js";
import { stepCard } from "./guide-steps.js";

const STEPS = ["question", "crop", "treatments", "measures", "analysis", "scale"];
const MODEL_REASON = "guide_model_";
const array = (value) => (Array.isArray(value) ? value : []);
const enc = encodeURIComponent;
const isView = (view) => Boolean(view) && Array.isArray(view.steps);
let counter = 0;

// --- what a block shows ------------------------------------------------------------------------------

// The answer of a step on one line.
export function summaryOf(ctx, step, answer) {
  const { t } = ctx;
  const a = answer || {};
  if (step === "question") return a.question || "";
  if (step === "crop") return [a.crop, a.cultivar, a.crop_taxon].filter(Boolean).join(" · ");
  if (step === "treatments") return array(a.treatments).map((row) => row.name).join(t("common.listSep"));
  if (step === "measures") return t("guide.summary.measures", { n: array(a.variables).length });
  if (step === "analysis") return [textOr(t, "guide.methodName", a.method), a.target_effect].filter((part) => part !== null && part !== undefined).join(" · ");
  const count = a.layout === "tents" ? ["guide.scale.rounds", a.rounds] : ["guide.scale.blocks", a.blocks];
  return [textOr(t, "guide.layout", a.layout), `${t(count[0])} ${count[1]}`].filter(Boolean).join(" · ");
}

const blankBlock = (step) => ({ step, answer: null, source: null, origin: null, option_ids: [], reason: "", gap: null, dropped: null, entries: [], entries_dropped: [], draft: null, unverified: [], stale: false, needs_review: false, suggestion: null });
const blockOf = (session, step) => array(session.sheet && session.sheet.blocks).find((entry) => entry.step === step) || blankBlock(step);
const hasAnswer = (block) => block.answer !== null && block.answer !== undefined;

// A copy of the session whose steps hold what each block shows (answer and options), so a step card opened
// on a block starts from the value on the page, drafted or chosen. A step with nothing shown stays as it is.
export function withShown(session) {
  const steps = array(session.steps).map((entry) => {
    const block = blockOf(session, entry.step);
    if (!hasAnswer(block)) return entry;
    return { ...entry, chosen: { ...(entry.chosen || { step: entry.step }), answer: block.answer, option_ids: array(block.option_ids) } };
  });
  return { ...session, steps };
}

const sourcePill = (ctx, source) => h("span", { class: ["pill", `pill-source-${source}`], text: labelOr(ctx.t, "guide.source", source) });
const labelled = (cls, label, text, ...more) => h("p", { class: ["guide-block-line", cls] }, h("span", { class: "guide-block-label", text: label }), h("span", { text }), ...more);
const warning = (text) => h("p", { class: "block-note warn guide-block-note", text });

// The question block also shows the hypothesis. The question is always the person's; the hypothesis carries the
// AI mark while the block's suggestion says it is still as drafted, drafted or already confirmed.
function hypothesisLine(ctx, block) {
  const hypothesis = block.step === "question" && hasAnswer(block) ? block.answer.hypothesis : "";
  if (!hypothesis) return null;
  const drafted = array(block.suggestion && block.suggestion.fields).includes("hypothesis");
  return labelled("guide-block-hypothesis", ctx.t("guide.sheet.hypothesis"), hypothesis, drafted ? sourcePill(ctx, "model") : null);
}

// Only a drafted value has the draft's reason; a chosen one is the person's own.
const reasonLine = (ctx, block) => (block.origin === "draft" && block.reason ? labelled("guide-block-reason", ctx.t("guide.sheet.reason"), block.reason) : null);

// How the program counted a drafted scale. From the AI's estimate of the endpoint's spread the page names that
// estimate and its basis, since it is an assumption to check. A pilot says why it is one: no estimate (or a draft
// made before sizing was recorded), or an estimate with no usable target effect; the scale editor's sample-size
// helper can still count it once both are known.
function sizingLine(ctx, block) {
  if (block.step !== "scale" || block.origin !== "draft") return null;
  const note = (cls, text) => h("p", { class: ["block-note", "guide-block-note", cls], text });
  const sizing = block.sizing;
  if (sizing && sizing.pilot && sizing.sd != null) return note("guide-block-pilot", ctx.t("guide.sheet.pilotNoEffect", { sd: sizing.sd }));
  if (!sizing || sizing.pilot) return note("guide-block-pilot", ctx.t("guide.sheet.pilot"));
  const counted = ctx.t("guide.sheet.sized", { sd: sizing.sd, effect: sizing.effect });
  const basis = sizing.sd_basis ? ctx.t("guide.sheet.sdBasis", { basis: sizing.sd_basis }) : "";
  return note("guide-block-sized", [counted, basis].filter(Boolean).join(" "));
}

// Why a block is empty and what to look at again. The server's words for a dropped block stay in the details.
function blockNotes(ctx, block) {
  const { t } = ctx;
  const unverified = array(block.unverified);
  const lines = [
    block.gap ? t("guide.sheet.gap", { wanted: block.gap }) : null,
    block.dropped ? t("guide.sheet.dropped") : null,
    unverified.length ? t("guide.sheet.unverified", { names: unverified.join(t("common.listSep")) }) : null,
    block.stale ? t("guide.sheet.stale") : null,
    block.needs_review ? t("guide.status.needs_review") : null,
  ];
  const details = block.dropped ? techDetails(t, [[t("tech.reason"), block.dropped]]) : null;
  return [...lines.filter(Boolean).map(warning), details];
}

const waitingNote = (ctx) => h("p", { class: "guide-waiting", text: ctx.t("guide.sheet.waiting") });

// One block: the step's name, what it shows with where it came from, the draft's reason, the notes, and a
// button that opens the step in its place ("change" when something is shown, "fill in" when nothing is).
export function blockCard(ctx, { block, onEdit, waiting = false, gap = null }) {
  const id = `guide-block-${++counter}`;
  const has = hasAnswer(block);
  const title = h("h2", { class: "guide-block-title", attrs: { id }, text: ctx.t(`guide.step.${block.step}`) });
  const label = ctx.t(has ? "guide.sheet.edit" : "guide.sheet.fill");
  const edit = h("button", { class: ["button", "button-quiet", "guide-block-edit"], attrs: { type: "button", "aria-describedby": id }, text: label, on: { click: () => onEdit(block) } });
  const value = has ? h("p", { class: "guide-block-value" }, block.source ? sourcePill(ctx, block.source) : null, h("span", { text: summaryOf(ctx, block.step, block.answer) })) : null;
  const catalog = block.step === "measures" && gap ? measuresGapParts(ctx, block, gap) : [];
  const factors = block.step === "treatments" && block.gap ? factorWait(ctx) : null;
  const body = h("div", { class: "guide-block-body" }, value, hypothesisLine(ctx, block), reasonLine(ctx, block), sizingLine(ctx, block), blockNotes(ctx, block), factors, catalog, waiting ? waitingNote(ctx) : null);
  const attrs = { "data-step": block.step, "aria-labelledby": id, "aria-busy": waiting ? "true" : null };
  return h("section", { class: ["guide-block", waiting ? "guide-block-waiting" : null], attrs }, title, edit, body);
}

// --- the draft's state -------------------------------------------------------------------------------

// Why a draft failed: a budget refusal in its denial text, the model's own failures in this page's words.
function failureText(ctx, reason) {
  const ours = typeof reason === "string" && reason.startsWith(MODEL_REASON);
  const text = ours ? textOr(ctx.t, "guide.model", reason) : textOr(ctx.t, ["msg", "denial"], reason);
  return ctx.t("guide.sheet.failed", { reason: text || ctx.t("common.unknown") });
}

function draftLines(ctx, { draft, waiting }) {
  if (waiting) return [waitingNote(ctx)];
  if (!draft) return [];
  if (!draft.ok) return [warning(failureText(ctx, draft.reason)), techDetails(ctx.t, [[ctx.t("tech.code"), draft.reason]])];
  return draft.stale ? [warning(ctx.t("guide.sheet.stale"))] : [];
}

// Whether the page offers to draft (the top's button, and "draft the measures again" in a gap): a model is on, the
// question is asked, and no draft is on its way.
function mayDraft(sheet, waiting) {
  const asked = hasAnswer(array(sheet && sheet.blocks).find((entry) => entry.step === "question") || {});
  return Boolean(sheet && sheet.model === true) && asked && !waiting;
}

// The newest draft's state (on its way, failed, made for an older question), a refused request to draft and, when a
// model is on and the question is asked, the button that drafts (again). A draft overtaken by a save never reaches
// the page. The lines are told in the sheet's live region, the button sits beside it (so it is not read out).
function statusParts(ctx, { sheet, waiting, failure, onDraft }) {
  const draft = (sheet && sheet.draft) || null;
  const canDraft = mayDraft(sheet, waiting);
  const label = ctx.t(draft ? "guide.sheet.redraft" : "guide.sheet.draft");
  const tone = draft ? "button-quiet" : "button-primary";
  const button = canDraft ? h("button", { class: ["button", tone, "guide-draft-button"], attrs: { type: "button" }, text: label, on: { click: onDraft } }) : null;
  const refused = failure ? h("div", { class: "form-status form-status-error" }, errorParts(ctx, failure)) : null;
  return { lines: [...draftLines(ctx, { draft, waiting }), refused].filter(Boolean), button };
}

// A live region made once and kept: only its children change, and only when what they say changes, so a screen
// reader hears each new state once.
const lastSaid = new WeakMap();
function tell(live, nodes) {
  const said = nodes.map((node) => node.textContent).join("\n");
  if (lastSaid.get(live) === said) return;
  lastSaid.set(live, said);
  live.replaceChildren(...nodes);
}

// --- the checks and the save -------------------------------------------------------------------------

// What holds the save back whatever the review says. A block drafted for an older question: the review composes
// what the blocks show, stale drafts too, so this is read from the blocks. A save after every choice with no draft
// shown since: saving would only store the same protocol again as a new version (a draft made after the save is
// not a choice yet, so it counts as a change).
function heldReasons(ctx, session) {
  const blocks = array(session.sheet && session.sheet.blocks);
  const stale = blocks.some((entry) => entry.stale === true);
  const unchanged = savedUnchanged(session) && !blocks.some((entry) => entry.origin === "draft");
  const last = array(session.saved).at(-1);
  return [
    stale ? ctx.t("guide.sheet.blockedStale") : null,
    unchanged ? ctx.t("guide.sheet.blockedUnchanged", { protocol: protocolName(ctx.t, last.protocol_id, last.version) }) : null,
  ].filter(Boolean);
}

// The protocol form inside what protocolForm returns.
function formIn(node) {
  if (node.localName === "form") return node;
  for (const child of node.children || []) {
    const found = formIn(child);
    if (found) return found;
  }
  return null;
}

// Submits the folded form as its own submit button does, the browser checking the fields first. Without
// requestSubmit (older browsers, the tests' DOM) the form gets the same cancelable submit event.
function submitForm(form) {
  if (typeof form.requestSubmit === "function") form.requestSubmit();
  else form.dispatchEvent(new Event("submit", { cancelable: true }));
}

// The save button, and why it cannot be pressed when it cannot. Pressed, it submits the folded form.
function saveRow(ctx, { form, reasons, refusal }) {
  const id = `guide-save-why-${++counter}`;
  const blocked = reasons.length > 0 || !form;
  const why = reasons.length ? h("div", { class: "guide-save-why", attrs: { id } }, reasons.map((text) => warning(text))) : null;
  const press = () => {
    refusal.hidden = true;
    submitForm(form);
  };
  const attrs = { type: "button", disabled: blocked, "aria-describedby": why ? id : null };
  const button = h("button", { class: ["button", "button-primary", "guide-save"], attrs, text: ctx.t("guide.sheet.save"), on: blocked ? {} : { click: press } });
  return h("div", { class: "guide-save-row" }, button, why);
}

// The full protocol form, folded (open when the one it replaces was). While the save is held back the fold says why
// instead, so no form's own submit button can get round the save button.
function foldFor(ctx, { form, body, reasons, open }) {
  const content = form ? body : reasons.map((text) => h("p", { class: "block-note", text }));
  const fold = h("details", { class: "guide-full-form", attrs: { open: open || null } }, h("summary", { text: ctx.t("guide.sheet.fullForm") }), content);
  // A field the browser refuses is shown to the person, not left in a closed fold.
  if (form) form.addEventListener("invalid", () => fold.setAttribute("open", ""), true);
  return fold;
}

// The foot of the one-page draft: the review's checks (each linked to its block), the carried script hash, the
// save button and, folded away, the full protocol form the button submits, so the protocol is always built by
// the form as by hand. The form is made only when nothing holds the save back. Saving first accepts what the
// blocks show as drafted; a refusal of any part of the save is said beside the button. A failure to note the
// save replaces the button and the form. Gives the foot's element, its form (null when there is none) and fold.
export async function checksAndSave(ctx, { session, base, project, onSaved, onOpenStep, open = false }) {
  const review = await ctx.api.get(`${base}/review`);
  const held = heldReasons(ctx, session);
  const area = h("div", { class: "guide-save-area" });
  const refusal = errorBox();
  refusal.classList.add("guide-save-refusal");
  const beforeSave = () => ctx.api.post(`${base}/accept`, {}, { action: ctx.t("guide.sheet.save") });
  const onRefused = (error) => showErrors(refusal, error, ctx);
  const offerForm = held.length === 0;
  const parts = reviewParts(ctx, { session, project, review, holder: area, onSaved, onOpenStep, beforeSave, onRefused, offerForm });
  const reasons = parts.ready ? held : [...held, ctx.t("guide.sheet.blockedChecks")];
  const form = reasons.length ? null : formIn(parts.body[0]);
  const fold = foldFor(ctx, { form, body: parts.body, reasons, open });
  area.append(saveRow(ctx, { form, reasons, refusal }), refusal, fold);
  return { element: h("div", { class: "guide-checks" }, parts.checks, parts.hash, area, parts.box), form, fold };
}

// --- the page ----------------------------------------------------------------------------------------

const needsQuestion = (session) => !(array(session.steps).find((entry) => entry.step === "question") || {}).chosen;
const failureBox = (ctx, error) => h("div", { class: "form-status form-status-error", attrs: { role: "status" } }, errorParts(ctx, error));
const DRAFT_RUNNING = "guide_draft_running";

// A draft is on its way: this page asked for it, or the server says one is being made (asked before a reload, or
// from another tab).
const isWaiting = (sheet) => sheet.waiting || Boolean(sheet.session.sheet && sheet.session.sheet.drafting === true);

// The first element in `root` (depth first) that `match` accepts, skipping what is hidden.
function firstIn(root, match) {
  if (!root || (root.hasAttribute && root.hasAttribute("hidden"))) return null;
  if (match(root)) return root;
  for (const child of root.children || []) {
    const found = firstIn(child, match);
    if (found) return found;
  }
  return null;
}
const FIELD_TAGS = new Set(["input", "select", "textarea"]);
const isField = (el) => FIELD_TAGS.has(el.localName) && el.getAttribute("type") !== "hidden" && !el.hasAttribute("disabled");
const hasClass = (name) => (el) => Boolean(el.classList && el.classList.contains(name));

// The keyboard goes back to the block's own button, drawn again with the block.
function focusBlock(sheet, step) {
  const button = firstIn(sheet.slots.get(step), hasClass("guide-block-edit"));
  if (button) button.focus();
}

// After a proposal, a review or a withdrawal the server took: say so and read the session again, so the sheet's
// proposals are what the server holds. A session that cannot be read is said so; the request itself went through.
async function afterCatalogChange(ctx, sheet, message) {
  ctx.notify(message, "ok");
  try {
    const view = await ctx.api.get(sheet.base);
    if (isView(view)) await sheet.onView(view);
  } catch {
    ctx.notify(ctx.t("vocab.guide.reloadFailed"), "error");
  }
}

function gapOf(ctx, sheet) {
  return {
    sessionId: sheet.session.session.session_id,
    proposals: array(sheet.session.sheet && sheet.session.sheet.proposals),
    forms: sheet.entryForms,
    canDraft: mayDraft(sheet.session.sheet, isWaiting(sheet)),
    onChange: (message) => afterCatalogChange(ctx, sheet, message),
    onRedraft: () => startDraft(ctx, sheet),
    onPick: () => openEditor(ctx, sheet, "measures", { focus: true }),
  };
}

function cardFor(ctx, sheet, step) {
  const waiting = isWaiting(sheet) && step !== "question";
  return blockCard(ctx, { block: blockOf(sheet.session, step), onEdit: () => openEditor(ctx, sheet, step, { focus: true }), waiting, gap: gapOf(ctx, sheet) });
}

// The step whose block button has the keyboard (an open editor is not drawn again, so it keeps it anyway).
function focusedBlock(sheet) {
  const active = document.activeElement;
  if (!active || !hasClass("guide-block-edit")(active)) return null;
  for (const [step, slot] of sheet.slots) if (!sheet.editors.has(step) && slot.contains(active)) return step;
  return null;
}

// Draws the state, the draft button and every block anew; a block button that had the keyboard gets it back
// on the block drawn in its place (a draft landing must not drop it).
function draw(ctx, sheet) {
  const kept = focusedBlock(sheet);
  const onDraft = () => startDraft(ctx, sheet);
  const { lines, button } = statusParts(ctx, { sheet: sheet.session.sheet, waiting: isWaiting(sheet), failure: sheet.failure, onDraft });
  tell(sheet.live, lines);
  sheet.actions.replaceChildren(...(button ? [button] : []));
  for (const [step, slot] of sheet.slots) slot.replaceChildren(sheet.editors.get(step) || cardFor(ctx, sheet, step));
  if (kept) focusBlock(sheet, kept);
}

// The step's card, framed where the block was; a card the person opened can be put away unsent. The first
// question cannot: the page has nothing to show before it.
function editorFrame(ctx, card, onCancel) {
  const cancel = onCancel ? h("button", { class: ["button", "button-quiet", "guide-editor-cancel"], attrs: { type: "button" }, text: ctx.t("common.cancel"), on: { click: onCancel } }) : null;
  return h("div", { class: "guide-editor" }, card, cancel);
}

// A drafted block's card sends the draft it was opened on, so an unchanged draft is recorded as the model's.
function suggestionOf(block) {
  const ref = block.origin === "draft" ? block.suggestion : null;
  return ref ? { draft: ref.draft, seq: ref.seq } : null;
}

// Opens the step in the block's place: its options are read, its card starts from the value on the page.
// Saving closes it (a card that asks the person to look at something stays open) and the page is drawn
// from the server's answer; the first question, with a model on, then drafts the rest. Opened by the person
// (`focus`), the card takes the keyboard at its first field; closed or saved, the block's button gets it back.
async function openEditor(ctx, sheet, step, { focus = false } = {}) {
  const first = step === "question" && needsQuestion(sheet.session);
  const drafts = first && Boolean(sheet.session.sheet && sheet.session.sheet.model);
  const onChosen = (view, { stay = false } = {}) => {
    if (!stay) sheet.editors.delete(step);
    const drawn = sheet.onView(view);
    if (!stay) Promise.resolve(drawn).then(() => focusBlock(sheet, step));
    if (drafts && !stay) startDraft(ctx, sheet);
  };
  const close = () => {
    sheet.editors.delete(step);
    draw(ctx, sheet);
    focusBlock(sheet, step);
  };
  try {
    const options = await ctx.api.get(`${sheet.base}/steps/${step}`);
    const submitLabel = drafts ? ctx.t("guide.sheet.draft") : null;
    const card = stepCard(ctx, { session: withShown(sheet.session), step, options, onChosen, suggestion: suggestionOf(blockOf(sheet.session, step)), submitLabel });
    const frame = editorFrame(ctx, card, first ? null : close);
    sheet.editors.set(step, frame);
    draw(ctx, sheet);
    const field = focus ? firstIn(frame, isField) : null;
    if (field) field.focus();
  } catch (error) {
    sheet.slots.get(step).replaceChildren(cardFor(ctx, sheet, step), failureBox(ctx, error));
  }
}

// The view after a request to draft was refused because a draft is already being made, so that draft's waiting is
// shown instead of the refusal. Null for any other refusal, or when even the view cannot be read: the refusal is
// shown then.
async function viewWhileRunning(ctx, sheet, error) {
  if (!(error instanceof ApiError) || error.reason !== DRAFT_RUNNING) return null;
  try {
    return await ctx.api.get(sheet.base);
  } catch {
    return null;
  }
}

// Asks the server for a draft. Meanwhile every block but the question says so, and every block can still be
// opened and changed; the answer's view is drawn when it comes, a refusal is shown at the top.
async function startDraft(ctx, sheet) {
  sheet.waiting = true;
  sheet.failure = null;
  draw(ctx, sheet);
  let view = null;
  try {
    view = await ctx.api.post(`${sheet.base}/draft`, {}, { action: ctx.t("guide.sheet.draft") });
  } catch (error) {
    view = await viewWhileRunning(ctx, sheet, error);
    if (!isView(view)) sheet.failure = error;
  }
  sheet.waiting = false;
  if (isView(view)) sheet.onView(view);
  else draw(ctx, sheet);
}

// The person typed into the full form and the page has something new to show: the form is kept as they left
// it, open, and the page says so beside a button that draws the foot again from what the blocks now show.
function holdFoot(ctx, sheet) {
  if (sheet.fold) sheet.fold.setAttribute("open", "");
  tell(sheet.footLive, [warning(ctx.t("guide.sheet.formHeld"))]);
  const update = h("button", { class: ["button", "button-quiet", "guide-form-update"], attrs: { type: "button" }, text: ctx.t("guide.sheet.formUpdate"), on: { click: () => drawFoot(ctx, sheet, { force: true }) } });
  sheet.footActions.replaceChildren(update);
}

// The foot is made again for each view, since the review composes what the blocks now show; there is none
// before the question. The project is read once. A foot that comes back after a newer one is dropped. A full
// form the person changed is not replaced unless they ask (`force`); an open one is made open again.
async function drawFoot(ctx, sheet, { force = false } = {}) {
  const mine = ++sheet.footDrawn;
  if (!force && sheet.form && formChanged(sheet.form)) return holdFoot(ctx, sheet);
  const open = Boolean(sheet.fold && sheet.fold.hasAttribute("open"));
  const put = (made) => {
    if (mine !== sheet.footDrawn) return;
    tell(sheet.footLive, []);
    sheet.footActions.replaceChildren();
    sheet.form = (made && made.form) || null;
    sheet.fold = (made && made.fold) || null;
    sheet.foot.replaceChildren(...(made ? [made.element] : []));
  };
  if (needsQuestion(sheet.session)) return put(null);
  try {
    sheet.project = sheet.project || (await ctx.api.get(`/projects/${enc(sheet.session.session.project_id)}`));
    const onOpenStep = (step) => openEditor(ctx, sheet, step, { focus: true });
    put(await checksAndSave(ctx, { session: sheet.session, base: sheet.base, project: sheet.project, onSaved: sheet.onSaved, onOpenStep, open }));
  } catch (error) {
    put({ element: failureBox(ctx, error) });
  }
}

// A new view: every block is drawn again around the cards left open. A session with no question yet opens
// the question's card at the top.
async function redraw(ctx, sheet, view) {
  if (isView(view)) sheet.session = view;
  draw(ctx, sheet);
  if (needsQuestion(sheet.session) && !sheet.editors.has("question")) await openEditor(ctx, sheet, "question");
  await drawFoot(ctx, sheet);
}

// The one-page draft. Every view the sheet gets from the server goes to `onView(view)`, which decides what the
// page shows and calls `redraw(view)` to draw the sheet again (without it the sheet redraws itself). The
// checks and the save go in the foot below the blocks and tell the page through `onSaved(view)`. The draft's
// state and a kept full form are told in two live regions made here, once.
export async function sheetPage(ctx, { session, base, onView = null, onSaved = null }) {
  const slots = new Map(STEPS.map((step) => [step, h("div", { class: "guide-slot", attrs: { "data-step": step } })]));
  const live = h("div", { class: "guide-sheet-live", attrs: { "aria-live": "polite" } });
  const actions = h("div", { class: "guide-sheet-actions" });
  const head = h("div", { class: "guide-sheet-head" }, h("div", { class: "guide-sheet-status" }, live, actions));
  const footLive = h("div", { class: "guide-foot-live", attrs: { "aria-live": "polite" } });
  const footActions = h("div", { class: "guide-foot-actions" });
  const foot = h("div", { class: "guide-sheet-foot" });
  const parts = { slots, live, actions, foot, footLive, footActions };
  // `editors`: the step cards left open, by step; `entryForms`: the catalog proposal forms left open in a gap, by
  // draft and entry (guide-gap.js). Both are put back each time the blocks are drawn.
  const sheet = { ...parts, session, base, form: null, fold: null, waiting: false, failure: null, editors: new Map(), entryForms: new Map(), project: null, footDrawn: 0 };
  sheet.onView = onView || ((view) => redraw(ctx, sheet, view));
  sheet.onSaved = onSaved || sheet.onView;
  const blocks = h("div", { class: "guide-sheet-blocks" }, [...slots.values()]);
  const footNote = h("div", { class: "guide-foot-note" }, footLive, footActions);
  const element = h("div", { class: "guide-sheet" }, head, blocks, footNote, foot);
  await redraw(ctx, sheet, session);
  return { element, redraw: (view) => redraw(ctx, sheet, view) };
}
