// What the guide's blocks say about a catalog gap. A measures block with a gap lists the entries the AI drafted
// (each with the state of this session's proposal of it and, while none is waiting or in effect, a button to
// propose it, the form opening filled in), a button to fill one in by hand, and the proposals made from this
// session with their state; once one is in effect it offers to draft the measures again or to choose them yourself.
// A treatments gap only says that factors have to wait. The proposal itself is sent and checked by the server (a
// drafted entry must be one of this session's drafts).
//
// An open form is kept in the sheet's `forms` (keyed by the draft and the entry, or "own" for the empty form), the
// way the sheet keeps an open step editor: the sheet draws its blocks again often (a draft lands, another card
// opens), and each time the form is put back as the person left it. Only a sent proposal or Cancel closes it.
import { labelOr } from "../i18n.js";
import { h } from "../ui/dom.js";
import { entryForm, entrySummary, inEffect, loadQuantities, proposalStatus } from "./catalog-entry.js";
import { errorParts } from "../ui/section.js";

const array = (value) => (Array.isArray(value) ? value : []);
const OWN = "own";
const button = (ctx, text, onClick, tone = "quiet") => h("button", { class: ["button", `button-${tone}`], attrs: { type: "button" }, text, on: { click: onClick } });
const draftedKey = (draftId, entryId) => `draft:${draftId || ""}:${entryId}`;

// A line saying treatment factors have to wait; nothing to press.
export const factorWait = (ctx) => h("p", { class: "block-note warn guide-block-note guide-factor-wait", text: ctx.t("vocab.guide.factorWait") });

// Opens the proposal form under `key` in `holder`, unless it is open already (what was typed stays): the
// quantities are read now, the entry is sent with where it came from. Sent or cancelled, it leaves the sheet.
async function openForm(ctx, holder, { key, forms, initial, origin, onChange }) {
  if (forms.get(key)) return;
  try {
    const quantities = await loadQuantities(ctx);
    let form = null;
    const close = () => {
      forms.delete(key);
      if (form) form.remove();
    };
    const onSubmit = async (values) => {
      await ctx.api.post("/catalog/proposals", { ...values, kind: "manual", ...origin }, { action: ctx.t("vocab.propose") });
      close();
      await onChange(ctx.t("vocab.proposed"));
    };
    form = entryForm(ctx, { initial, quantities, onSubmit, onCancel: close });
    forms.set(key, form);
    holder.replaceChildren(form);
  } catch (error) {
    holder.replaceChildren(...errorParts(ctx, error));
  }
}

// The holder of a form: the open one put back, or empty.
const formHolder = (forms, key) => h("div", { class: "guide-gap-form" }, forms.get(key) || null);

// The newest proposal of this session for a drafted entry (the server lists them oldest first), and whether one
// still waits or is in effect, so the same entry is not proposed twice.
function ownProposals(proposals, entryId) {
  const mine = proposals.filter((p) => p.entry && p.entry.id === entryId);
  return { newest: mine.at(-1) || null, taken: mine.some((p) => p.state === "pending" || inEffect(p)) };
}

function draftedEntry(ctx, entry, { origin, proposals, forms, onChange }) {
  const key = draftedKey(origin.draft_id, entry.id);
  const holder = formHolder(forms, key);
  const { newest, taken } = ownProposals(proposals, entry.id);
  const open = () => openForm(ctx, holder, { key, forms, initial: entry, origin: { ...origin, from_draft: true }, onChange });
  const state = newest ? labelOr(ctx.t, "vocab.state", newest.state) : "—";
  const status = h("span", { class: "cell-sub guide-gap-status", text: ctx.t("vocab.guide.status", { state }) });
  const row = h("div", { class: "guide-gap-row" }, taken ? null : button(ctx, ctx.t("vocab.propose"), open, "primary"), status);
  return h("li", { class: "guide-gap-entry", attrs: { "data-entry": entry.id } }, entrySummary(ctx, entry), row, holder);
}

function proposalRow(ctx, proposal, onChange) {
  return h("li", { class: "guide-gap-proposal", attrs: { "data-proposal": proposal.id } }, entrySummary(ctx, proposal.entry), proposalStatus(ctx, proposal, { onChange }));
}

// The measures block's catalog part. `gap`: {sessionId, proposals, forms, canDraft, onChange, onRedraft, onPick};
// `forms` is the sheet's map of open forms.
export function measuresGapParts(ctx, block, gap) {
  const { sessionId, onChange } = gap;
  const forms = gap.forms || new Map();
  const proposals = array(gap.proposals);
  const parts = [];
  if (block.gap) {
    const entries = array(block.entries);
    const origin = { guide_session_id: sessionId, draft_id: block.draft || null };
    if (entries.length) {
      const items = entries.map((entry) => draftedEntry(ctx, entry, { origin, proposals, forms, onChange }));
      parts.push(h("p", { class: "guide-block-label", text: ctx.t("vocab.guide.drafted") }), h("ul", { class: "guide-gap-list" }, items));
    }
    const dropped = array(block.entries_dropped).length;
    if (dropped) parts.push(h("p", { class: "block-note guide-block-note", text: ctx.t("vocab.guide.dropped", { n: dropped }) }));
    const holder = formHolder(forms, OWN);
    const own = () => openForm(ctx, holder, { key: OWN, forms, initial: {}, origin: { guide_session_id: sessionId, from_draft: false }, onChange });
    parts.push(button(ctx, ctx.t("vocab.guide.own"), own), holder);
  }
  if (proposals.length) {
    parts.push(h("p", { class: "guide-block-label", text: ctx.t("vocab.guide.proposals") }), h("ul", { class: "guide-gap-list" }, proposals.map((p) => proposalRow(ctx, p, onChange))));
  }
  if (proposals.some(inEffect)) {
    const redraft = gap.canDraft ? button(ctx, ctx.t("vocab.guide.redraft"), gap.onRedraft, "primary") : null;
    parts.push(h("div", { class: "guide-gap-next" }, redraft, button(ctx, ctx.t("vocab.guide.pick"), gap.onPick)));
  }
  return parts;
}
