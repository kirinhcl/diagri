// The design rulebook: every current rule by layer with its source, and the rules that were replaced.
import { labelOr } from "../i18n.js";
import { h } from "../ui/dom.js";
import { ruleLine } from "../ui/rules.js";
import { note, pageHead, section, techDetails } from "../ui/section.js";

const LAYERS = ["protocol", "run_sheet"];

async function loadBook(ctx) {
  try {
    return await ctx.api.get("/rulebook");
  } catch {
    return null;
  }
}

function currentRule(ctx, book, rule) {
  const label = h("small", { class: "rule-enforcement", text: labelOr(ctx.t, "rulebook.enforcement", rule.enforcement) });
  const checked = techDetails(ctx.t, [[ctx.t("tech.title"), (rule.checked_by || []).join(", ")]]);
  const line = ruleLine(ctx, book, rule.id);
  line.append(...[label, checked].filter(Boolean));
  return line;
}

function layerSection(ctx, book, layer) {
  const rules = book.rules.filter((rule) => rule.layer === layer && rule.replaced_by === null);
  if (rules.length === 0) return null;
  return section(labelOr(ctx.t, "rulebook.layer", layer), h("ul", { class: "rule-list" }, rules.map((rule) => currentRule(ctx, book, rule))));
}

function replacedRules(ctx, book) {
  const rules = book.rules.filter((rule) => rule.replaced_by !== null);
  if (rules.length === 0) return null;
  const items = rules.map((rule) => ruleLine(ctx, book, rule.id));
  return h("details", { class: "tech-details rule-replaced" }, h("summary", { text: ctx.t("rulebook.replaced") }), h("ul", { class: "rule-list" }, items));
}

function body(ctx, book) {
  if (!book) return [note(ctx.t("rulebook.unavailable"))];
  if (!Array.isArray(book.rules) || book.rules.length === 0) return [note(ctx.t("rulebook.empty"))];
  const version = note(ctx.t("rulebook.version", { version: book.version }));
  return [version, ...LAYERS.map((layer) => layerSection(ctx, book, layer)), replacedRules(ctx, book)];
}

export async function render(ctx) {
  const book = await loadBook(ctx);
  const element = h("div", { class: "page rulebook" }, pageHead(ctx.t("nav.rulebook"), ctx.t("rulebook.lead")), body(ctx, book));
  return { element };
}
