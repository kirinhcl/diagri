// What the guide's blocks say about a catalog gap. A measures block with a gap lists the entries the AI drafted
// (each with a button to propose it, the form opening filled in), a button to fill one in by hand, and the
// proposals made from this session with their state; once one is in effect it offers to draft the measures
// again or to choose them yourself. A treatments gap only says that factors have to wait. The proposal itself is
// sent and checked by the server (a drafted entry must be one of this session's drafts).
import { h } from "../ui/dom.js";
import { entryForm, entrySummary, loadQuantities, proposalStatus } from "./catalog-entry.js";
import { errorParts } from "../ui/section.js";

const array = (value) => (Array.isArray(value) ? value : []);
const IN_EFFECT = new Set(["confirmed", "released"]);
const button = (ctx, text, onClick, tone = "quiet") => h("button", { class: ["button", `button-${tone}`], attrs: { type: "button" }, text, on: { click: onClick } });

// A line saying treatment factors have to wait; nothing to press.
export const factorWait = (ctx) => h("p", { class: "block-note warn guide-block-note guide-factor-wait", text: ctx.t("vocab.guide.factorWait") });

// Opens the proposal form in `holder`: the quantities are read now, the entry is sent with where it came from.
async function openForm(ctx, holder, { initial, origin, onChange }) {
  try {
    const quantities = await loadQuantities(ctx);
    const onSubmit = async (values) => {
      await ctx.api.post("/catalog/proposals", { ...values, kind: "manual", ...origin }, { action: ctx.t("vocab.propose") });
      await onChange(ctx.t("vocab.proposed"));
    };
    holder.replaceChildren(entryForm(ctx, { initial, quantities, onSubmit, onCancel: () => holder.replaceChildren() }));
  } catch (error) {
    holder.replaceChildren(...errorParts(ctx, error));
  }
}

function draftedEntry(ctx, entry, { origin, onChange }) {
  const holder = h("div", { class: "guide-gap-form" });
  const open = () => openForm(ctx, holder, { initial: entry, origin: { ...origin, from_draft: true }, onChange });
  return h("li", { class: "guide-gap-entry", attrs: { "data-entry": entry.id } }, entrySummary(ctx, entry), button(ctx, ctx.t("vocab.propose"), open, "primary"), holder);
}

function proposalRow(ctx, proposal, onChange) {
  return h("li", { class: "guide-gap-proposal", attrs: { "data-proposal": proposal.id } }, entrySummary(ctx, proposal.entry), proposalStatus(ctx, proposal, { onChange }));
}

// The measures block's catalog part. `gap`: {sessionId, proposals, canDraft, onChange, onRedraft, onPick}.
export function measuresGapParts(ctx, block, gap) {
  const { sessionId, onChange } = gap;
  const proposals = array(gap.proposals);
  const parts = [];
  if (block.gap) {
    const entries = array(block.entries);
    const origin = { guide_session_id: sessionId, draft_id: block.draft || null };
    if (entries.length) {
      parts.push(h("p", { class: "guide-block-label", text: ctx.t("vocab.guide.drafted") }), h("ul", { class: "guide-gap-list" }, entries.map((entry) => draftedEntry(ctx, entry, { origin, onChange }))));
    }
    const dropped = array(block.entries_dropped).length;
    if (dropped) parts.push(h("p", { class: "block-note guide-block-note", text: ctx.t("vocab.guide.dropped", { n: dropped }) }));
    const holder = h("div", { class: "guide-gap-form" });
    const own = () => openForm(ctx, holder, { initial: {}, origin: { guide_session_id: sessionId, from_draft: false }, onChange });
    parts.push(button(ctx, ctx.t("vocab.guide.own"), own), holder);
  }
  if (proposals.length) {
    parts.push(h("p", { class: "guide-block-label", text: ctx.t("vocab.guide.proposals") }), h("ul", { class: "guide-gap-list" }, proposals.map((p) => proposalRow(ctx, p, onChange))));
  }
  if (proposals.some((p) => IN_EFFECT.has(p.state))) {
    const redraft = gap.canDraft ? button(ctx, ctx.t("vocab.guide.redraft"), gap.onRedraft, "primary") : null;
    parts.push(h("div", { class: "guide-gap-next" }, redraft, button(ctx, ctx.t("vocab.guide.pick"), gap.onPick)));
  }
  return parts;
}
