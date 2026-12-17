// Helpers for showing design rules: the page that lists the rulebook and the review checklists reuse them.
import { h } from "./dom.js";

// Rule id -> rule; an empty map when there is no rulebook.
export function ruleIndex(book) {
  return new Map(((book && book.rules) || []).map((rule) => [rule.id, rule]));
}

export function ruleText(ctx, rule) {
  return ctx.lang === "zh" ? rule.text_zh : rule.text_en;
}

function sourceLine(sources, ref) {
  const source = sources.get(ref.source);
  const parts = [source ? source.citation : ref.source, ref.locator].filter(Boolean);
  return h("small", { class: "rule-source", text: parts.join(", ") });
}

// One rule: its id, its text and a line per source ("citation, locator"). An id the book lacks shows alone.
export function ruleLine(ctx, book, id) {
  const rule = ruleIndex(book).get(id);
  if (!rule) return h("li", { class: "rule" }, h("strong", { text: id }));
  const sources = new Map(((book && book.sources) || []).map((source) => [source.id, source]));
  const lines = (rule.sources || []).map((ref) => sourceLine(sources, ref));
  return h("li", { class: "rule" }, h("strong", { text: rule.id }), " ", ruleText(ctx, rule), lines.map((line) => h("div", {}, line)));
}

// What a reviewer must check by eye in one layer; null when no current rule asks for it.
export function reviewChecklist(ctx, book, layer) {
  const rules = ((book && book.rules) || []).filter((rule) => rule.replaced_by === null && rule.enforcement === "review" && rule.layer === layer);
  if (rules.length === 0) return null;
  return h("div", { class: "rule-checklist" }, h("h3", { text: ctx.t("rulebook.checklist") }), h("ul", { class: "rule-list" }, rules.map((rule) => ruleLine(ctx, book, rule.id))));
}
