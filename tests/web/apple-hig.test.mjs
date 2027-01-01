// Apple HIG upgrade tests:
// 1. Mathematical WCAG AA (>= 4.5:1) contrast verification across Light, Dark, and Increased Contrast
// 2. Two-layer Liquid Glass vs opaque content discipline & reduced-motion / reduced-transparency rules
// 3. System / Light / Dark toolbar theme switcher with localStorage persistence & narrow-screen tab bar
// 4. Left-rail direct Chamber Claim / Release flow with instant three-column refresh & zero leaks
// 5. Right-column Apple Segmented Controls (TeamSpec / Harness / L0-L1-L2), focus protection & high-risk distinction
// 6. Service Worker static-shell precache coverage & zero /wb/ API caching
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test, { afterEach } from "node:test";
import vm from "node:vm";

import { ApiError } from "../../src/growbridge/web/workbench/api.js";
import { shell } from "../../src/growbridge/web/workbench/ui/layout.js";
import { THEME_KEY, applyTheme, initTheme, readTheme } from "../../src/growbridge/web/workbench/ui/theme.js";
import { answerNextDialog, assertNoPendingDialogAnswers, openDialogs, resetDialogs } from "./support/dialogs.mjs";
import { assertNoLeaks, exemptStrings, visibleText } from "./support/leaks.mjs";
import { FIXTURES, installFakeDom, renderPage, testCtx } from "./support/render-page.mjs";

const PROJECT = FIXTURES["project.json"];
const findAll = (node, pred) => [
  ...(pred(node) ? [node] : []),
  ...[...(node.children || [])].flatMap((child) => findAll(child, pred)),
];
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

// --- Contrast math helpers (WCAG 2.1 relative luminance & alpha compositing) ----------------------

function parseCssVars(block) {
  const vars = {};
  for (const m of block.matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g)) {
    vars[m[1]] = m[2].trim();
  }
  return vars;
}

function parseColor(raw) {
  const str = String(raw || "").trim();
  if (str.startsWith("#")) {
    const hex = str.slice(1);
    const full = hex.length === 3 ? hex.replace(/./g, (c) => c + c) : hex;
    return {
      r: parseInt(full.slice(0, 2), 16),
      g: parseInt(full.slice(2, 4), 16),
      b: parseInt(full.slice(4, 6), 16),
      a: 1,
    };
  }
  const match = str.match(/rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)/);
  if (!match) throw new Error(`Unsupported CSS color: ${str}`);
  return { r: +match[1], g: +match[2], b: +match[3], a: match[4] === undefined ? 1 : +match[4] };
}

function composite(fg, bg) {
  const a = fg.a;
  return {
    r: fg.r * a + bg.r * (1 - a),
    g: fg.g * a + bg.g * (1 - a),
    b: fg.b * a + bg.b * (1 - a),
    a: 1,
  };
}

function luminance(c) {
  const chan = (v) => {
    const s = v / 255;
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * chan(c.r) + 0.7152 * chan(c.g) + 0.0722 * chan(c.b);
}

function contrastRatio(fg, bg) {
  const l1 = luminance(fg);
  const l2 = luminance(bg);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

function parseTokenRules(css) {
  const clean = css.replace(/\/\*[\s\S]*?\*\//g, "");
  const rules = [];
  let i = 0;
  let order = 0;
  const readBlock = () => {
    const start = i;
    let depth = 1;
    while (i < clean.length && depth > 0) {
      if (clean[i] === "{") depth += 1;
      else if (clean[i] === "}") depth -= 1;
      i += 1;
    }
    return clean.slice(start, i - 1);
  };
  const pushRule = (media, selectorText, body) => {
    const vars = parseCssVars(body);
    for (const sel of selectorText.split(",").map((s) => s.trim()).filter(Boolean)) {
      rules.push({ media, selector: sel, vars, order: order++ });
    }
  };
  while (i < clean.length) {
    while (i < clean.length && /\s/.test(clean[i])) i += 1;
    if (i >= clean.length) break;
    const brace = clean.indexOf("{", i);
    if (brace < 0) break;
    const header = clean.slice(i, brace).trim();
    i = brace + 1;
    const block = readBlock();
    if (header.startsWith("@media")) {
      const media = header.slice("@media".length).trim();
      let j = 0;
      while (j < block.length) {
        const innerBrace = block.indexOf("{", j);
        if (innerBrace < 0) break;
        const innerEnd = block.indexOf("}", innerBrace);
        pushRule(media, block.slice(j, innerBrace).trim(), block.slice(innerBrace + 1, innerEnd));
        j = innerEnd + 1;
      }
    } else {
      pushRule(null, header, block);
    }
  }
  return rules;
}

function mediaMatches(media, env) {
  if (!media) return true;
  return media.split(/\band\b/i).every((clause) => {
    const c = clause.trim();
    if (c === "(prefers-color-scheme: dark)") return env.osScheme === "dark";
    if (c === "(prefers-color-scheme: light)") return env.osScheme === "light";
    if (c === "(prefers-contrast: more)") return env.contrast === "more";
    if (c === "(prefers-reduced-transparency: reduce)") return Boolean(env.reducedTransparency);
    if (c === "(max-width: 899px)") return Boolean(env.narrow);
    throw new Error(`Unhandled @media clause: ${c}`);
  });
}

function matchSelector(selector, dataTheme) {
  if (selector === ":root") return 1;
  if (selector === ':root[data-theme="light"]') return dataTheme === "light" ? 2 : 0;
  if (selector === ':root[data-theme="dark"]') return dataTheme === "dark" ? 2 : 0;
  if (selector === ':root:not([data-theme="light"])') return dataTheme !== "light" ? 2 : 0;
  if (selector === ':root:not([data-theme="dark"])') return dataTheme !== "dark" ? 2 : 0;
  throw new Error(`Unhandled selector in apple-tokens.css: ${selector}`);
}

function computeTokens(rules, env) {
  const matched = [];
  for (const rule of rules) {
    if (!mediaMatches(rule.media, env)) continue;
    const spec = matchSelector(rule.selector, env.dataTheme);
    if (spec > 0) matched.push({ ...rule, spec });
  }
  matched.sort((a, b) => a.spec - b.spec || a.order - b.order);
  const resolved = {};
  for (const rule of matched) Object.assign(resolved, rule.vars);
  return resolved;
}

function resolveColor(vars, token) {
  let value = vars[token];
  const seen = new Set();
  while (value && value.startsWith("var(")) {
    const inner = value.slice(4, -1).trim();
    assert.ok(!seen.has(inner), `Cyclic CSS var: ${inner}`);
    seen.add(inner);
    value = vars[inner];
  }
  assert.ok(value, `Missing CSS token: ${token}`);
  return parseColor(value);
}

// --- 1. Apple HIG tokens, real CSS cascade, contrast >= 4.5:1, and material discipline ------------

test("all foreground/background text pairs across every real CSS cascade mode meet WCAG AA (>= 4.5:1)", () => {
  const tokensCss = readFileSync(new URL("../../src/growbridge/web/workbench/apple-tokens.css", import.meta.url), "utf8");

  // Required Apple HIG semantic variables & system font stack
  for (const required of [
    "--label:",
    "--secondary-label:",
    "--tertiary-label:",
    "--bg-grouped:",
    "--bg-elevated:",
    "--separator:",
    "--glass-bg:",
    "--glass-border:",
    "--glass-highlight:",
    "-apple-system",
    "SF Pro Text",
    "prefers-color-scheme: dark",
    "prefers-contrast: more",
    "prefers-reduced-transparency: reduce",
    "max-width: 899px",
  ]) {
    assert.ok(tokensCss.includes(required), `apple-tokens.css must include ${required}`);
  }

  const rules = parseTokenRules(tokensCss);
  const envs = [];
  for (const osScheme of ["light", "dark"]) {
    for (const dataTheme of [null, "light", "dark"]) {
      for (const contrast of ["normal", "more"]) {
        envs.push({ osScheme, dataTheme, contrast, reducedTransparency: false });
      }
    }
  }

  for (const env of envs) {
    const modeName = `os=${env.osScheme} theme=${env.dataTheme || "system"} contrast=${env.contrast}`;
    const vars = computeTokens(rules, env);
    const effectiveDark = env.dataTheme === "dark" || (env.dataTheme === null && env.osScheme === "dark");

    // Guard H1: Dark High Contrast (System or explicit) must never inherit Light HC #ececf2 --bg-grouped
    if (effectiveDark) {
      assert.equal(vars["--bg-grouped"], "#000000", `[${modeName}] --bg-grouped must remain #000000 in dark mode`);
    }

    const bgGrouped = resolveColor(vars, "--bg-grouped");
    const bgCell = resolveColor(vars, "--bg-cell");
    const bgSub = resolveColor(vars, "--bg-sub");
    const bgElev = resolveColor(vars, "--bg-elevated");
    const pale = resolveColor(vars, "--pale");
    const inboxEmptyBg = {
      r: pale.r * 0.4 + bgCell.r * 0.6,
      g: pale.g * 0.4 + bgCell.g * 0.6,
      b: pale.b * 0.4 + bgCell.b * 0.6,
      a: 1,
    };
    const fillOnCell = composite(resolveColor(vars, "--fill-2"), bgCell);
    const fillOnGrouped = composite(resolveColor(vars, "--fill-2"), bgGrouped);
    const segSel = resolveColor(vars, "--segment-selected");
    const segTrackOnCell = composite(resolveColor(vars, "--segment-track"), bgCell);
    const white = resolveColor(vars, "--on-accent");

    const pairs = [
      ["--label on --bg-cell", resolveColor(vars, "--label"), bgCell],
      ["--label on --bg-grouped", resolveColor(vars, "--label"), bgGrouped],
      ["--label on --bg-sub", resolveColor(vars, "--label"), bgSub],
      ["--label on --bg-elevated", resolveColor(vars, "--label"), bgElev],
      ["--label on --segment-selected", resolveColor(vars, "--label"), segSel],
      ["--label on --segment-track", resolveColor(vars, "--label"), segTrackOnCell],
      ["--secondary-label on --bg-cell", resolveColor(vars, "--secondary-label"), bgCell],
      ["--secondary-label on --bg-grouped", resolveColor(vars, "--secondary-label"), bgGrouped],
      ["--secondary-label on --bg-sub", resolveColor(vars, "--secondary-label"), bgSub],
      ["--tertiary-label on --bg-cell", resolveColor(vars, "--tertiary-label"), bgCell],
      ["--tertiary-label on --bg-grouped", resolveColor(vars, "--tertiary-label"), bgGrouped],
      ["--tertiary-label on --bg-sub", resolveColor(vars, "--tertiary-label"), bgSub],
      ["--placeholder on --fill-2/cell", resolveColor(vars, "--placeholder"), fillOnCell],
      ["--placeholder on --fill-2/grouped", resolveColor(vars, "--placeholder"), fillOnGrouped],
      ["white on --accent-fill", white, resolveColor(vars, "--accent-fill")],
      ["white on --accent-fill-hover", white, resolveColor(vars, "--accent-fill-hover")],
      ["--accent-text on --bg-cell", resolveColor(vars, "--accent-text"), bgCell],
      ["--accent-text on --bg-grouped", resolveColor(vars, "--accent-text"), bgGrouped],
      ["--accent-text on --accent-tint", resolveColor(vars, "--accent-text"), resolveColor(vars, "--accent-tint")],
      ["--green-dark on --bg-cell", resolveColor(vars, "--green-dark"), bgCell],
      ["--green-dark on --bg-grouped", resolveColor(vars, "--green-dark"), bgGrouped],
      ["--green-dark on --bg-sub", resolveColor(vars, "--green-dark"), bgSub],
      ["--green-dark on --pale", resolveColor(vars, "--green-dark"), pale],
      ["--green-dark on .inbox-empty mix", resolveColor(vars, "--green-dark"), inboxEmptyBg],
      ["white on --blue-fill", white, resolveColor(vars, "--blue-fill")],
      ["--blue-text on --bg-cell", resolveColor(vars, "--blue-text"), bgCell],
      ["--blue-text on --blue-tint", resolveColor(vars, "--blue-text"), resolveColor(vars, "--blue-tint")],
      ["white on --red-fill", white, resolveColor(vars, "--red-fill")],
      ["white on --red-fill-hover", white, resolveColor(vars, "--red-fill-hover")],
      ["--red-text on --bg-cell", resolveColor(vars, "--red-text"), bgCell],
      ["--red-text on --red-tint", resolveColor(vars, "--red-text"), resolveColor(vars, "--red-tint")],
      ["white on --orange-fill", white, resolveColor(vars, "--orange-fill")],
      ["--orange-text on --bg-cell", resolveColor(vars, "--orange-text"), bgCell],
      ["--orange-text on --orange-tint", resolveColor(vars, "--orange-text"), resolveColor(vars, "--orange-tint")],
      ["--notice-fg on --notice-bg", resolveColor(vars, "--notice-fg"), resolveColor(vars, "--notice-bg")],
    ];

    for (const [label, fgRaw, bg] of pairs) {
      const ratio = contrastRatio(composite(fgRaw, bg), bg);
      assert.ok(ratio >= 4.5, `[${modeName}] ${label} contrast ${ratio.toFixed(2)}:1 is below 4.5:1`);
    }

    // Guard Low #1: reduced transparency token fallback wins across all theme/contrast modes
    const rtVars = computeTokens(rules, { ...env, reducedTransparency: true });
    assert.deepEqual(
      resolveColor(rtVars, "--glass-bg"),
      resolveColor(rtVars, "--bg-elevated"),
      `[${modeName}] prefers-reduced-transparency must resolve --glass-bg to --bg-elevated`,
    );
  }
});

test("Liquid Glass discipline, narrow-screen 44px touch targets, and workbench.html color-scheme", () => {
  const wbCss = readFileSync(new URL("../../src/growbridge/web/workbench/workbench.css", import.meta.url), "utf8");
  const pagesCss = readFileSync(new URL("../../src/growbridge/web/workbench/pages.css", import.meta.url), "utf8");
  const wbHtml = readFileSync(new URL("../../src/growbridge/web/workbench.html", import.meta.url), "utf8");

  assert.match(wbCss, /@import url\("\.\/apple-tokens\.css"\);/);
  assert.match(wbCss, /backdrop-filter:\s*blur\(24px\)\s*saturate\(180%\)/);
  assert.match(wbCss, /@media\s*\(prefers-reduced-motion:\s*reduce\)/);
  assert.match(wbCss, /@media\s*\(prefers-reduced-transparency:\s*reduce\)/);
  assert.match(wbCss, /\.wb-tabbar\b/);
  // No backdrop-filter on content layer stylesheets (telemetry, phenotype, bot feed, audit tables)
  assert.doesNotMatch(pagesCss, /backdrop-filter/);
  // Zero external CDN links in stylesheets
  assert.doesNotMatch(wbCss + pagesCss, /https?:\/\//i);
  // Guard M2: narrow-screen (< 900px) 44px touch targets without clipped ::before hack
  assert.doesNotMatch(wbCss, /\.apple-segment-btn::before/);
  const wbNarrow = wbCss.slice(wbCss.indexOf("@media (max-width: 899px)"));
  assert.match(wbNarrow, /\.apple-segment-btn\s*\{[^}]*min-height:\s*44px/);
  assert.match(wbNarrow, /\.wb-nav-more-summary\s*\{[^}]*min-height:\s*44px/);
  const pagesNarrow = pagesCss.slice(pagesCss.indexOf("@media (max-width: 899px)"));
  assert.match(pagesNarrow, /\.ws-tab\s*\{[^}]*min-height:\s*44px/);
  // Guard Low #2: workbench.html advertises light dark color-scheme before JS runs
  assert.match(wbHtml, /<meta\s+name="color-scheme"\s+content="light dark"\s*\/>/);
});

// --- 2. Toolbar theme switcher (System / Light / Dark) & narrow-screen floating tab bar -----------

test("toolbar renders System / Light / Dark theme switcher with localStorage persistence and tabbar active sync", () => {
  const dom = installFakeDom();
  try {
    assert.equal(initTheme(), "system");
    assert.equal(document.documentElement.getAttribute("data-theme"), null);

    for (const lang of ["zh", "en"]) {
      const ctx = testCtx({ lang });
      const frame = shell(ctx);
      assertNoLeaks(frame.root);

      const themeBtns = findAll(frame.root, (n) => n.getAttribute && n.getAttribute("data-theme-choice"));
      assert.deepEqual(
        themeBtns.map((b) => b.getAttribute("data-theme-choice")),
        ["system", "light", "dark"],
      );
      if (lang === "zh") {
        assert.deepEqual(
          themeBtns.map((b) => b.textContent),
          ["系统", "浅色", "深色"],
        );
      } else {
        assert.deepEqual(
          themeBtns.map((b) => b.textContent),
          ["System", "Light", "Dark"],
        );
      }

      // Click Dark -> persists in localStorage and sets data-theme="dark"
      themeBtns[2].dispatchEvent(new Event("click"));
      assert.equal(localStorage.getItem(THEME_KEY), "dark");
      assert.equal(readTheme(), "dark");
      assert.equal(document.documentElement.getAttribute("data-theme"), "dark");
      assert.equal(themeBtns[2].getAttribute("aria-pressed"), "true");
      assert.equal(themeBtns[0].getAttribute("aria-pressed"), "false");

      // Click Light -> persists and sets data-theme="light"
      themeBtns[1].dispatchEvent(new Event("click"));
      assert.equal(localStorage.getItem(THEME_KEY), "light");
      assert.equal(document.documentElement.getAttribute("data-theme"), "light");
      assert.equal(themeBtns[1].getAttribute("aria-pressed"), "true");

      // Click System -> clears data-theme attribute for OS prefers-color-scheme
      themeBtns[0].dispatchEvent(new Event("click"));
      assert.equal(localStorage.getItem(THEME_KEY), "system");
      assert.equal(document.documentElement.getAttribute("data-theme"), null);

      // Verify narrow-screen floating tab bar has 4 core tabs with #/workspace first and tracks active page
      const tabbar = findAll(frame.root, (n) => (n.getAttribute?.("class") || "").includes("wb-tabbar"))[0];
      assert.ok(tabbar, "narrow-screen floating tab bar must exist");
      const tabLinks = findAll(tabbar, (n) => n.localName === "a");
      assert.deepEqual(
        tabLinks.map((a) => a.getAttribute("href")),
        ["#/workspace", "#/environment", "#/projects", "#/"],
      );
      const brandLink = findAll(frame.root, (n) => n.localName === "a" && (n.getAttribute?.("class") || "").includes("wb-brand"))[0];
      assert.equal(brandLink.getAttribute("href"), "#/workspace");
      frame.setActive("workspace");
      const activeTabs = findAll(tabbar, (n) => n.getAttribute?.("aria-current") === "page");
      assert.equal(activeTabs.length, 1);
      assert.equal(activeTabs[0].getAttribute("href"), "#/workspace");
    }

    // Reload simulation restores stored theme
    applyTheme("dark");
    localStorage.setItem(THEME_KEY, "dark");
    assert.equal(initTheme(), "dark");
    assert.equal(document.documentElement.getAttribute("data-theme"), "dark");
  } finally {
    dom.restore();
  }
});

// --- 3. Left-rail direct Chamber Claim & Release + instant 3-column linkage -----------------------

afterEach(() => {
  try {
    assertNoPendingDialogAnswers();
  } finally {
    resetDialogs();
  }
});

function makeWorkspaceFixtures({ greenhouses, chambers, canSwitch = true } = {}) {
  return {
    "greenhouses.json": {
      greenhouses: greenhouses || [
        { id: "gh-01", name: "Greenhouse 1", state: "mine", locked_at: 1794821000.0, controlled: true },
        { id: "gh-02", name: "Greenhouse 2", state: "taken", locked_at: null, controlled: false },
        { id: "gh-03", name: "Greenhouse 3", state: "free", locked_at: null, controlled: true },
      ],
    },
    "agents.json": {
      project_id: PROJECT.project_id,
      project_name: "dev light stage",
      team_spec: "classic-5",
      harness: { name: "builtin", mode: "single_queue", autonomy_enabled: true, autonomy_switch_on: true, autonomy_level: "L2", switchable: canSwitch },
      budget: { calls_left: 15, cost_left: 4.0, used_calls: 5, used_cost: 1.0, max_calls: 20, max_cost: 5.0 },
      chambers: chambers || [
        {
          device_id: "SIM-01", greenhouse_id: "gh-01", name: "Greenhouse 1", controlled: true,
          stage_id: FIXTURES["stage.json"].stage_id, stage_state: "running", control_mode: "stage",
          taken_over: false, has_agent_write_right: true,
          latest: { timestamp: 1796594600, age_seconds: 12, sensors: { temperature_c: 22.8, humidity_percent: 61, vpd_kpa: 1.08, ppfd_umol_m2_s: 340 } },
        },
      ],
      agents: [
        {
          role: "orchestrator", is_lead: true, enabled: true, state: "working", queue_position: null,
          current_task: { task_id: "task_1", question: "Coordinate stage 1", state: "in_progress", started_at: 1796594500, deadline: null },
          started_at: 1796594500, budget_used: { used_calls: 5, used_cost: 1.0, max_calls: 20, max_cost: 5.0 },
          chambers: ["SIM-01"], has_agent_write_right: false, holds_chamber_right: false, recent_actions: [],
          pending: { out_of_scope_actions: 0, protocol_deviations: 0, questions: 0, attention_tasks: 0, review_tasks: 0, total: 0 },
          task_counts: { in_progress: 1, waiting: 0, done: 0, needs_attention: 0, needs_review: 0 }, last_activity_at: 1796594580,
        },
      ],
      generated_at: 1796594615,
    },
    "model-actions.json": {
      project_id: PROJECT.project_id, unreviewed_out_of_scope_count: 0, max_unreviewed_out_of_scope: 8,
      out_of_scope_paused: false, undo_window_seconds: 1800, actions: [], deviations: [],
      chambers: [{ device_id: "SIM-01", taken_over: false, active_agent_rights: [1], has_driver: true, simulated: true, can_takeover: true }],
      now: 1796594800,
    },
    "harness.json": {
      project_id: PROJECT.project_id,
      current: { team_spec: "classic-5", team_spec_hash: "abc", harness: "builtin", mode: "single_queue", authority_level: "L2", autonomy_enabled: true, autonomy_switch_on: true },
      can_switch: canSwitch,
      available_team_specs: [{ name: "classic-5" }, { name: "research-8" }, { name: "steward-per-chamber" }],
      available_harnesses: [{ name: "builtin" }, { name: "scripted" }, { name: "claude-agent-sdk" }],
      available_authority_levels: ["L0", "L1", "L2"],
    },
  };
}

test("left rail displays Mine / Available / In-use chambers and claims & releases in-place with 3-column refresh", async () => {
  const liveGreenhouses = [
    { id: "gh-01", name: "Greenhouse 1", state: "mine", locked_at: 1794821000.0, controlled: true },
    { id: "gh-02", name: "Greenhouse 2", state: "taken", locked_at: null, controlled: false },
    { id: "gh-03", name: "Greenhouse 3", state: "free", locked_at: null, controlled: true },
  ];
  const baseFixtures = makeWorkspaceFixtures({ greenhouses: liveGreenhouses });
  const liveAgents = structuredClone(baseFixtures["agents.json"]);

  const answers = {
    "GET /greenhouses": () => ({ greenhouses: structuredClone(liveGreenhouses) }),
    [`GET /projects/${PROJECT.project_id}/agents`]: () => structuredClone(liveAgents),
    "GET /environment": () => ({
      device_id: "SIM-03",
      latest: { timestamp: 1796594620, age_seconds: 5, sensors: { temperature_c: 24.5, humidity_percent: 57 } },
    }),
    "/greenhouses/lock": (body) => {
      for (const id of body.greenhouse_ids) {
        const row = liveGreenhouses.find((g) => g.id === id);
        if (row) row.state = "mine";
        if (id === "gh-03") {
          liveAgents.chambers.push({
            device_id: "SIM-03",
            greenhouse_id: "gh-03",
            name: "Greenhouse 3",
            controlled: true,
            stage_id: null,
            stage_state: null,
            control_mode: "idle",
            taken_over: false,
            has_agent_write_right: false,
            latest: { timestamp: 1796594620, age_seconds: 5, sensors: { temperature_c: 24.5, humidity_percent: 57 } },
          });
        }
      }
      return { locked: body.greenhouse_ids };
    },
    "/greenhouses/gh-01/release": () => {
      const row = liveGreenhouses.find((g) => g.id === "gh-01");
      if (row) row.state = "free";
      liveAgents.chambers = liveAgents.chambers.filter((c) => c.greenhouse_id !== "gh-01");
      return { released: "gh-01" };
    },
  };

  const { element, ctx, cleanup } = await renderPage("workspace", {}, { lang: "en", fixtures: baseFixtures, answers });
  try {
    assertNoLeaks(element, exemptStrings("workspace", { ...FIXTURES, ...baseFixtures }));

    // Verify all 3 ownership states render clearly
    const text = visibleText(element);
    assert.match(text, /Mine/);
    assert.match(text, /Available/);
    assert.match(text, /In use/);

    // Taken chamber (gh-02) is greyed-out read-only and has NO clickable button
    const takenItems = findAll(element, (n) => n.getAttribute?.("data-chamber-state") === "taken");
    assert.equal(takenItems.length, 1);
    assert.equal(takenItems[0].getAttribute("aria-disabled"), "true");
    assert.equal(findAll(takenItems[0], (n) => n.localName === "button").length, 0);

    // Claim gh-03 directly in the left rail
    const claimBtn = findAll(element, (n) => n.getAttribute?.("data-claim-greenhouse") === "gh-03")[0];
    assert.ok(claimBtn, "Free chamber must expose one-click Claim button");
    claimBtn.dispatchEvent(new Event("click"));
    await flush();
    await flush();

    assert.ok(
      ctx.api.calls.some((c) => c.method === "POST" && c.path === "/greenhouses/lock" && c.body.greenhouse_ids[0] === "gh-03"),
      "Claim must POST /greenhouses/lock with [gh-03]",
    );
    // Newly claimed chamber appears as Mine with Release button and is selected in center pane
    assert.equal(findAll(element, (n) => n.getAttribute?.("data-claim-greenhouse") === "gh-03").length, 0);
    assert.equal(findAll(element, (n) => n.getAttribute?.("data-release-greenhouse") === "gh-03").length, 1);
    assert.match(visibleText(element), /24\.5 °C/, "Center pane should immediately display newly claimed chamber telemetry");

    // Select gh-01 then release it -> confirmation dialog with tick required -> POST release -> falls back cleanly
    const gh1Card = findAll(element, (n) => n.localName === "button" && (n.getAttribute("class") || "").includes("ws-chamber-card") && visibleText(n).includes("Greenhouse 1"))[0];
    gh1Card.dispatchEvent(new Event("click"));
    await flush();

    const releaseBtn = findAll(element, (n) => n.getAttribute?.("data-release-greenhouse") === "gh-01")[0];
    assert.ok(releaseBtn, "Mine chamber must expose Release button");
    releaseBtn.dispatchEvent(new Event("click"));
    await flush();

    const [dialog] = openDialogs();
    assert.ok(dialog, "Release must open safety confirmation dialog");
    assertNoLeaks(dialog);
    const tick = findAll(dialog, (n) => n.getAttribute?.("type") === "checkbox")[0];
    tick.checked = true;
    tick.dispatchEvent(new Event("change"));
    answerNextDialog(true);
    await flush();
    await flush();

    assert.ok(
      ctx.api.calls.some((c) => c.method === "POST" && c.path === "/greenhouses/gh-01/release" && c.body.plants_removed === true),
      "Release must POST /greenhouses/gh-01/release with plants_removed: true",
    );
    // gh-01 is now Available/Free in the left rail again
    assert.equal(findAll(element, (n) => n.getAttribute?.("data-claim-greenhouse") === "gh-01").length, 1);
  } finally {
    if (typeof cleanup === "function") cleanup();
  }
});

test("left rail chamber claim handles 409 lock_taken cleanly in zh and refreshes contested chamber state", async () => {
  const liveGreenhouses = [
    { id: "gh-01", name: "Greenhouse 1", state: "mine", locked_at: 1794821000.0, controlled: true },
    { id: "gh-02", name: "Greenhouse 2", state: "taken", locked_at: null, controlled: false },
    { id: "gh-03", name: "Greenhouse 3", state: "free", locked_at: null, controlled: true },
  ];
  const baseFixtures = makeWorkspaceFixtures({ greenhouses: liveGreenhouses });
  const answers = {
    "GET /greenhouses": () => ({ greenhouses: structuredClone(liveGreenhouses) }),
    "/greenhouses/lock": () => {
      liveGreenhouses[2].state = "taken";
      throw new ApiError(409, "lock_taken", "already locked: gh-03");
    },
  };
  const { element, cleanup } = await renderPage("workspace", {}, { lang: "zh", fixtures: baseFixtures, answers });
  try {
    assertNoLeaks(element, exemptStrings("workspace", { ...FIXTURES, ...baseFixtures }));
    const text = visibleText(element);
    assert.match(text, /我的箱子/);
    assert.match(text, /空闲可用/);
    assert.match(text, /他人使用中/);

    const claimBtn = findAll(element, (n) => n.getAttribute?.("data-claim-greenhouse") === "gh-03")[0];
    claimBtn.dispatchEvent(new Event("click"));
    await flush();
    await flush();
    assert.match(visibleText(element), /刚被其他操作员认领/);
    assert.equal(findAll(element, (n) => n.getAttribute?.("data-claim-greenhouse") === "gh-03").length, 0);
    assert.equal(findAll(element, (n) => n.getAttribute?.("data-chamber-state") === "taken").length, 2);
  } finally {
    if (typeof cleanup === "function") cleanup();
  }
});

test("admin chamber picker classifies project chambers by ownership state (mine/free/taken) with claim and holder info", async () => {
  const adminMe = { ...FIXTURES["me.json"], multi_user: true, role: "admin" };
  const adminGreenhouses = [
    { id: "gh-01", name: "Greenhouse 1", state: "mine", locked_at: 1794821000.0, controlled: true },
    { id: "gh-02", name: "Greenhouse 2", state: "taken", locked_at: 1794821050.0, holder: "alice", controlled: true },
    { id: "gh-03", name: "Greenhouse 3", state: "free", locked_at: null, controlled: true },
  ];
  const adminChambers = [
    { device_id: "SIM-02", greenhouse_id: "gh-02", name: "Greenhouse 2", controlled: true, control_mode: "stage", latest: { sensors: { temperature_c: 21.2 } } },
    { device_id: "SIM-03", greenhouse_id: "gh-03", name: "Greenhouse 3", controlled: true, control_mode: "idle", latest: { sensors: { temperature_c: 20.1 } } },
    { device_id: "SIM-01", greenhouse_id: "gh-01", name: "Greenhouse 1", controlled: true, control_mode: "stage", latest: { sensors: { temperature_c: 22.8 } } },
  ];
  const baseFixtures = {
    "me.json": adminMe,
    ...makeWorkspaceFixtures({ greenhouses: adminGreenhouses, chambers: adminChambers }),
  };
  const { element, cleanup } = await renderPage("workspace", {}, { lang: "en", fixtures: baseFixtures });
  try {
    const items = findAll(element, (n) => n.getAttribute?.("data-chamber-state"));
    assert.deepEqual(
      items.map((n) => n.getAttribute("data-chamber-state")),
      ["mine", "free", "taken"],
    );
    assert.equal(findAll(element, (n) => n.getAttribute?.("data-release-greenhouse") === "gh-01").length, 1);
    assert.equal(findAll(element, (n) => n.getAttribute?.("data-claim-greenhouse") === "gh-03").length, 1);
    assert.match(visibleText(items[2]), /In use/);
    assert.match(visibleText(items[2]), /Held by alice/);
  } finally {
    if (typeof cleanup === "function") cleanup();
  }
});

test("claimChamber waits for in-flight scheduleRefresh and queued dirty round before selecting claimed chamber", async () => {
  const liveGreenhouses = [
    { id: "gh-01", name: "Greenhouse 1", state: "mine", locked_at: 1794821000.0, controlled: true },
    { id: "gh-03", name: "Greenhouse 3", state: "free", locked_at: null, controlled: true },
  ];
  const baseFixtures = makeWorkspaceFixtures({ greenhouses: liveGreenhouses });
  const liveAgents = structuredClone(baseFixtures["agents.json"]);
  let agentsGetCount = 0;
  let releaseFirstRefresh = null;

  const answers = {
    "GET /greenhouses": () => ({ greenhouses: structuredClone(liveGreenhouses) }),
    [`GET /projects/${PROJECT.project_id}/agents`]: () => {
      agentsGetCount += 1;
      if (agentsGetCount === 2) {
        const snapshot = structuredClone(liveAgents);
        return new Promise((resolve) => {
          releaseFirstRefresh = () => resolve(snapshot);
        });
      }
      return structuredClone(liveAgents);
    },
    "GET /environment": () => ({
      device_id: "SIM-03",
      latest: { timestamp: 1796594620, age_seconds: 5, sensors: { temperature_c: 24.5, humidity_percent: 57 } },
    }),
    "/greenhouses/lock": () => {
      liveGreenhouses[1].state = "mine";
      liveAgents.chambers.push({
        device_id: "SIM-03",
        greenhouse_id: "gh-03",
        name: "Greenhouse 3",
        controlled: true,
        control_mode: "idle",
        latest: { timestamp: 1796594620, age_seconds: 5, sensors: { temperature_c: 24.5, humidity_percent: 57 } },
      });
      return { locked: ["gh-03"] };
    },
  };

  const { element, refresh, cleanup } = await renderPage("workspace", {}, { lang: "en", fixtures: baseFixtures, answers });
  try {
    // Start an in-flight SSE refresh holding stale pre-claim data
    const inflight = refresh();
    await flush();
    assert.ok(releaseFirstRefresh, "In-flight refresh must be waiting on agents GET");

    // Claim gh-03 while refresh is already in flight
    const claimBtn = findAll(element, (n) => n.getAttribute?.("data-claim-greenhouse") === "gh-03")[0];
    claimBtn.dispatchEvent(new Event("click"));
    await flush();

    // Release the stale in-flight refresh -> queued dirty pass fetches post-claim SIM-03
    releaseFirstRefresh();
    await inflight;
    await flush();
    await flush();

    assert.ok(agentsGetCount >= 3, "Queued dirty refresh round must run after in-flight refresh completes");
    assert.equal(findAll(element, (n) => n.getAttribute?.("data-release-greenhouse") === "gh-03").length, 1);
    assert.match(visibleText(element), /24\.5 °C/, "Center pane must auto-select newly claimed chamber after dirty refresh");
  } finally {
    if (typeof cleanup === "function") cleanup();
  }
});

// --- 4. Apple Segmented Controls in right inspector + high-risk action distinction ----------------

test("right inspector renders Apple Segmented Controls for TeamSpec / Harness / L0-L1-L2, preserves selection on SSE refresh, and marks takeover destructive", async () => {
  const baseFixtures = makeWorkspaceFixtures({ canSwitch: true });
  const { element, ctx, refresh, cleanup } = await renderPage("workspace", {}, { lang: "en", fixtures: baseFixtures });
  try {
    const segGroups = findAll(element, (n) => n.getAttribute?.("data-segmented"));
    assert.deepEqual(
      segGroups.map((g) => g.getAttribute("data-segmented")),
      ["team_spec", "harness", "authority_level"],
    );

    // Click "Research 8" in team_spec segmented control and "L1" in authority_level segmented control
    const researchBtn = findAll(segGroups[0], (n) => n.getAttribute?.("data-segment-value") === "research-8")[0];
    const l1Btn = findAll(segGroups[2], (n) => n.getAttribute?.("data-segment-value") === "L1")[0];
    assert.ok(researchBtn && l1Btn);
    assert.equal(researchBtn.getAttribute("title"), researchBtn.textContent);
    assert.equal(l1Btn.getAttribute("title"), l1Btn.textContent);

    researchBtn.dispatchEvent(new Event("click"));
    l1Btn.dispatchEvent(new Event("click"));
    assert.equal(researchBtn.getAttribute("aria-pressed"), "true");
    assert.equal(l1Btn.getAttribute("aria-pressed"), "true");

    // Live SSE refresh must NOT reset unsaved segmented selections or replace button nodes
    await refresh();
    const researchBtnAfter = findAll(segGroups[0], (n) => n.getAttribute?.("data-segment-value") === "research-8")[0];
    assert.equal(researchBtnAfter, researchBtn, "Segmented button nodes must stay mounted across SSE refreshes");
    assert.equal(researchBtnAfter.getAttribute("aria-pressed"), "true");
    assert.equal(l1Btn.getAttribute("aria-pressed"), "true");

    // Submit form -> sends segmented selections
    const form = findAll(element, (n) => n.localName === "form" && (n.getAttribute("class") || "").includes("ws-harness-form"))[0];
    form.dispatchEvent(new Event("submit", { cancelable: true }));
    await flush();
    const post = ctx.api.calls.find((c) => c.method === "POST" && c.path.endsWith("/harness"));
    assert.ok(post);
    assert.equal(post.body.team_spec, "research-8");
    assert.equal(post.body.authority_level, "L1");

    // High-risk Human takeover button uses button-destructive styling
    const takeoverBtn = findAll(element, (n) => n.getAttribute?.("data-takeover-device") === "SIM-01")[0];
    assert.ok(takeoverBtn);
    assert.match(takeoverBtn.getAttribute("class"), /button-destructive/);
  } finally {
    if (typeof cleanup === "function") cleanup();
  }
});

// --- 5. Service Worker precache coverage & zero /wb/ API caching ----------------------------------

test("sw.js precaches all new Apple HIG static shell assets and never caches /wb/greenhouses API routes", () => {
  const source = readFileSync(new URL("../../src/growbridge/web/workbench/sw.js", import.meta.url), "utf8");
  for (const asset of [
    "/assets/workbench/apple-tokens.css",
    "/assets/workbench/ui/theme.js",
    "/assets/workbench/ui/segmented.js",
    "/assets/workbench/ui/chamber-picker.js",
  ]) {
    assert.ok(source.includes(`"${asset}"`), `sw.js PRECACHE_URLS must include ${asset}`);
  }

  const listeners = new Map();
  const sandbox = {
    self: {
      location: { origin: "https://lab.example" },
      addEventListener: (name, fn) => listeners.set(name, fn),
      skipWaiting: () => Promise.resolve(),
      clients: { claim: () => Promise.resolve() },
    },
    URL,
    caches: {
      open: async () => ({ addAll: async () => {}, put: async () => {} }),
      keys: async () => [],
      delete: async () => true,
      match: async () => undefined,
    },
    fetch: async () => {
      throw new Error("should not be called for API requests");
    },
  };
  vm.runInNewContext(source, sandbox);
  const fetchHandler = listeners.get("fetch");

  const intercepted = (method, url) => {
    let hit = false;
    fetchHandler({
      request: { method, url, headers: { get: () => null } },
      respondWith: (p) => {
        hit = true;
        Promise.resolve(p).catch(() => {});
      },
    });
    return hit;
  };

  assert.equal(intercepted("GET", "https://lab.example/assets/workbench/apple-tokens.css"), true);
  assert.equal(intercepted("GET", "https://lab.example/assets/workbench/ui/chamber-picker.js"), true);
  assert.equal(intercepted("GET", "https://lab.example/wb/greenhouses"), false);
  assert.equal(intercepted("POST", "https://lab.example/wb/greenhouses/lock"), false);
  assert.equal(intercepted("POST", "https://lab.example/wb/greenhouses/gh-01/release"), false);
});
