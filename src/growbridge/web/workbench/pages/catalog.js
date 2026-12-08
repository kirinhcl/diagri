// The variable catalog: the proposals of this deployment (the ones waiting for confirmation first), the form to
// propose an entry without the guide, and the packaged entries, read only. Confirming, rejecting and
// withdrawing are the server's to allow; each proposal shows only the buttons the server says its viewer has.
import { h } from "../ui/dom.js";
import { errorParts, note, pageHead, section, timeText } from "../ui/section.js";
import { entryForm, entrySummary, loadQuantities, noticeAndReload, operatorName, proposalStatus } from "./catalog-entry.js";
import { hrefFor } from "../router.js";

const array = (value) => (Array.isArray(value) ? value : []);
const byPending = (list) => [...list.filter((p) => p.state === "pending"), ...list.filter((p) => p.state !== "pending")];

function proposerLine(ctx, proposal) {
  const parts = [ctx.t("vocab.by", { name: operatorName(proposal.proposed_by) }), proposal.drafted_by ? ctx.t("vocab.byAi") : null, timeText(ctx, proposal.at)];
  return h("p", { class: "cell-sub", text: parts.filter(Boolean).join(" · ") });
}

function sessionLink(ctx, proposal) {
  if (!proposal.guide_session_id) return null;
  const href = hrefFor("guide", { sessionId: proposal.guide_session_id });
  return h("p", {}, h("a", { attrs: { href }, text: ctx.t("catalog.session") }));
}

function proposalView(ctx, proposal) {
  const onChange = noticeAndReload(ctx);
  return h(
    "li",
    { class: "evidence-card catalog-proposal", attrs: { "data-proposal": proposal.id } },
    entrySummary(ctx, proposal.entry),
    proposerLine(ctx, proposal),
    sessionLink(ctx, proposal),
    proposalStatus(ctx, proposal, { onChange }),
  );
}

// The form is opened on request, and reads the quantities then.
function newEntry(ctx) {
  const holder = h("div", { class: "catalog-new-body" });
  const details = h("details", { class: "row-form" }, h("summary", { text: ctx.t("catalog.new") }), holder);
  let opened = false;
  details.addEventListener("toggle", async () => {
    if (!details.open || opened) return;
    opened = true;
    try {
      const quantities = await loadQuantities(ctx);
      const onSubmit = async (values) => {
        await ctx.api.post("/catalog/proposals", { ...values, kind: "manual" }, { action: ctx.t("vocab.propose") });
        await noticeAndReload(ctx)(ctx.t("vocab.proposed"));
      };
      holder.replaceChildren(entryForm(ctx, { quantities, onSubmit }));
    } catch (error) {
      opened = false;
      holder.replaceChildren(...errorParts(ctx, error));
    }
  });
  return details;
}

export async function render(ctx) {
  ctx.setBreadcrumbs([{ label: ctx.t("nav.catalog") }]);
  const data = await ctx.api.get("/catalog");
  const proposals = byPending(array(data && data.proposals));
  const packaged = array(data && data.packaged);
  const list = proposals.length ? h("ul", { class: "evidence-list", attrs: { "aria-label": ctx.t("catalog.proposals") } }, proposals.map((p) => proposalView(ctx, p))) : note(ctx.t("catalog.empty"));
  const rows = h("ul", { class: "evidence-list", attrs: { "aria-label": ctx.t("catalog.packaged") } }, packaged.map((entry) => h("li", { class: "evidence-card" }, entrySummary(ctx, entry))));
  const element = h("div", { class: "page" }, pageHead(ctx.t("catalog.title"), ctx.t("catalog.lead")), section(ctx.t("catalog.proposals"), list, newEntry(ctx)), section(ctx.t("catalog.packaged"), rows));
  return { element };
}
