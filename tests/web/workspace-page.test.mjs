// Tests for the three-column multi-bot workspace, SSE client fallback/reconnect, and SW cache boundary.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

import { hrefFor, parseHash } from "../../src/growbridge/web/workbench/router.js";
import { buildEventUrl, createEventStream } from "../../src/growbridge/web/workbench/sse.js";
import { visibleText } from "./support/leaks.mjs";
import { FIXTURES, renderPage } from "./support/render-page.mjs";

const PROJECT = FIXTURES["project.json"];
const AGENTS_FIXTURE = {
  "agents.json": {
    project_id: PROJECT.project_id,
    project_name: "dev light stage",
    team_spec: "classic-5",
    harness: {
      name: "builtin",
      mode: "single_queue",
      autonomy_enabled: false,
      autonomy_switch_on: false,
      autonomy_level: "L0",
      switchable: false,
    },
    budget: { calls_left: 15, cost_left: 4.0, used_calls: 5, used_cost: 1.0, max_calls: 20, max_cost: 5.0 },
    chambers: [
      {
        device_id: "SIMULATED",
        greenhouse_id: "gh-01",
        name: "Greenhouse 1",
        stage_id: FIXTURES["stage.json"].stage_id,
        stage_state: "running",
        control_mode: "stage",
        has_agent_write_right: false,
        latest: {
          timestamp: 1796594600,
          age_seconds: 15,
          sensors: { temperature_c: 22.8, humidity_percent: 61, vpd_kpa: 1.08, ppfd_umol_m2_s: 340 },
        },
      },
    ],
    agents: [
      {
        role: "orchestrator",
        is_lead: true,
        enabled: true,
        state: "working",
        queue_position: null,
        current_task: { task_id: "task_1", question: "Coordinate stage 1", state: "in_progress", started_at: 1796594500, deadline: null },
        started_at: 1796594500,
        budget_used: { used_calls: 5, used_cost: 1.0, max_calls: 20, max_cost: 5.0 },
        chambers: ["SIMULATED"],
        has_agent_write_right: false,
        holds_chamber_right: false,
        recent_actions: [{ seq: 2, kind: "tool", summary: "Checked run status", at: 1796594580, task_id: "task_1", is_error: false }],
        pending: { out_of_scope_actions: 0, protocol_deviations: 0, questions: 0, attention_tasks: 0, review_tasks: 0, total: 0 },
        task_counts: { in_progress: 1, waiting: 0, done: 0, needs_attention: 0, needs_review: 0 },
        last_activity_at: 1796594580,
      },
      {
        role: "planner",
        is_lead: false,
        enabled: true,
        state: "queued",
        queue_position: 1,
        current_task: { task_id: "task_2", question: "Draft next stage", state: "in_progress", started_at: 1796594520, deadline: null },
        started_at: 1796594520,
        budget_used: { used_calls: 5, used_cost: 1.0, max_calls: 20, max_cost: 5.0 },
        chambers: [],
        has_agent_write_right: false,
        holds_chamber_right: false,
        recent_actions: [],
        pending: { out_of_scope_actions: 0, protocol_deviations: 0, questions: 1, attention_tasks: 1, review_tasks: 0, total: 1 },
        task_counts: { in_progress: 1, waiting: 0, done: 0, needs_attention: 1, needs_review: 0 },
        last_activity_at: 1796594520,
      },
      {
        role: "climate",
        is_lead: false,
        enabled: false,
        state: "off",
        queue_position: null,
        current_task: null,
        started_at: null,
        budget_used: null,
        chambers: ["SIMULATED"],
        has_agent_write_right: false,
        holds_chamber_right: true,
        recent_actions: [],
        pending: { out_of_scope_actions: 0, protocol_deviations: 0, questions: 0, attention_tasks: 0, review_tasks: 0, total: 0 },
        task_counts: { in_progress: 0, waiting: 0, done: 0, needs_attention: 0, needs_review: 0 },
        last_activity_at: null,
      },
    ],
    generated_at: 1796594615,
  },
};

function findAll(node, pred) {
  const own = pred(node) ? [node] : [];
  return [...own, ...[...(node.children || [])].flatMap((child) => findAll(child, pred))];
}

test("workspace route round-trips with and without project query", () => {
  assert.deepEqual(parseHash("#/workspace"), { page: "workspace", params: {} });
  assert.deepEqual(parseHash("#/workspace?project=p%201"), { page: "workspace", params: { projectId: "p 1" } });
  assert.equal(hrefFor("workspace"), "#/workspace");
  assert.equal(hrefFor("workspace", { projectId: "p 1" }), "#/workspace?project=p%201");
});

test("workspace renders three columns and switches between Orchestrator, specialist bot, and chamber", async () => {
  const { element, cleanup } = await renderPage("workspace", {}, { lang: "en", fixtures: AGENTS_FIXTURE });
  try {
    const text = visibleText(element);
    assert.match(text, /Multi-Bot Workspace/);
    assert.match(text, /Orchestrator/);
    assert.match(text, /Planner/);
    assert.match(text, /Climate bot/);
    assert.match(text, /Greenhouse 1/);
    assert.match(text, /Needs you/);
    assert.match(text, /Setpoint audit & revert/);
    assert.match(text, /Harness & team status/);

    // Switch to Planner specialist bot
    const plannerBtn = findAll(element, (n) => n.localName === "button" && visibleText(n).includes("Planner"))[0];
    assert.ok(plannerBtn);
    plannerBtn.dispatchEvent(new Event("click"));
    const afterBot = visibleText(element);
    assert.match(afterBot, /Live status card \(zero-token\)/);
    assert.match(afterBot, /Queued #1/);
    assert.match(afterBot, /Draft next stage/);

    // Switch to Greenhouse 1 chamber
    const chamberBtn = findAll(element, (n) => n.localName === "button" && visibleText(n).includes("Greenhouse 1"))[0];
    assert.ok(chamberBtn);
    chamberBtn.dispatchEvent(new Event("click"));
    const afterChamber = visibleText(element);
    assert.match(afterChamber, /Chamber environment/);
    assert.match(afterChamber, /22\.8 °C/);
    assert.match(afterChamber, /340 µmol/);
  } finally {
    if (typeof cleanup === "function") cleanup();
  }
});

test("SSE client tracks Last-Event-ID, reconnects with cursor, and falls back gracefully", async () => {
  assert.equal(buildEventUrl("/wb/me/events", ""), "/wb/me/events");
  assert.equal(buildEventUrl("/wb/me/events", "42"), "/wb/me/events?last_event_id=42");
  assert.equal(buildEventUrl("/wb/me/events?include_all=1", "42"), "/wb/me/events?include_all=1&last_event_id=42");

  const openedUrls = [];
  const instances = [];
  class FakeEventSource {
    constructor(url) {
      this.url = url;
      this.listeners = new Map();
      this.closed = false;
      openedUrls.push(url);
      instances.push(this);
    }
    addEventListener(type, fn) {
      this.listeners.set(type, fn);
    }
    emit(type, payload) {
      const fn = this.listeners.get(type);
      if (fn) fn(payload);
    }
    close() {
      this.closed = true;
    }
  }

  const states = [];
  const events = [];
  let fallbackPolls = 0;

  const stream = createEventStream("/wb/projects/p1/events", {
    EventSourceCtor: FakeEventSource,
    onState: (s) => states.push(s),
    onEvent: (e) => events.push(e),
    onFallbackPoll: () => {
      fallbackPolls += 1;
    },
    initialRetryMs: 15,
    maxRetryMs: 30,
    fallbackPollMs: 10,
  });

  assert.equal(openedUrls[0], "/wb/projects/p1/events");
  instances[0].onopen();
  instances[0].emit("bot.state", {
    type: "bot.state",
    lastEventId: "7",
    data: JSON.stringify({ seq: 7, type: "bot.state", payload: { role: "planner" } }),
  });
  assert.equal(stream.getLastEventId(), "7");
  assert.equal(events.length, 1);
  assert.equal(states.at(-1), "live");

  // Simulate disconnect -> enters reconnecting, triggers fallback poll, reconnects with last_event_id=7
  instances[0].onerror();
  assert.equal(states.at(-1), "reconnecting");
  await new Promise((resolve) => setTimeout(resolve, 40));
  assert.ok(fallbackPolls >= 1, "fallback poll ran while disconnected");
  assert.equal(openedUrls[1], "/wb/projects/p1/events?last_event_id=7");

  stream.close();
  assert.equal(instances[1].closed, true);
});

test("Service Worker strictly caches only static shell assets and never API/experiment/user data", () => {
  const source = readFileSync(new URL("../../src/growbridge/web/workbench/sw.js", import.meta.url), "utf8");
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
      throw new Error("should not be called for non-shell requests");
    },
  };
  vm.runInNewContext(source, sandbox);

  const fetchHandler = listeners.get("fetch");
  assert.equal(typeof fetchHandler, "function");

  const runFetch = (method, url, accept = "*/*") => {
    let intercepted = false;
    fetchHandler({
      request: {
        method,
        url,
        headers: { get: (k) => (k.toLowerCase() === "accept" ? accept : null) },
      },
      respondWith: (p) => {
        intercepted = true;
        Promise.resolve(p).catch(() => {});
      },
    });
    return intercepted;
  };

  // Static shell assets ARE handled
  assert.equal(runFetch("GET", "https://lab.example/workbench"), true);
  assert.equal(runFetch("GET", "https://lab.example/assets/workbench/main.js"), true);
  assert.equal(runFetch("GET", "https://lab.example/assets/tokens.css"), true);
  assert.equal(runFetch("GET", "https://lab.example/wb/pwa/manifest.webmanifest"), true);
  assert.equal(runFetch("GET", "https://lab.example/wb/pwa/icon.svg"), true);

  // API, SSE, user/experiment data, cross-origin, and writes are NEVER intercepted or cached
  assert.equal(runFetch("GET", "https://lab.example/wb/me"), false);
  assert.equal(runFetch("GET", "https://lab.example/wb/inbox"), false);
  assert.equal(runFetch("GET", "https://lab.example/wb/projects/p1/agents"), false);
  assert.equal(runFetch("GET", "https://lab.example/wb/projects/p1/events", "text/event-stream"), false);
  assert.equal(runFetch("GET", "https://lab.example/wb/me/events", "text/event-stream"), false);
  assert.equal(runFetch("GET", "https://lab.example/wb/environment"), false);
  assert.equal(runFetch("GET", "https://lab.example/status"), false);
  assert.equal(runFetch("GET", "https://lab.example/history"), false);
  assert.equal(runFetch("POST", "https://lab.example/wb/goals"), false);
  assert.equal(runFetch("GET", "https://evil.example/assets/workbench/main.js"), false);
});


test("workspace preserves Orchestrator textarea and project select across refreshes without duplicate polling", async () => {
  const result = await renderPage("workspace", {}, { lang: "en", fixtures: AGENTS_FIXTURE });
  const { element, ctx, refresh, cleanup } = result;
  try {
    // No fixed main.js pollSeconds while SSE drives live updates (fallback polling lives in sse.js)
    assert.equal(result.pollSeconds, undefined);
    // Unified conversation cursor: only one /conversation fetch on initial mount (no duplicate after=0)
    const convCalls = ctx.api.calls.filter((c) => c.path.includes("/conversation"));
    assert.equal(convCalls.length, 1);

    const textareaBefore = findAll(element, (n) => n.localName === "textarea")[0];
    const selectBefore = findAll(element, (n) => n.localName === "select" && (n.getAttribute("class") || "").includes("ws-project-select"))[0];
    assert.ok(textareaBefore);
    assert.ok(selectBefore);
    textareaBefore.value = "Draft goal in progress";

    await refresh();

    const textareaAfter = findAll(element, (n) => n.localName === "textarea")[0];
    const selectAfter = findAll(element, (n) => n.localName === "select" && (n.getAttribute("class") || "").includes("ws-project-select"))[0];
    assert.equal(textareaAfter, textareaBefore, "Orchestrator textarea node must stay mounted across refreshes");
    assert.equal(textareaAfter.value, "Draft goal in progress");
    assert.equal(selectAfter, selectBefore, "Project select node must stay mounted across refreshes");
  } finally {
    if (typeof cleanup === "function") cleanup();
  }
});

test("SSE client starts from initialLastEventId when given", () => {
  const urls = [];
  class FakeEventSource {
    constructor(url) {
      urls.push(url);
    }
    addEventListener() {}
    close() {}
  }
  const stream = createEventStream("/wb/projects/p1/events", {
    EventSourceCtor: FakeEventSource,
    initialLastEventId: "12",
  });
  assert.equal(urls[0], "/wb/projects/p1/events?last_event_id=12");
  stream.close();
});

test("workspace multi-chamber switching, L2 audit/undo/takeover, and Harness switcher preserve focus and leak nothing", async () => {
  const { assertNoLeaks, exemptStrings } = await import("./support/leaks.mjs");
  const multiFixtures = {
    "agents.json": {
      ...AGENTS_FIXTURE["agents.json"],
      team_spec: "research-8",
      harness: {
        name: "builtin",
        mode: "concurrent_lanes",
        autonomy_enabled: true,
        autonomy_switch_on: true,
        autonomy_level: "L2",
        switchable: true,
      },
      chambers: [
        {
          device_id: "SIM-01",
          greenhouse_id: "gh-01",
          name: "Chamber 1",
          controlled: true,
          stage_id: FIXTURES["stage.json"].stage_id,
          stage_state: "running",
          control_mode: "stage",
          taken_over: false,
          has_agent_write_right: true,
          latest: { timestamp: 1796594600, age_seconds: 10, sensors: { temp: 22.1, humi: 60 } },
        },
        {
          device_id: "SIM-02",
          greenhouse_id: "gh-02",
          name: "Chamber 2",
          controlled: true,
          stage_id: null,
          stage_state: null,
          control_mode: "idle",
          taken_over: false,
          has_agent_write_right: false,
          latest: { timestamp: 1796594600, age_seconds: 12, sensors: { temp: 24.7, humi: 58 } },
        },
      ],
      agents: [
        ...AGENTS_FIXTURE["agents.json"].agents.slice(0, 2),
        {
          role: "controller",
          is_lead: false,
          enabled: true,
          state: "idle",
          queue_position: null,
          current_task: null,
          started_at: null,
          budget_used: null,
          chambers: ["SIM-01", "SIM-02"],
          has_agent_write_right: true,
          holds_chamber_right: true,
          recent_actions: [],
          pending: { out_of_scope_actions: 1, protocol_deviations: 1, questions: 0, attention_tasks: 0, review_tasks: 0, total: 2 },
          task_counts: { in_progress: 0, waiting: 0, done: 0, needs_attention: 0, needs_review: 0 },
          last_activity_at: null,
        },
      ],
    },
    "model-actions.json": {
      project_id: PROJECT.project_id,
      unreviewed_out_of_scope_count: 1,
      max_unreviewed_out_of_scope: 8,
      out_of_scope_paused: false,
      undo_window_seconds: 1800,
      actions: [
        {
          action_id: "mact_1",
          created_at: 1796594500,
          project_id: PROJECT.project_id,
          role: "controller",
          kind: "setpoint",
          device_id: "SIM-01",
          target_key: "air.temperature",
          previous_value: 22.0,
          target_value: 25.5,
          applied_value: 25.5,
          reason: "Warm up morning ramp",
          authority_level: "L2",
          out_of_scope: true,
          is_treatment_factor: false,
          state: "applied",
          review_state: "pending_review",
          undo_window_until: 1796596300,
          undo_remaining_seconds: 1500,
          within_undo_window: true,
          can_undo: true,
          can_review: true,
        },
      ],
      deviations: [
        {
          deviation_id: "pdev_1",
          project_id: PROJECT.project_id,
          device_id: "SIM-01",
          action_id: "mact_2",
          variable: "light.ppfd",
          factor_name: "light.ppfd",
          previous_value: 200,
          new_value: 310,
          reason: "Boost canopy photon flux",
          actor_role: "controller",
          created_at: 1796594520,
          conclusion_label: "exploratory",
          approved_by: null,
          approved_at: null,
        },
      ],
      chambers: [
        { device_id: "SIM-01", taken_over: false, active_agent_rights: [5], has_driver: true, simulated: true, can_takeover: true },
        { device_id: "SIM-02", taken_over: true, active_agent_rights: [], has_driver: true, simulated: true, can_takeover: true },
      ],
      now: 1796594800,
    },
    "harness.json": {
      project_id: PROJECT.project_id,
      current: {
        team_spec: "research-8",
        team_spec_hash: "abc",
        harness: "builtin",
        mode: "concurrent_lanes",
        authority_level: "L2",
        autonomy_enabled: true,
        autonomy_switch_on: true,
      },
      can_switch: true,
      available_team_specs: [{ name: "classic-5" }, { name: "research-8" }, { name: "steward-per-chamber" }],
      available_harnesses: [{ name: "builtin" }, { name: "scripted" }, { name: "claude-agent-sdk" }],
      available_authority_levels: ["L0", "L1", "L2"],
    },
  };

  for (const lang of ["en", "zh"]) {
    const { element, ctx, refresh, cleanup } = await renderPage("workspace", {}, { lang, fixtures: multiFixtures });
    try {
      assertNoLeaks(element, [
        ...exemptStrings("workspace", { ...FIXTURES, ...multiFixtures }),
        "Warm up morning ramp",
        "Boost canopy photon flux",
      ]);
      if (lang !== "en") continue;

      const text = visibleText(element);
      assert.match(text, /1 \/ 8 pending/);
      assert.match(text, /Air temperature: 22\.0 → 25\.5/);
      assert.match(text, /One-click undo/);
      assert.match(text, /Human takeover/);
      assert.match(text, /Hand back to AI/);
      assert.match(text, /Approve deviation/);

      // Switch left rail to Chamber 2 -> fetches /environment?window=3600&points=60&greenhouse_id=gh-02
      const ch2Btn = findAll(element, (n) => n.localName === "button" && visibleText(n).includes("Chamber 2"))[0];
      assert.ok(ch2Btn);
      ch2Btn.dispatchEvent(new Event("click"));
      await new Promise((r) => setImmediate(r));
      assert.ok(ctx.api.calls.some((c) => c.method === "GET" && c.path.includes("greenhouse_id=gh-02")));
      const envLinks = findAll(element, (n) => n.localName === "a" && (n.getAttribute("href") || "").includes("greenhouse=gh-02"));
      assert.equal(envLinks.length, 1);

      // Click One-click undo, Approve, Approve deviation, Human takeover, and Hand back to AI
      const undoBtn = findAll(element, (n) => n.getAttribute && n.getAttribute("data-undo-action") === "mact_1")[0];
      undoBtn.dispatchEvent(new Event("click"));
      await new Promise((r) => setImmediate(r));
      assert.ok(ctx.api.calls.some((c) => c.method === "POST" && c.path.endsWith("/model-actions/mact_1/undo")));

      const approveBtn = findAll(element, (n) => n.getAttribute && n.getAttribute("data-review-approve") === "mact_1")[0];
      approveBtn.dispatchEvent(new Event("click"));
      await new Promise((r) => setImmediate(r));
      assert.ok(ctx.api.calls.some((c) => c.method === "POST" && c.path.endsWith("/model-actions/mact_1/review") && c.body.decision === "approve"));

      const devBtn = findAll(element, (n) => n.getAttribute && n.getAttribute("data-approve-deviation") === "pdev_1")[0];
      devBtn.dispatchEvent(new Event("click"));
      await new Promise((r) => setImmediate(r));
      assert.ok(ctx.api.calls.some((c) => c.method === "POST" && c.path.endsWith("/deviations/pdev_1/approve")));

      const tkBtn = findAll(element, (n) => n.getAttribute && n.getAttribute("data-takeover-device") === "SIM-01")[0];
      tkBtn.dispatchEvent(new Event("click"));
      await new Promise((r) => setImmediate(r));
      assert.ok(ctx.api.calls.some((c) => c.method === "POST" && c.path.endsWith("/chambers/SIM-01/takeover")));

      const hbBtn = findAll(element, (n) => n.getAttribute && n.getAttribute("data-takeover-device") === "SIM-02")[0];
      hbBtn.dispatchEvent(new Event("click"));
      await new Promise((r) => setImmediate(r));
      assert.ok(ctx.api.calls.some((c) => c.method === "POST" && c.path.endsWith("/chambers/SIM-02/handback")));

      // Persistent Harness select elements stay mounted across refreshes and POST updated config
      const harnessSelBefore = findAll(element, (n) => n.localName === "select" && (n.getAttribute("class") || "").includes("ws-harness-name-select"))[0];
      assert.ok(harnessSelBefore);
      harnessSelBefore.value = "claude-agent-sdk";
      harnessSelBefore.dispatchEvent(new Event("change"));
      await refresh();
      const harnessSelAfter = findAll(element, (n) => n.localName === "select" && (n.getAttribute("class") || "").includes("ws-harness-name-select"))[0];
      assert.equal(harnessSelAfter, harnessSelBefore, "Harness select must stay mounted across SSE refreshes");
      assert.equal(harnessSelAfter.value, "claude-agent-sdk", "Unsaved harness selection must survive refresh");

      const harnessForm = findAll(element, (n) => n.localName === "form" && (n.getAttribute("class") || "").includes("ws-harness-form"))[0];
      harnessForm.dispatchEvent(new Event("submit", { cancelable: true }));
      await new Promise((r) => setImmediate(r));
      assert.ok(
        ctx.api.calls.some(
          (c) => c.method === "POST" && c.path.endsWith("/harness") && c.body.harness === "claude-agent-sdk",
        ),
      );
    } finally {
      if (typeof cleanup === "function") cleanup();
    }
  }
});

test("workspace hides approve-deviation for read-only admin and highlights chief lead on steward-per-chamber", async () => {
  const baseAgents = AGENTS_FIXTURE["agents.json"];
  const agents = {
    ...baseAgents,
    team_spec: "steward-per-chamber",
    agents: [
      { ...baseAgents.agents[0], role: "chief", is_lead: true },
      ...baseAgents.agents.slice(1),
    ],
  };
  const { element, cleanup } = await renderPage(
    "workspace",
    { projectId: "project_189c5bff02eb40099b5399d16d55fbcb" },
    {
      lang: "en",
      fixtures: {
        "agents.json": agents,
        "model-actions.json": {
          project_id: "project_189c5bff02eb40099b5399d16d55fbcb",
          can_write: false,
          unreviewed_out_of_scope_count: 0,
          max_unreviewed_out_of_scope: 8,
          out_of_scope_paused: false,
          undo_window_seconds: 1800,
          actions: [],
          deviations: [
            {
              deviation_id: "pdev_ro",
              variable: "light.ppfd",
              new_value: 280,
              reason: "Exploratory tweak",
              approved_at: null,
            },
          ],
          chambers: [],
          now: 1794821434,
        },
        "harness.json": {
          project_id: "project_189c5bff02eb40099b5399d16d55fbcb",
          current: {
            team_spec: "steward-per-chamber",
            harness: "builtin",
            mode: "concurrent_lanes",
            authority_level: "L0",
            autonomy_switch_on: false,
          },
          can_switch: false,
          available_team_specs: [{ name: "classic-5" }, { name: "steward-per-chamber" }],
          available_harnesses: [{ name: "builtin" }],
          available_authority_levels: ["L0"],
        },
      },
    },
  );
  try {
    const devButtons = findAll(element, (n) => n.getAttribute && n.getAttribute("data-approve-deviation"));
    assert.equal(devButtons.length, 0, "Read-only view must not render approve-deviation button");
    const activeLead = findAll(
      element,
      (n) => n.localName === "button" && (n.getAttribute("class") || "").includes("ws-bot-lead") && n.getAttribute("aria-pressed") === "true",
    );
    assert.equal(activeLead.length, 1, "Chief lead button should be marked active on steward-per-chamber");
  } finally {
    if (typeof cleanup === "function") cleanup();
  }
});

test("workspace empty state renders one-step quickstart form and navigates to the new project", async () => {
  const went = [];
  const { element, ctx, cleanup } = await renderPage(
    "workspace",
    {},
    {
      lang: "zh",
      fixtures: { "projects.json": { projects: [] } },
      answers: { "/projects": () => ({ project_id: "project-qs-1" }) },
    },
  );
  ctx.navigate = (href) => went.push(href);
  try {
    const form = findAll(element, (n) => n.localName === "form")[0];
    const input = findAll(form, (n) => n.localName === "input")[0];
    assert.ok(form && input);
    input.value = "生菜红蓝光对比";
    form.dispatchEvent(new Event("submit", { cancelable: true }));
    await new Promise((r) => setImmediate(r));
    const post = ctx.api.calls.find((c) => c.method === "POST" && c.path === "/projects");
    assert.deepEqual(post.body, { name: "生菜红蓝光对比", language: "zh", welcome: true });
    assert.deepEqual(went, ["#/workspace?project=project-qs-1"]);

    // Subsequent workspace mount for that new project provides onMount focusing the Orchestrator textarea
    const wsModule = await import("../../src/growbridge/web/workbench/pages/workspace.js");
    const { testCtx } = await import("./support/render-page.mjs");
    const wsCtx = testCtx({
      lang: "zh",
      fixtures: {
        ...AGENTS_FIXTURE,
        "projects.json": { projects: [{ project_id: "project-qs-1", name: "生菜红蓝光对比" }] },
      },
    });
    const mounted = await wsModule.render(wsCtx, { projectId: "project-qs-1" });
    try {
      assert.equal(typeof mounted.onMount, "function");
      const textarea = findAll(mounted.element, (n) => n.localName === "textarea")[0];
      let focused = false;
      textarea.focus = () => { focused = true; };
      mounted.onMount();
      assert.equal(focused, true);
    } finally {
      if (typeof mounted.cleanup === "function") mounted.cleanup();
    }
  } finally {
    if (typeof cleanup === "function") cleanup();
  }
});

test("workspace left rail supports inline + New project creation, center decluttering, and right tab focus", async () => {
  const { element, ctx, cleanup } = await renderPage(
    "workspace",
    {},
    {
      lang: "en",
      fixtures: {
        ...AGENTS_FIXTURE,
        "project.json": { ...PROJECT, rounds: [] },
      },
      answers: { "/projects": () => ({ project_id: "project-inline-2" }) },
    },
  );
  try {
    // Center pane uses compact 1-line summary bar and omits duplicate ws-collab-strip
    assert.equal(findAll(element, (n) => (n.getAttribute?.("class") || "").includes("ws-orch-summary-bar")).length, 1);
    assert.equal(findAll(element, (n) => (n.getAttribute?.("class") || "").includes("ws-collab-strip")).length, 0);

    // Round picker is hidden when project has 0 open rounds
    const roundSelect = findAll(element, (n) => (n.getAttribute?.("class") || "").includes("chat-round"))[0];
    assert.ok(roundSelect);
    assert.equal(roundSelect.hidden, true);

    // Right inspector defaults to Needs you + Audit (Harness hidden until its tab is clicked)
    const inspectorCards = findAll(element, (n) => (n.getAttribute?.("class") || "").includes("ws-inspector-card"));
    assert.equal(inspectorCards.length, 3);
    assert.equal(inspectorCards[0].hidden, false);
    assert.equal(inspectorCards[1].hidden, false);
    assert.equal(inspectorCards[2].hidden, true);

    const harnessTab = findAll(element, (n) => n.localName === "button" && n.getAttribute?.("role") === "tab")[3];
    harnessTab.dispatchEvent(new Event("click"));
    assert.equal(inspectorCards[0].hidden, true);
    assert.equal(inspectorCards[1].hidden, true);
    assert.equal(inspectorCards[2].hidden, false);

    // Left rail + New toggle reveals inline 1-input + 1-button form and creates + selects project
    const toggleBtn = findAll(element, (n) => (n.getAttribute?.("class") || "").includes("ws-new-project-toggle"))[0];
    const inlineForm = findAll(element, (n) => (n.getAttribute?.("class") || "").includes("ws-inline-create"))[0];
    assert.ok(toggleBtn && inlineForm);
    assert.equal(inlineForm.hidden, true);
    toggleBtn.dispatchEvent(new Event("click"));
    assert.equal(inlineForm.hidden, false);

    const input = findAll(inlineForm, (n) => n.localName === "input")[0];
    input.value = "Tomato VPD test";
    inlineForm.dispatchEvent(new Event("submit", { cancelable: true }));
    await new Promise((r) => setImmediate(r));
    await new Promise((r) => setImmediate(r));

    const post = ctx.api.calls.find((c) => c.method === "POST" && c.path === "/projects");
    assert.deepEqual(post.body, { name: "Tomato VPD test", language: "en", welcome: true });
    assert.equal(inlineForm.hidden, true);
    assert.ok(ctx.hashes.includes("#/workspace?project=project-inline-2"));
    const select = findAll(element, (n) => (n.getAttribute?.("class") || "").includes("ws-project-select"))[0];
    assert.equal(select.value, "project-inline-2");
  } finally {
    if (typeof cleanup === "function") cleanup();
  }
});
