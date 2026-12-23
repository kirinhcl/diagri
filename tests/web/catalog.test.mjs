// Every code the server can send has text in both catalogs, and no page turns a server value into a
// catalog key by hand: those go through labelOr, which never shows a key or the raw code.
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import en from "../../src/growbridge/web/workbench/i18n/en.js";
import zh from "../../src/growbridge/web/workbench/i18n/zh.js";
import { labelOr, makeT } from "../../src/growbridge/web/workbench/i18n.js";
import { severityPill, stateGroup, statePill } from "../../src/growbridge/web/workbench/ui/status.js";
import { entryForm } from "../../src/growbridge/web/workbench/pages/catalog-entry.js";
import { installFakeDom } from "./support/render-page.mjs";
import { visibleText } from "./support/leaks.mjs";

const KNOWN = JSON.parse(readFileSync(new URL("./fixtures/known-codes.json", import.meta.url), "utf8"));
const ROOT = fileURLToPath(new URL("../../src/growbridge/web/workbench", import.meta.url));
// Prefixes whose dynamic part is always a constant of the console itself, never a server value.
const KEY_BUILDERS_ALLOWED = new Set(["nav", "stage", "measure", "metric", "env.channel", "env.window", "round.choice", "guide.step"]);
const TEMPLATE_KEY = /\bt\(\s*`([^`$]*)\$\{/g; // t(`prefix.${value}`)
const JOINED_KEY = /\bt\(\s*(["'])([^"']*)\1\s*\+/g; // t("prefix." + value)

function jsFiles(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return jsFiles(path);
    return entry.name.endsWith(".js") ? [path] : [];
  });
}

function keyPrefixes(text) {
  const built = [...text.matchAll(TEMPLATE_KEY)].map((match) => match[1]);
  const joined = [...text.matchAll(JOINED_KEY)].map((match) => match[2]);
  return [...built, ...joined].map((prefix) => prefix.replace(/\.$/, ""));
}

// "file:line prefix" for each catalog key built from a value under a prefix outside the allowed list.
function hiddenKeyBuilders(file) {
  const name = relative(ROOT, file);
  return readFileSync(file, "utf8")
    .split("\n")
    .flatMap((line, index) =>
      keyPrefixes(line)
        .filter((prefix) => !KEY_BUILDERS_ALLOWED.has(prefix))
        .map((prefix) => `${name}:${index + 1} ${prefix || "(no prefix)"}`),
    );
}

test("every console-known code has text in both catalogs", () => {
  const missing = [];
  for (const [prefix, codes] of Object.entries(KNOWN)) {
    if (prefix.startsWith("_")) continue;
    assert.ok(KNOWN._sources[prefix], `known-codes.json says where ${prefix} codes come from`);
    for (const code of codes) {
      for (const [lang, table] of [["en", en], ["zh", zh]]) {
        if (!table[`${prefix}.${code}`]) missing.push(`${lang} ${prefix}.${code}`);
      }
    }
  }
  assert.deepEqual(missing, []);
});

test("no key is defined twice: the catalogs are spread into one table, where the last one would win", () => {
  const dir = join(ROOT, "i18n");
  for (const [lang, table] of [["en", en], ["zh", zh]]) {
    const files = readdirSync(dir).filter((name) => name === `${lang}.js` || name.endsWith(`.${lang}.js`));
    const keys = files.flatMap((name) =>
      [...readFileSync(join(dir, name), "utf8").matchAll(/^ {2}"([^"]+)":/gm)].map((match) => match[1]),
    );
    assert.deepEqual(keys.filter((key, index) => keys.indexOf(key) !== index), [], lang);
    assert.deepEqual(keys.sort(), Object.keys(table).sort(), `every ${lang} catalog is spread into ${lang}.js`);
  }
});

test("labelOr never prints a key", () => {
  const t = makeT("zh");
  assert.equal(labelOr(t, "state", "running"), "运行中");
  assert.equal(labelOr(t, "state", "brand_new_state"), "未知（技术详情）");
  assert.equal(labelOr(t, "state", null), "—");
  assert.equal(labelOr(t, "state", undefined), "—");
  assert.equal(labelOr(t, "state", ""), "—");
  assert.equal(labelOr(t, "safety.op", ">="), "不低于");
  const tEn = makeT("en");
  assert.equal(labelOr(tEn, "alert.kind", "brand_new_kind"), "Unknown (technical details)");
  assert.equal(labelOr(tEn, "severity", "critical"), "Critical");
});

test("texts that later pages are tested against", () => {
  assert.equal(zh["history.event.end_condition_met"], "结束条件已满足");
  assert.equal(zh["alert.kind.audit_finding"], "审计备注");
  assert.equal(zh["diff.field.level"], "档位");
  assert.deepEqual(
    [">", "<", ">=", "<="].map((op) => [zh[`safety.op.${op}`], en[`safety.op.${op}`]]),
    [["高于", "above"], ["低于", "below"], ["不低于", "at or above"], ["不高于", "at or below"]],
  );
});

test("compute phases have labels and colour groups", () => {
  assert.equal(stateGroup("failed"), "onsite");
  assert.equal(stateGroup("cancelled"), "done");
  assert.equal(stateGroup("queued"), "active");
  assert.equal(stateGroup("prepared"), "waiting");
  for (const phase of ["failed", "cancelled", "queued", "prepared"]) {
    assert.notEqual(labelOr(makeT("en"), "state", phase), "Unknown (technical details)", phase);
  }
});

test("a pill for a state or severity the catalog lacks says unknown, not the code", () => {
  const dom = installFakeDom();
  try {
    const t = makeT("zh");
    assert.equal(visibleText(statePill(t, "brand_new_state")), "未知（技术详情）");
    assert.equal(statePill(t, "failed").textContent, "失败");
    assert.equal(visibleText(severityPill(t, "fatal")), "未知（技术详情）");
  } finally {
    dom.restore();
  }
});

test("no page builds a catalog key from a server value without labelOr", () => {
  const files = jsFiles(ROOT).filter((file) => !relative(ROOT, file).startsWith("i18n"));
  assert.ok(files.some((file) => file.includes("pages")), "no console pages found");
  assert.deepEqual(files.flatMap(hiddenKeyBuilders), []);
});

test("the key scan sees both ways of building a key", () => {
  const sample = 'ctx.t(`state.${x}`); t("severity." + y); t(`nav.${page}`); t(`stage.${name}.title`); split(`a.${b}`)';
  assert.deepEqual(keyPrefixes(sample), ["state", "nav", "stage", "severity"]);
});

const walkAll = (node) => [node, ...[...(node.children || [])].flatMap(walkAll)];
const field = (root, name) => walkAll(root).find((el) => el.getAttribute && el.getAttribute("name") === name);
const type = (input, value) => {
  input.value = value;
  input.dispatchEvent(new Event("input"));
  input.dispatchEvent(new Event("change"));
};
const FACTOR = { id: "photoperiod", label_zh: "光周期", label_en: "Photoperiod", quantity: "duration", unit: "h/d", method: "灯每天开的小时数", min: 0, max: 24, applies_channel: "light" };
const settle = async () => {
  for (let i = 0; i < 6; i += 1) await new Promise((resolve) => setImmediate(resolve));
};

test("a factor form asks for the channel and the measure", async () => {
  const dom = installFakeDom();
  try {
    const sent = [];
    const ctx = { t: makeT("zh") };
    const form = entryForm(ctx, { kind: "factor", quantities: ["duration", "level"], initial: FACTOR, onSubmit: async (values) => sent.push(values) });
    for (const name of ["applies_channel", "applies_measure"]) assert.ok(field(form, name), name);
    form.dispatchEvent(new Event("submit", { cancelable: true }));
    await settle();
    assert.deepEqual(sent, [], "the measure is missing, so nothing is sent");
    type(field(form, "applies_measure"), "daily_hours");
    form.dispatchEvent(new Event("submit", { cancelable: true }));
    await settle();
    assert.equal(sent.length, 1);
    assert.equal(sent[0].kind, "factor");
    assert.equal(sent[0].applies_channel, "light");
    assert.equal(sent[0].applies_measure, "daily_hours");
    const options = [...field(form, "applies_channel").children].map((o) => o.value).filter(Boolean);
    assert.deepEqual(options, ["light", "exhaust", "fan"], "the pump cannot be started by a sheet, so it is not offered");
    const manual = entryForm(ctx, { quantities: ["duration"], initial: FACTOR, onSubmit: async () => {} });
    assert.equal(field(manual, "applies_channel"), undefined, "a measurement has no device fields");
  } finally {
    dom.restore();
  }
});

test("a form with no kind given asks for it first, and shows the device fields for a factor only", async () => {
  const dom = installFakeDom();
  try {
    const sent = [];
    const form = entryForm({ t: makeT("en") }, { kind: null, quantities: ["duration"], initial: { ...FACTOR, applies_measure: "daily_hours" }, onSubmit: async (values) => sent.push(values) });
    const kind = field(form, "kind");
    assert.ok(kind, "the kind is asked");
    const rowOf = (name) => {
      let el = field(form, name);
      while (el && el.getAttribute("class") !== "field") el = el.parentNode;
      return el;
    };
    assert.ok(rowOf("applies_channel").hasAttribute("hidden"), "hidden until a factor is chosen");
    form.dispatchEvent(new Event("submit", { cancelable: true }));
    await settle();
    assert.deepEqual(sent, [], "no kind chosen");
    type(kind, "factor");
    assert.ok(!rowOf("applies_channel").hasAttribute("hidden"));
    form.dispatchEvent(new Event("submit", { cancelable: true }));
    await settle();
    assert.equal(sent[0].kind, "factor");
    assert.equal(sent[0].applies_channel, "light");
    for (const name of ["applies_channel", "applies_measure"]) {
      assert.ok(field(form, name).hasAttribute("required"), `${name} is required for a factor`);
      assert.ok(!field(form, name).hasAttribute("disabled"), `${name} is enabled for a factor`);
    }
    assert.match(visibleText(form), /每天小时数|Hours per day/, "the preview names the measure");
    type(kind, "manual");
    for (const name of ["applies_channel", "applies_measure"]) {
      assert.ok(!field(form, name).hasAttribute("required"), `${name} is not required while hidden`);
      assert.ok(field(form, name).hasAttribute("disabled"), `${name} is disabled while hidden`);
    }
    sent.length = 0;
    form.dispatchEvent(new Event("submit", { cancelable: true }));
    await settle();
    assert.equal(sent.length, 1, "a manual proposal goes through");
    assert.equal(sent[0].kind, "manual");
    assert.equal(sent[0].applies_channel, undefined);
    type(kind, "factor");
    assert.ok(field(form, "applies_channel").hasAttribute("required"));
    assert.ok(!field(form, "applies_channel").hasAttribute("disabled"));
  } finally {
    dom.restore();
  }
});
