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
