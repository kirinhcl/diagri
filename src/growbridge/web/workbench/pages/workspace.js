// Orca-style three-column multi-bot workspace:
// Left rail: operator/project switcher, pinned Orchestrator, specialist bots with live status dots,
//            and owned chamber thumbnail cards.
// Center pane: Orchestrator overview & conversation (permanently mounted so input focus survives
//              live SSE updates), specialist bot zero-token status card & activity feed, or selected
//              chamber telemetry view.
// Right pane: Needs-you pending decisions, setpoint change audit/revert placeholder, and
//             harness/team status.
import { formatAge, formatMoney, formatNumber } from "../format.js";
import { labelOr } from "../i18n.js";
import { hrefFor } from "../router.js";
import { createEventStream } from "../sse.js";
import { clear, h } from "../ui/dom.js";
import { deviceName, displayName, roleLabel } from "../ui/names.js";
import { keyValues, note, techDetails, timeText } from "../ui/section.js";
import { statePill } from "../ui/status.js";
import { conversationSection } from "./conversation.js";
import { inboxCounts, normalizeInbox } from "./inbox.js";
import { createInspector } from "./workspace-governance.js";

const FALLBACK_POLL_MS = 8000;
const MAX_AUDIT_EVENTS = 25;
const MAX_CONVERSATION_ENTRIES = 500;

const array = (value) => (Array.isArray(value) ? value : []);

function chamberLabel(ctx, chamber) {
  if (!chamber) return ctx.t("common.unknown");
  const name = chamber.name;
  if (name && name !== chamber.device_id) return name;
  return deviceName(ctx.t, chamber.device_id);
}

function botStateText(ctx, agent) {
  if (!agent) return ctx.t("ws.bot.state.idle");
  if (agent.state === "queued") {
    return typeof agent.queue_position === "number"
      ? ctx.t("ws.bot.state.queued", { pos: agent.queue_position })
      : ctx.t("ws.bot.state.queuedPlain");
  }
  return labelOr(ctx.t, "ws.bot.state", agent.state || "idle");
}

function botDotClass(state) {
  const known = new Set(["working", "queued", "waiting", "idle", "interrupted", "off"]);
  return `ws-dot ws-dot-${known.has(state) ? state : "idle"}`;
}

function sensorValue(sensors, keys) {
  if (!sensors || typeof sensors !== "object") return null;
  for (const key of keys) {
    const val = sensors[key];
    if (typeof val === "number" && Number.isFinite(val)) return val;
  }
  return null;
}

function formatMetric(value, decimals, suffix, lang) {
  if (value === null || value === undefined) return "—";
  return `${formatNumber(value, decimals, lang)}${suffix}`;
}

function chamberMetrics(ctx, chamber, liveEnv = null) {
  const sensors = (liveEnv && liveEnv.latest && liveEnv.latest.sensors) || (chamber && chamber.latest ? chamber.latest.sensors : null);
  return [
    { label: ctx.t("ws.chamber.temp"), value: formatMetric(sensorValue(sensors, ["temperature_c", "temperature", "air_temperature_c", "temp"]), 1, " °C", ctx.lang) },
    { label: ctx.t("ws.chamber.rh"), value: formatMetric(sensorValue(sensors, ["humidity_percent", "humidity", "rh_percent", "humi"]), 0, " %", ctx.lang) },
    { label: ctx.t("ws.chamber.vpd"), value: formatMetric(sensorValue(sensors, ["vpd_kpa", "vpd"]), 2, " kPa", ctx.lang) },
    { label: ctx.t("ws.chamber.ppfd"), value: formatMetric(sensorValue(sensors, ["ppfd_umol_m2_s", "ppfd"]), 0, " µmol", ctx.lang) },
    { label: ctx.t("ws.chamber.co2"), value: formatMetric(sensorValue(sensors, ["co2_ppm", "co2"]), 0, " ppm", ctx.lang) },
    { label: ctx.t("ws.chamber.soil"), value: formatMetric(sensorValue(sensors, ["soil_temperature_c", "soil_temp", "tempSoil"]), 1, " °C", ctx.lang) },
  ];
}

function connBadgeView(ctx, status) {
  const key = ["live", "connecting", "reconnecting", "fallback", "offline"].includes(status) ? status : "connecting";
  return h("span", { class: ["ws-conn", `ws-conn-${key}`] }, h("span", { class: "ws-conn-dot" }), h("span", { text: labelOr(ctx.t, "ws.conn", key) }));
}

function botSummaryText(ctx, agent) {
  if (agent.current_task && agent.current_task.question) return agent.current_task.question;
  if (agent.recent_actions && agent.recent_actions.length) return agent.recent_actions[0].summary;
  if (agent.state === "off") return ctx.t("ws.bot.state.off");
  return botStateText(ctx, agent);
}

// --- Left rail updatable sections ----------------------------------------------------------------

function makeBotItem(ctx, state, actions, agent, isLead) {
  const active = state.selection.kind === "bot" && state.selection.id === agent.role;
  const pending = agent.pending && agent.pending.total > 0 ? h("span", { class: "ws-badge", text: String(agent.pending.total) }) : null;
  const button = h(
    "button",
    {
      class: ["ws-bot-item", active ? "ws-item-active" : "", isLead ? "ws-bot-lead" : ""],
      attrs: { type: "button", "aria-pressed": active ? "true" : "false" },
      on: { click: () => actions.select({ kind: "bot", id: agent.role }) },
    },
    h("span", { class: botDotClass(agent.state), attrs: { "aria-hidden": "true" } }),
    h(
      "span",
      { class: "ws-bot-copy" },
      h("span", { class: "ws-bot-title" }, h("strong", { text: roleLabel(ctx.t, agent.role) }), h("span", { class: "ws-bot-state", text: botStateText(ctx, agent) })),
      h("span", { class: "ws-bot-summary", text: botSummaryText(ctx, agent) }),
    ),
    pending,
  );
  return h("li", {}, button);
}

function updateRailLists(ctx, state, actions, { leadSlot, botsSlot, chambersSlot }) {
  const agents = array(state.agentsData && state.agentsData.agents);
  const lead = agents.find((a) => a.is_lead) || agents[0] || null;
  const specialists = agents.filter((a) => a !== lead);

  clear(leadSlot);
  if (lead) {
    leadSlot.append(h("p", { class: "ws-rail-kicker", text: ctx.t("ws.rail.orchestrator") }), h("ul", { class: "ws-bot-list" }, makeBotItem(ctx, state, actions, lead, true)));
  }

  clear(botsSlot);
  botsSlot.append(
    h("p", { class: "ws-rail-kicker", text: ctx.t("ws.rail.bots") }),
    h("ul", { class: "ws-bot-list" }, specialists.map((agent) => makeBotItem(ctx, state, actions, agent, false))),
  );

  clear(chambersSlot);
  const chambers = array(state.agentsData && state.agentsData.chambers);
  const chamberCards = chambers.length
    ? h(
        "ul",
        { class: "ws-chamber-list" },
        chambers.map((chamber) => {
          const active = state.selection.kind === "chamber" && state.selection.id === chamber.device_id;
          const liveEnv = state.chamberEnvByDevice.get(chamber.device_id) || null;
          const metrics = chamberMetrics(ctx, chamber, liveEnv).slice(0, 4);
          const modeLabel = chamber.taken_over ? ctx.t("ws.audit.takenOver") : labelOr(ctx.t, "ws.chamber.mode", chamber.control_mode || "idle");
          return h(
            "li",
            {},
            h(
              "button",
              {
                class: ["ws-chamber-card", active ? "ws-item-active" : ""],
                attrs: { type: "button", "aria-pressed": active ? "true" : "false" },
                on: { click: () => actions.select({ kind: "chamber", id: chamber.device_id, greenhouseId: chamber.greenhouse_id || null }) },
              },
              h(
                "span",
                { class: "ws-chamber-head" },
                h("strong", { text: chamberLabel(ctx, chamber) }),
                h("span", { class: ["ws-mode-tag", `ws-mode-${chamber.taken_over ? "manual" : chamber.control_mode || "idle"}`], text: modeLabel }),
              ),
              h(
                "span",
                { class: "ws-chamber-mini" },
                metrics.map((m) => h("span", { class: "ws-mini-cell" }, h("span", { class: "ws-mini-label", text: m.label }), h("strong", { class: "num", text: m.value }))),
              ),
            ),
          );
        }),
      )
    : note(ctx.t("ws.rail.noChambers"));
  chambersSlot.append(h("p", { class: "ws-rail-kicker", text: ctx.t("ws.rail.chambers") }), chamberCards);
}

// --- Center pane updatable views -----------------------------------------------------------------

function updateOrchestratorHeader(ctx, state, actions, { orchHeadSlot, orchOverviewSlot }) {
  const { projectDetail, agentsData, inboxData } = state;
  const agents = array(agentsData && agentsData.agents);
  const lead = agents.find((a) => a.is_lead) || { role: "orchestrator" };
  const activeCount = agents.filter((a) => a.state === "working" || a.state === "queued").length;
  const inboxItems = normalizeInbox(inboxData).items.filter((item) => !item.project_id || item.project_id === state.selectedProjectId);
  const roundsCount = array(projectDetail && projectDetail.rounds).length;
  const autonomyOn = Boolean(agentsData && agentsData.harness && agentsData.harness.autonomy_switch_on);

  clear(orchHeadSlot);
  orchHeadSlot.append(
    h("div", {}, h("h2", { text: roleLabel(ctx.t, lead.role) }), h("p", { class: "ws-pane-sub", text: displayName(ctx, "project", projectDetail) })),
    projectDetail
      ? h("a", { class: "button button-quiet", attrs: { href: hrefFor("project", { projectId: projectDetail.project_id }) }, text: ctx.t("ws.orch.openProject") })
      : null,
  );

  const summary = h(
    "div",
    { class: "ws-kpi-grid" },
    h("div", { class: "ws-kpi" }, h("span", { text: ctx.t("ws.orch.rounds") }), h("strong", { class: "num", text: formatNumber(roundsCount, 0, ctx.lang) })),
    h("div", { class: "ws-kpi" }, h("span", { text: ctx.t("ws.orch.activeBots") }), h("strong", { class: "num", text: formatNumber(activeCount, 0, ctx.lang) })),
    h("div", { class: "ws-kpi" }, h("span", { text: ctx.t("ws.orch.pending") }), h("strong", { class: "num", text: formatNumber(inboxItems.length, 0, ctx.lang) })),
    h("div", { class: "ws-kpi" }, h("span", { text: ctx.t("ws.orch.autonomy") }), h("strong", { text: autonomyOn ? ctx.t("ws.orch.autonomyOn") : ctx.t("ws.orch.autonomyOff") })),
  );

  const collabPills = h(
    "div",
    { class: "ws-collab-strip" },
    agents
      .filter((a) => !a.is_lead)
      .map((agent) =>
        h(
          "button",
          {
            class: "ws-collab-pill",
            attrs: { type: "button" },
            on: { click: () => actions.select({ kind: "bot", id: agent.role }) },
          },
          h("span", { class: botDotClass(agent.state), attrs: { "aria-hidden": "true" } }),
          h("span", { text: roleLabel(ctx.t, agent.role) }),
        ),
      ),
  );

  clear(orchOverviewSlot);
  orchOverviewSlot.append(h("h3", { text: ctx.t("ws.orch.overview") }), summary, collabPills);
}

function renderBotPane(ctx, state, agent, actions) {
  const budgetText = agent.budget_used
    ? ctx.t("ws.bot.budgetValue", {
        calls: `${formatNumber(agent.budget_used.used_calls, 0, ctx.lang)} / ${formatNumber(agent.budget_used.max_calls, 0, ctx.lang)}`,
        cost: `${formatMoney(agent.budget_used.used_cost, ctx.lang)} / ${formatMoney(agent.budget_used.max_cost, ctx.lang)}`,
      })
    : ctx.t("ws.bot.budgetUnset");

  const chamberNames = array(agent.chambers).map((devId) => {
    const found = array(state.agentsData && state.agentsData.chambers).find((c) => c.device_id === devId);
    return found ? chamberLabel(ctx, found) : deviceName(ctx.t, devId);
  });

  const kvRows = [
    [ctx.t("col.state"), botStateText(ctx, agent)],
    [ctx.t("ws.bot.currentTask"), agent.current_task ? agent.current_task.question : ctx.t("ws.bot.noTask")],
    [ctx.t("ws.bot.startedAt"), agent.started_at ? timeText(ctx, agent.started_at) : "—"],
    [ctx.t("ws.bot.budget"), budgetText],
    [ctx.t("ws.bot.chambers"), chamberNames.length ? chamberNames.join(ctx.t("common.listSep")) : ctx.t("ws.bot.noChambers")],
    [ctx.t("ws.bot.writeRight"), agent.has_agent_write_right ? ctx.t("ws.bot.writeRightYes") : ctx.t("ws.bot.writeRightNo")],
    [ctx.t("ws.bot.pending"), ctx.t("ws.bot.pendingCount", { n: (agent.pending && agent.pending.total) || 0 })],
  ];

  const recent = array(agent.recent_actions);
  const recentList = recent.length
    ? h(
        "ul",
        { class: "ws-action-list" },
        recent.map((act) =>
          h(
            "li",
            { class: ["ws-action-row", act.is_error ? "ws-action-error" : ""] },
            h("span", { class: "ws-action-text", text: act.summary }),
            h("span", { class: "ws-action-time", text: timeText(ctx, act.at) }),
          ),
        ),
      )
    : note(ctx.t("ws.bot.noActions"));

  const botEntries = array(state.conversationEntries).filter((e) => e.role === agent.role);
  const feed = botEntries.length
    ? h(
        "ol",
        { class: "ws-feed-list" },
        botEntries.slice(-12).map((entry) =>
          h(
            "li",
            { class: "ws-feed-item" },
            h("p", { class: "ws-feed-meta", text: `${roleLabel(ctx.t, entry.role)} · ${timeText(ctx, entry.at)}` }),
            h("p", { class: "ws-feed-body", text: entry.text }),
          ),
        ),
      )
    : note(ctx.t("ws.bot.feedEmpty"));

  const statusCard = h(
    "div",
    { class: "ws-card" },
    h("div", { class: "ws-card-head" }, h("h3", { text: ctx.t("ws.bot.cardTitle") }), h("span", { class: "ws-bot-pill" }, h("span", { class: botDotClass(agent.state) }), botStateText(ctx, agent))),
    keyValues(kvRows),
    agent.current_task ? techDetails(ctx.t, [[ctx.t("tech.id.task_id"), agent.current_task.task_id]]) : null,
    h("h4", { class: "ws-subhead", text: ctx.t("ws.bot.recentActions") }),
    recentList,
  );

  const lead = array(state.agentsData && state.agentsData.agents).find((a) => a.is_lead);
  const boundaryNote = agent.state === "off" ? ctx.t("ws.bot.offNote") : ctx.t("ws.bot.handoffNote");
  const handoffCard = h(
    "div",
    { class: "ws-card ws-handoff-card" },
    h("p", { text: boundaryNote }),
    h(
      "button",
      {
        class: "button button-primary",
        attrs: { type: "button" },
        on: { click: () => actions.select({ kind: "bot", id: lead ? lead.role : "orchestrator" }) },
      },
      ctx.t("ws.bot.openOrchestrator"),
    ),
  );

  return h(
    "section",
    { class: "ws-pane ws-center-inner" },
    h("header", { class: "ws-pane-head" }, h("h2", { text: roleLabel(ctx.t, agent.role) })),
    statusCard,
    h("div", { class: "ws-card" }, h("h3", { text: ctx.t("ws.bot.feedTitle") }), feed),
    handoffCard,
  );
}

function renderChamberPane(ctx, chamber, liveEnv) {
  const metrics = chamberMetrics(ctx, chamber, liveEnv);
  const modeKey = chamber.taken_over ? "manual" : chamber.control_mode || "idle";
  const modeLabel = chamber.taken_over ? ctx.t("ws.audit.takenOver") : labelOr(ctx.t, "ws.chamber.mode", modeKey);
  const latest = (liveEnv && liveEnv.latest) || chamber.latest;
  const freshness =
    latest && typeof latest.age_seconds === "number"
      ? ctx.t("ws.chamber.freshness", { age: formatAge(ctx.t, latest.age_seconds) })
      : ctx.t("ws.chamber.noReading");

  const envParams = chamber.greenhouse_id
    ? { greenhouseId: chamber.greenhouse_id }
    : chamber.device_id
      ? { deviceId: chamber.device_id }
      : {};
  const stageId = (liveEnv && liveEnv.stage && liveEnv.stage.stage_id) || chamber.stage_id;
  const stageState = (liveEnv && liveEnv.stage && liveEnv.stage.state) || chamber.stage_state;

  const links = h(
    "div",
    { class: "ws-chamber-links" },
    h("a", { class: "button button-quiet", attrs: { href: hrefFor("environment", envParams) }, text: ctx.t("ws.chamber.openEnv") }),
    stageId
      ? h("a", { class: "button button-primary", attrs: { href: hrefFor("stage", { stageId }) }, text: ctx.t("ws.chamber.openStage") })
      : null,
  );

  const details = techDetails(ctx.t, [
    [ctx.t("stage.review.device"), chamber.device_id],
    ...(stageId ? [[ctx.t("tech.id.stage_id"), stageId]] : []),
  ]);

  return h(
    "section",
    { class: "ws-pane ws-center-inner" },
    h(
      "header",
      { class: "ws-pane-head" },
      h("div", {}, h("h2", { text: chamberLabel(ctx, chamber) }), h("p", { class: "ws-pane-sub", text: freshness })),
      h("span", { class: ["ws-mode-tag", `ws-mode-${modeKey}`], text: modeLabel }),
    ),
    h(
      "div",
      { class: "ws-card" },
      h("h3", { text: ctx.t("ws.chamber.title") }),
      h(
        "div",
        { class: "ws-sensor-grid" },
        metrics.map((m) => h("div", { class: "ws-sensor-tile" }, h("span", { class: "ws-sensor-label", text: m.label }), h("strong", { class: "num ws-sensor-val", text: m.value }))),
      ),
      stageState ? h("p", { class: "ws-stage-line" }, statePill(ctx.t, stageState)) : null,
      links,
      details,
    ),
  );
}

// --- Page entry ----------------------------------------------------------------------------------

export async function render(ctx, params = {}) {
  const [projectsPayload, inboxPayload] = await Promise.all([
    ctx.api.get("/projects"),
    ctx.api.get("/inbox").catch(() => ({ items: [], truncated: {} })),
  ]);
  const projects = array(projectsPayload && projectsPayload.projects);
  ctx.setCounts(inboxCounts(inboxPayload));

  if (!projects.length) {
    const empty = h(
      "div",
      { class: "page ws-empty-page" },
      h("h1", { text: ctx.t("ws.title") }),
      note(ctx.t("ws.emptyProject")),
      h("p", {}, h("a", { class: "button button-primary", attrs: { href: hrefFor("projects") }, text: ctx.t("ws.rail.createProject") })),
    );
    return { element: empty };
  }

  const initialProject = projects.find((p) => p.project_id === params.projectId) || projects[0];
  const state = {
    projects,
    selectedProjectId: initialProject.project_id,
    projectDetail: null,
    agentsData: null,
    modelActionsData: null,
    harnessData: null,
    inboxData: inboxPayload,
    chamberEnvByDevice: new Map(),
    conversationEntries: [],
    auditEvents: [],
    seenAuditSeqs: new Set(),
    selection: { kind: "bot", id: "orchestrator" },
    rightTab: "all",
    connState: typeof navigator !== "undefined" && navigator.onLine === false ? "offline" : "connecting",
    darkTheme: false,
    chat: null,
    chatHost: h("div", { class: "ws-chat-host" }),
  };

  let projectStream = null;
  let meStream = null;
  let disposed = false;
  let refreshing = false;
  let dirty = false;

  // Persistent DOM scaffold: left switcher, Orchestrator chatHost, and right inspector/harness form
  // stay mounted across SSE and polling updates so input focus and dropdown state are preserved.
  const root = h("div", { class: "page workspace-page" });

  const connSlot = h("span", { class: "ws-conn-slot" });
  const themeBtn = h("button", {
    class: "button button-quiet",
    attrs: { type: "button" },
    text: ctx.t("ws.themeDark"),
    on: {
      click: () => {
        state.darkTheme = !state.darkTheme;
        root.className = state.darkTheme ? "page workspace-page ws-dark" : "page workspace-page";
        themeBtn.textContent = state.darkTheme ? ctx.t("ws.themeLight") : ctx.t("ws.themeDark");
      },
    },
  });
  const refreshBtn = h("button", {
    class: "button button-quiet",
    attrs: { type: "button" },
    text: ctx.t("ws.refresh"),
    on: { click: () => scheduleRefresh() },
  });
  const topStrip = h(
    "div",
    { class: "ws-topstrip" },
    h("div", { class: "ws-top-title" }, h("h1", { text: ctx.t("ws.title") }), connSlot),
    h("div", { class: "ws-top-actions" }, themeBtn, refreshBtn),
  );

  // Left rail: persistent operator/project switcher + updatable bot/chamber slots.
  const operatorName = (ctx.me && ctx.me.operator) || ctx.t("common.unknown");
  const projectSelect = h(
    "select",
    {
      class: "input ws-project-select",
      attrs: { "aria-label": ctx.t("ws.rail.project") },
      on: { change: (event) => actions.selectProject(event.target.value) },
    },
    projects.map((item) =>
      h("option", {
        attrs: { value: item.project_id, selected: item.project_id === state.selectedProjectId },
        text: displayName(ctx, "project", item),
      }),
    ),
  );
  const switcher = h(
    "div",
    { class: "ws-rail-block ws-switcher" },
    h("p", { class: "ws-rail-kicker", text: ctx.t("ws.rail.operator") }),
    h("p", { class: "ws-operator-name", text: operatorName }),
    h("label", { class: "ws-rail-kicker", text: ctx.t("ws.rail.project") }),
    projectSelect,
  );
  const leadSlot = h("div", { class: "ws-rail-block" });
  const botsSlot = h("div", { class: "ws-rail-block" });
  const chambersSlot = h("div", { class: "ws-rail-block" });
  const railEl = h("aside", { class: "ws-rail", attrs: { "aria-label": ctx.t("ws.rail.bots") } }, switcher, leadSlot, botsSlot, chambersSlot);

  // Center pane: persistent Orchestrator pane (keeps chatHost mounted!) + detail pane for bot/chamber.
  const orchHeadSlot = h("header", { class: "ws-pane-head" });
  const orchOverviewSlot = h("div", { class: "ws-card" });
  const orchPane = h(
    "section",
    { class: "ws-pane ws-center-inner" },
    orchHeadSlot,
    orchOverviewSlot,
    h("div", { class: "ws-card ws-chat-wrap" }, state.chatHost),
  );
  const detailSlot = h("div", { class: "ws-detail-slot", attrs: { hidden: true } });
  const centerEl = h("div", { class: "ws-center" }, orchPane, detailSlot);

  // Right inspector: persistent tab bar + persistent governance/harness sections.
  const tabDefs = [
    ["all", ctx.t("ws.right.tabAll")],
    ["needs", ctx.t("ws.right.tabNeeds")],
    ["audit", ctx.t("ws.right.tabAudit")],
    ["harness", ctx.t("ws.right.tabHarness")],
  ];
  const tabButtons = new Map();
  const tabBar = h(
    "div",
    { class: "ws-tabbar", attrs: { role: "tablist" } },
    tabDefs.map(([id, label]) => {
      const btn = h("button", {
        class: ["ws-tab", id === state.rightTab ? "ws-tab-active" : ""],
        attrs: { type: "button", role: "tab", "aria-selected": id === state.rightTab ? "true" : "false" },
        on: { click: () => actions.setRightTab(id) },
        text: label,
      });
      tabButtons.set(id, btn);
      return btn;
    }),
  );

  const loadSelectedChamberEnv = async () => {
    if (state.selection.kind !== "chamber") return;
    const chamber = array(state.agentsData && state.agentsData.chambers).find((c) => c.device_id === state.selection.id);
    if (!chamber || chamber.controlled === false) return;
    const query = chamber.greenhouse_id
      ? `greenhouse_id=${encodeURIComponent(chamber.greenhouse_id)}`
      : `device_id=${encodeURIComponent(chamber.device_id)}`;
    try {
      const env = await ctx.api.get(`/environment?window=3600&points=60&${query}`);
      if (!disposed && env && env.device_id) {
        state.chamberEnvByDevice.set(chamber.device_id, env);
      }
    } catch {
      // Fall back to chamber.latest from /agents when /environment is unavailable.
    }
  };

  const actions = {
    select(next) {
      state.selection = next;
      updateRailLists(ctx, state, actions, { leadSlot, botsSlot, chambersSlot });
      updateCenterPane();
      if (next.kind === "chamber") {
        loadSelectedChamberEnv().then(() => {
          if (!disposed && state.selection.kind === "chamber" && state.selection.id === next.id) {
            updateRailLists(ctx, state, actions, { leadSlot, botsSlot, chambersSlot });
            updateCenterPane();
          }
        });
      }
    },
    setRightTab(tab) {
      state.rightTab = tab;
      updateTabs();
      inspector.update();
    },
    async selectProject(projectId) {
      if (!projectId || projectId === state.selectedProjectId) return;
      state.selectedProjectId = projectId;
      state.selection = { kind: "bot", id: "orchestrator" };
      state.auditEvents = [];
      state.seenAuditSeqs = new Set();
      state.chamberEnvByDevice.clear();
      ctx.replaceHash(hrefFor("workspace", { projectId }));
      try {
        await loadProjectData(projectId, { rebuildChat: true });
        connectStreams();
      } catch {
        // Leave connection badge / fallback intact if project switch fails transiently.
      }
    },
    async undoAction(actionId, { force = false } = {}) {
      const pid = encodeURIComponent(state.selectedProjectId);
      const aid = encodeURIComponent(actionId);
      await ctx.api.post(`/projects/${pid}/model-actions/${aid}/undo`, { force }, { action: ctx.t("ws.audit.undo") });
      await scheduleRefresh();
    },
    async reviewAction(actionId, decision) {
      const pid = encodeURIComponent(state.selectedProjectId);
      const aid = encodeURIComponent(actionId);
      const label = decision === "approve" ? ctx.t("ws.audit.approve") : ctx.t("ws.audit.veto");
      await ctx.api.post(`/projects/${pid}/model-actions/${aid}/review`, { decision }, { action: label });
      await scheduleRefresh();
    },
    async approveDeviation(deviationId) {
      const pid = encodeURIComponent(state.selectedProjectId);
      const did = encodeURIComponent(deviationId);
      await ctx.api.post(`/projects/${pid}/deviations/${did}/approve`, {}, { action: ctx.t("ws.audit.approveDeviation") });
      await scheduleRefresh();
    },
    async chamberTakeover(deviceId) {
      const pid = encodeURIComponent(state.selectedProjectId);
      const dev = encodeURIComponent(deviceId);
      await ctx.api.post(`/projects/${pid}/chambers/${dev}/takeover`, {}, { action: ctx.t("ws.audit.takeover") });
      await scheduleRefresh();
    },
    async chamberHandback(deviceId) {
      const pid = encodeURIComponent(state.selectedProjectId);
      const dev = encodeURIComponent(deviceId);
      await ctx.api.post(`/projects/${pid}/chambers/${dev}/handback`, {}, { action: ctx.t("ws.audit.handback") });
      await scheduleRefresh();
    },
    async updateHarness(payload) {
      const pid = encodeURIComponent(state.selectedProjectId);
      const updated = await ctx.api.post(`/projects/${pid}/harness`, payload, { action: ctx.t("ws.harness.apply") });
      if (updated && updated.current) state.harnessData = updated;
      await scheduleRefresh();
    },
  };

  const inspector = createInspector(ctx, state, actions);
  const rightEl = h("aside", { class: "ws-inspector", attrs: { "aria-label": ctx.t("ws.needs.title") } }, tabBar, inspector.element);

  const grid = h("div", { class: "ws-grid" }, railEl, centerEl, rightEl);
  root.append(topStrip, grid);

  const updateConnBadge = () => {
    if (disposed) return;
    const effective = typeof navigator !== "undefined" && navigator.onLine === false ? "offline" : state.connState;
    clear(connSlot);
    connSlot.append(connBadgeView(ctx, effective));
  };

  const updateCenterPane = () => {
    if (disposed) return;
    updateOrchestratorHeader(ctx, state, actions, { orchHeadSlot, orchOverviewSlot });
    if (state.selection.kind === "chamber") {
      const chamber = array(state.agentsData && state.agentsData.chambers).find((c) => c.device_id === state.selection.id);
      if (chamber) {
        orchPane.hidden = true;
        detailSlot.hidden = false;
        clear(detailSlot);
        detailSlot.append(renderChamberPane(ctx, chamber, state.chamberEnvByDevice.get(chamber.device_id) || null));
        return;
      }
    } else {
      const agent = array(state.agentsData && state.agentsData.agents).find((a) => a.role === state.selection.id);
      if (agent && !agent.is_lead) {
        orchPane.hidden = true;
        detailSlot.hidden = false;
        clear(detailSlot);
        detailSlot.append(renderBotPane(ctx, state, agent, actions));
        return;
      }
    }
    orchPane.hidden = false;
    detailSlot.hidden = true;
  };

  const updateTabs = () => {
    for (const [id, btn] of tabButtons) {
      const active = id === state.rightTab;
      btn.className = active ? "ws-tab ws-tab-active" : "ws-tab";
      btn.setAttribute("aria-selected", active ? "true" : "false");
    }
  };

  const redraw = () => {
    if (disposed) return;
    updateConnBadge();
    updateRailLists(ctx, state, actions, { leadSlot, botsSlot, chambersSlot });
    updateCenterPane();
    updateTabs();
    inspector.update();
  };

  const recordEntries = (entries) => {
    if (!entries.length) return;
    const seen = new Set(state.conversationEntries.map((e) => e.seq));
    for (const entry of entries) {
      if (!seen.has(entry.seq)) {
        state.conversationEntries.push(entry);
        seen.add(entry.seq);
      }
    }
    if (state.conversationEntries.length > MAX_CONVERSATION_ENTRIES) {
      state.conversationEntries = state.conversationEntries.slice(-MAX_CONVERSATION_ENTRIES);
    }
  };

  const mountChatForProject = async () => {
    if (!state.projectDetail) return;
    state.conversationEntries = [];
    clear(state.chatHost);
    state.chat = conversationSection(ctx, state.projectDetail, { onEntries: recordEntries });
    state.chatHost.append(state.chat.element);
    await state.chat.refresh();
  };

  const loadProjectData = async (projectId, { rebuildChat = false } = {}) => {
    const encoded = encodeURIComponent(projectId);
    const [detail, agents, modelActions, harness, inbox] = await Promise.all([
      ctx.api.get(`/projects/${encoded}`),
      ctx.api.get(`/projects/${encoded}/agents`),
      ctx.api.get(`/projects/${encoded}/model-actions`).catch(() => null),
      ctx.api.get(`/projects/${encoded}/harness`).catch(() => null),
      ctx.api.get("/inbox").catch(() => ({ items: [], truncated: {} })),
    ]);
    if (disposed || state.selectedProjectId !== projectId) return;
    state.projectDetail = detail;
    state.agentsData = agents;
    state.modelActionsData = modelActions;
    state.harnessData = harness;
    state.inboxData = inbox;
    ctx.setCounts(inboxCounts(inbox));
    if (state.selection.kind === "chamber") {
      await loadSelectedChamberEnv();
    }
    if (rebuildChat || !state.chat) {
      await mountChatForProject();
    } else if (state.chat) {
      await state.chat.refresh();
    }
    redraw();
  };

  const scheduleRefresh = () => {
    if (disposed) return Promise.resolve();
    if (refreshing) {
      dirty = true;
      return Promise.resolve();
    }
    refreshing = true;
    return (async () => {
      try {
        do {
          dirty = false;
          try {
            await loadProjectData(state.selectedProjectId, { rebuildChat: false });
          } catch {
            // Keep existing view intact on transient refresh errors; SSE/fallback will retry.
          }
        } while (dirty && !disposed);
      } finally {
        refreshing = false;
      }
    })();
  };

  const handleIncomingEvent = (msg) => {
    if (disposed) return;
    const envelope = msg && msg.envelope;
    if (envelope && ["action.applied", "action.reverted", "action.needs_review"].includes(envelope.type)) {
      const seq = envelope.seq;
      if (seq === undefined || seq === null || !state.seenAuditSeqs.has(seq)) {
        if (seq !== undefined && seq !== null) state.seenAuditSeqs.add(seq);
        state.auditEvents = [envelope, ...state.auditEvents].slice(0, MAX_AUDIT_EVENTS);
      }
    }
    scheduleRefresh();
  };

  const connectStreams = () => {
    if (projectStream) projectStream.close();
    if (meStream) meStream.close();
    const initialSeq =
      state.agentsData && typeof state.agentsData.latest_event_seq === "number" && state.agentsData.latest_event_seq > 0
        ? String(state.agentsData.latest_event_seq)
        : "";
    const projectPath = `/wb/projects/${encodeURIComponent(state.selectedProjectId)}/events`;
    projectStream = createEventStream(projectPath, {
      initialLastEventId: initialSeq,
      onEvent: handleIncomingEvent,
      onState: (next) => {
        state.connState = typeof navigator !== "undefined" && navigator.onLine === false ? "offline" : next;
        updateConnBadge();
      },
      onFallbackPoll: () => scheduleRefresh(),
      fallbackPollMs: FALLBACK_POLL_MS,
    });
    meStream = createEventStream("/wb/me/events", {
      initialLastEventId: initialSeq,
      onEvent: () => scheduleRefresh(),
      onFallbackPoll: null,
    });
  };

  const onOnline = () => {
    updateConnBadge();
    scheduleRefresh();
  };
  const onOffline = () => {
    updateConnBadge();
  };
  const onVisibility = () => {
    if (typeof document !== "undefined" && !document.hidden) scheduleRefresh();
  };

  if (typeof window !== "undefined") {
    window.addEventListener("online", onOnline);
    window.addEventListener("offline", onOffline);
  }
  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", onVisibility);
  }

  await loadProjectData(state.selectedProjectId, { rebuildChat: true });
  connectStreams();

  return {
    element: root,
    refresh: scheduleRefresh,
    cleanup: () => {
      disposed = true;
      if (projectStream) projectStream.close();
      if (meStream) meStream.close();
      if (typeof window !== "undefined") {
        window.removeEventListener("online", onOnline);
        window.removeEventListener("offline", onOffline);
      }
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onVisibility);
      }
    },
  };
}
