// What a person needs to check a card the literature role proposed: the quote, the page it came
// from, the archived copy, and the automatic checks. Everything comes from the open web, so it is
// all set as text; the only link is an http(s) address, opened without a referrer or opener.
import { h } from "../ui/dom.js";
import { save } from "../ui/export-button.js";
import { errorBox, showErrors } from "../ui/section.js";

const SAFE_PROTOCOLS = new Set(["http:", "https:"]);
const CHECKS = [
  ["quote_found", "evidence.check.quote_found"],
  ["value_in_quote", "evidence.check.value_in_quote"],
  ["doi_matches", "evidence.check.doi_matches"],
];
const OUTCOMES = { pass: "evidence.check.pass", warn: "evidence.check.warn", na: "evidence.check.na" };

export function safeHref(value) {
  if (typeof value !== "string" || !value) return null;
  try {
    return SAFE_PROTOCOLS.has(new URL(value).protocol) ? value : null;
  } catch {
    return null;
  }
}

export const sourceDownloadPath = (cardId) => `/evidence/${encodeURIComponent(cardId)}/source`;

function sourceLine(ctx, card) {
  const href = safeHref(card.source_url);
  const label = ctx.t("evidence.fact.source");
  if (!card.source_url) return null;
  const target = href
    ? h("a", { class: "text-link", attrs: { href, target: "_blank", rel: "noopener noreferrer" }, text: card.source_url })
    : h("span", { text: card.source_url });
  return h("p", { class: "cell-sub" }, `${label}: `, target);
}

// Through the api, so a refusal (the archived file is gone) is written under the button instead of
// the browser showing nothing.
function downloadLine(ctx, card) {
  if (!card.source_sha256) return null;
  const box = errorBox();
  const button = h("button", { class: ["button", "button-quiet"], attrs: { type: "button" }, text: ctx.t("evidence.fact.download") });
  button.addEventListener("click", async () => {
    box.hidden = true;
    button.disabled = true;
    try {
      const { blob, filename } = await ctx.api.download(sourceDownloadPath(card.id));
      save(blob, filename);
    } catch (error) {
      showErrors(box, error, ctx);
    } finally {
      button.disabled = false;
    }
  });
  return h("div", { class: "cell-sub" }, button, box);
}

const outcome = (value) => (value === null || value === undefined ? "na" : value ? "pass" : "warn");

function checkLines(ctx, check) {
  if (!check) return null;
  const items = CHECKS.map(([name, key]) => h("li", { text: `${ctx.t(key)}: ${ctx.t(OUTCOMES[outcome(check[name])])}` }));
  return h("ul", { class: "cell-sub" }, items);
}

// The block shows nothing for a card that has no quote, source or check (an operator's card).
export function sourceBlock(ctx, card) {
  const accessed = card.accessed_at ? h("p", { class: "cell-sub", text: `${ctx.t("evidence.fact.accessed")}: ${card.accessed_at}` }) : null;
  const quote = card.quote ? h("blockquote", { class: "evidence-quote", attrs: { "aria-label": ctx.t("evidence.fact.quote") } }, h("p", { text: card.quote })) : null;
  return [quote, sourceLine(ctx, card), accessed, downloadLine(ctx, card), checkLines(ctx, card.check)];
}
