// Orca-style three-column multi-bot workspace:
// Left rail: operator/project switcher, pinned Orchestrator, specialist bots with live status dots,
//            and owned chamber thumbnail cards.
// Center pane: Orchestrator overview & conversation, specialist bot zero-token status card &
//              activity feed, or selected chamber telemetry view.
// Right pane: Needs-you pending decisions, setpoint change audit/revert placeholder, and
//             harness/team status.
import { singleFlight } from "../api.js";
import { formatAge, formatMoney, formatNumber } from "../format.js";
import { labelOr } from "../i18n.js";
import { hrefFor } from "../router.js";
import { createEventStream } from "../sse.js";
import { clear, h } from "../ui/dom.js";
import { deviceName, displayName, nameDetails, roleLabel } from "../ui/names.js";
import { keyValues, note, techDetails, timeText } from "../ui/section.js";
import { statePill } from "../ui/status.js";
import { conversationSection } from "./conversation.js";
import { describe, inboxCounts, inboxTarget, normalizeInbox } from "./inbox.js";

const POLL_SECONDS = 8;
const MAX_AUDIT_EVENTS = 25;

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

function chamberMetrics(ctx, chamber) {
  const sensors = chamber && chamber.latest ? chamber.latest.sensors : null;
  return [
    { label: ctx.t("ws.chamber.temp"), value: formatMetric(sensorValue(sensors, ["temperature_c", "temperature", "air_temperature_c"]), 1, " °C", ctx.lang) },
    { label: ctx.t("ws.chamber.rh"), value: formatMetric(sensorValue(sensors, ["humidity_percent", "humidity", "rh_percent"]), 0, " %", ctx.lang) },
    { label: ctx.t("ws.chamber.vpd"), value: formatMetric(sensorValue(sensors, ["vpd_kpa", "vpd"]), 2, " kPa", ctx.lang) },
    { label: ctx.t("ws.chamber.ppfd"), value: formatMetric(sensorValue(sensors, ["ppfd_umol_m2_s", "ppfd"]), 0, " µmol", ctx.lang) },
    { label: ctx.t("ws.chamber.co2"), value: formatMetric(sensorValue(sensors, ["co2_ppm", "co2"]), 0, " ppm", ctx.lang) },
    { label: ctx.t("ws.chamber.soil"), value: formatMetric(sensorValue(sensors, ["soil_temperature_c", "soil_temp"]), 1, " °C", ctx.lang) },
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

// --- Left rail -----------------------------------------------------------------------------------

function renderRail(ctx, state, actions) {
  const { projects, selectedProjectId, agentsData, selection } = state;
  const operator = (ctx.me && ctx.me.operator) || "";

  const projectSelect = h(
    "select",
    {
      class: "input ws-project-select",
      attrs: { "aria-label": ctx.t("ws.rail.project") },
      on: { change: (event) => actions.selectProject(event.target.value) },
    },
    projects.length
      ? projects.map((item) =>
          h("option", {
            attrs: { value: item.project_id, selected: item.project_id === selectedProjectId },
            text: displayName(ctx, "project", item),
          }),
        )
      : [h("option", { attrs: { value: "" }, text: ctx.t("ws.rail.noProjects") })],
  );

  const switcher = h(
    "div",
    { class: "ws-rail-block ws-switcher" },
    h("p", { class: "ws-rail-kicker", text: ctx.t("ws.rail.operator") }),
    h("p", { class: "ws-operator-name", text: operator || ctx.t("common.unknown") }),
    h("label", { class: "ws-rail-kicker", text: ctx.t("ws.rail.project") }),
    projectSelect,
  );

  const agents = array(agentsData && agentsData.agents);
  const lead = agents.find((a) => a.is_lead) || agents[0] || null;
  const specialists = agents.filter((a) => a !== lead);

  const makeBotItem = (agent, isLead) => {
    const active = selection.kind === "bot" && selection.id === agent.role;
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
  };

  const leadBlock = lead
    ? h("div", { class: "ws-rail-block" }, h("p", { class: "ws-rail-kicker", text: ctx.t("ws.rail.orchestrator") }), h("ul", { class: "ws-bot-list" }, makeBotItem(lead, true)))
    : null;

  const botsBlock = h(
    "div",
    { class: "ws-rail-block" },
    h("p", { class: "ws-rail-kicker", text: ctx.t("ws.rail.bots") }),
    h("ul", { class: "ws-bot-list" }, specialists.map((agent) => makeBotItem(agent, false))),
  );

  const chambers = array(agentsData && agentsData.chambers);
  const chamberCards = chambers.length
    ? h(
        "ul",
        { class: "ws-chamber-list" },
        chambers.map((chamber) => {
          const active = selection.kind === "chamber" && selection.id === chamber.device_id;
          const metrics = chamberMetrics(ctx, chamber).slice(0, 4);
          const modeLabel = labelOr(ctx.t, "ws.chamber.mode", chamber.control_mode || "idle");
          return h(
            "li",
            {},
            h(
              "button",
              {
                class: ["ws-chamber-card", active ? "ws-item-active" : ""],
                attrs: { type: "button", "aria-pressed": active ? "true" : "false" },
                on: { click: () => actions.select({ kind: "chamber", id: chamber.device_id }) },
              },
              h(
                "span",
                { class: "ws-chamber-head" },
                h("strong", { text: chamberLabel(ctx, chamber) }),
                h("span", { class: ["ws-mode-tag", `ws-mode-${chamber.control_mode || "idle"}`], text: modeLabel }),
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

  const chambersBlock = h("div", { class: "ws-rail-block" }, h("p", { class: "ws-rail-kicker", text: ctx.t("ws.rail.chambers") }), chamberCards);

  return h("aside", { class: "ws-rail", attrs: { "aria-label": ctx.t("ws.rail.bots") } }, switcher, leadBlock, botsBlock, chambersBlock);
}

// --- Center pane ---------------------------------------------------------------------------------

function renderOrchestratorPane(ctx, state, actions) {
  const { projectDetail, agentsData, inboxData, chatHost } = state;
  const agents = array(agentsData && agentsData.agents);
  const activeCount = agents.filter((a) => a.state === "working" || a.state === "queued").length;
  const inboxItems = normalizeInbox(inboxData).items.filter((item) => !item.project_id || item.project_id === state.selectedProjectId);
  const roundsCount = array(projectDetail && projectDetail.rounds).length;
  const autonomyOn = Boolean(agentsData && agentsData.harness && agentsData.harness.autonomy_switch_on);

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

  const head = h(
    "header",
    { class: "ws-pane-head" },
    h("div", {}, h("h2", { text: roleLabel(ctx.t, "orchestrator") }), h("p", { class: "ws-pane-sub", text: displayName(ctx, "project", projectDetail) })),
    projectDetail
      ? h("a", { class: "button button-quiet", attrs: { href: hrefFor("project", { projectId: projectDetail.project_id }) }, text: ctx.t("ws.orch.openProject") })
      : null,
  );

  return h(
    "section",
    { class: "ws-pane ws-center-inner" },
    head,
    h("div", { class: "ws-card" }, h("h3", { text: ctx.t("ws.orch.overview") }), summary, collabPills),
    h("div", { class: "ws-card ws-chat-wrap" }, chatHost),
  );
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
        on: { click: () => actions.select({ kind: "bot", id: "orchestrator" }) },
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

function renderChamberPane(ctx, chamber) {
  const metrics = chamberMetrics(ctx, chamber);
  const modeLabel = labelOr(ctx.t, "ws.chamber.mode", chamber.control_mode || "idle");
  const freshness =
    chamber.latest && typeof chamber.latest.age_seconds === "number"
      ? ctx.t("ws.chamber.freshness", { age: formatAge(ctx.t, chamber.latest.age_seconds) })
      : ctx.t("ws.chamber.noReading");

  const links = h(
    "div",
    { class: "ws-chamber-links" },
    h("a", { class: "button button-quiet", attrs: { href: hrefFor("environment") }, text: ctx.t("ws.chamber.openEnv") }),
    chamber.stage_id
      ? h("a", { class: "button button-primary", attrs: { href: hrefFor("stage", { stageId: chamber.stage_id }) }, text: ctx.t("ws.chamber.openStage") })
      : null,
  );

  const details = techDetails(ctx.t, [
    [ctx.t("stage.review.device"), chamber.device_id],
    ...(chamber.stage_id ? [[ctx.t("tech.id.stage_id"), chamber.stage_id]] : []),
  ]);

  return h(
    "section",
    { class: "ws-pane ws-center-inner" },
    h(
      "header",
      { class: "ws-pane-head" },
      h("div", {}, h("h2", { text: chamberLabel(ctx, chamber) }), h("p", { class: "ws-pane-sub", text: freshness })),
      h("span", { class: ["ws-mode-tag", `ws-mode-${chamber.control_mode || "idle"}`], text: modeLabel }),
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
      chamber.stage_state ? h("p", { class: "ws-stage-line" }, statePill(ctx.t, chamber.stage_state)) : null,
      links,
      details,
    ),
  );
}

// --- Right governance & harness inspector --------------------------------------------------------

function renderRightPane(ctx, state, actions) {
  const { rightTab, inboxData, auditEvents, agentsData } = state;

  const tabs = [
    ["all", ctx.t("ws.right.tabAll")],
    ["needs", ctx.t("ws.right.tabNeeds")],
    ["audit", ctx.t("ws.right.tabAudit")],
    ["harness", ctx.t("ws.right.tabHarness")],
  ];

  const tabBar = h(
    "div",
    { class: "ws-tabbar", attrs: { role: "tablist" } },
    tabs.map(([id, label]) =>
      h("button", {
        class: ["ws-tab", rightTab === id ? "ws-tab-active" : ""],
        attrs: { type: "button", role: "tab", "aria-selected": rightTab === id ? "true" : "false" },
        on: { click: () => actions.setRightTab(id) },
        text: label,
      }),
    ),
  );

  const show = (id) => rightTab === "all" || rightTab === id;

  // 1. Needs you
  const normalized = normalizeInbox(inboxData);
  const needsItems = normalized.items.slice(0, 8);
  const needsSection = show("needs")
    ? h(
        "section",
        { class: "ws-card ws-inspector-card" },
        h(
          "div",
          { class: "ws-card-head" },
          h("h3", { text: ctx.t("ws.needs.title") }),
          h("span", { class: "ws-badge", text: String(normalized.items.length) }),
        ),
        needsItems.length
          ? h(
              "ul",
              { class: "ws-needs-list" },
              needsItems.map((item) => {
                const desc = describe(ctx, item);
                const href = inboxTarget(item);
                const titleText = typeof desc.title === "string" ? desc.title : desc.plain || labelOr(ctx.t, "inbox.kind", item.kind);
                const body = h("span", { class: "ws-needs-body" }, h("strong", { text: titleText }), desc.pill);
                return h("li", {}, href ? h("a", { class: "ws-needs-item", attrs: { href } }, body) : h("div", { class: "ws-needs-item" }, body));
              }),
            )
          : note(ctx.t("ws.needs.empty")),
        h("p", { class: "ws-card-foot" }, h("a", { class: "text-link", attrs: { href: hrefFor("inbox") }, text: ctx.t("ws.needs.openInbox") })),
      )
    : null;

  // 2. Setpoint change audit & revert placeholder
  const chambers = array(agentsData && agentsData.chambers);
  const controlStrip = chambers.length
    ? h(
        "div",
        { class: "ws-control-strip" },
        h("p", { class: "ws-rail-kicker", text: ctx.t("ws.audit.controlStrip") }),
        h(
          "ul",
          { class: "ws-control-list" },
          chambers.map((c) =>
            h(
              "li",
              { class: "ws-control-row" },
              h("span", { text: chamberLabel(ctx, c) }),
              h("span", { class: ["ws-mode-tag", `ws-mode-${c.control_mode || "idle"}`], text: labelOr(ctx.t, "ws.chamber.mode", c.control_mode || "idle") }),
            ),
          ),
        ),
      )
    : null;

  const auditList = auditEvents.length
    ? h(
        "ul",
        { class: "ws-audit-list" },
        auditEvents.map((ev) => {
          const statusKey = ev.type === "action.reverted" ? "reverted" : ev.type === "action.needs_review" ? "needs_review" : "applied";
          const statusLabel = labelOr(ctx.t, "ws.audit.status", statusKey);
          const payload = ev.payload || {};
          const summary = payload.rationale || payload.summary || statusLabel;
          return h(
            "li",
            { class: "ws-audit-item" },
            h(
              "div",
              { class: "ws-card-head" },
              h("span", { class: "ws-audit-status", text: statusLabel }),
              h("span", { class: "ws-action-time", text: timeText(ctx, ev.at) }),
            ),
            h("p", { class: "ws-audit-summary", text: String(summary) }),
            h("button", { class: "button button-quiet ws-revert-btn", attrs: { type: "button", disabled: true }, text: ctx.t("ws.audit.revertPlaceholder") }),
          );
        }),
      )
    : note(ctx.t("ws.audit.empty"));

  const auditSection = show("audit")
    ? h(
        "section",
        { class: "ws-card ws-inspector-card" },
        h("h3", { text: ctx.t("ws.audit.title") }),
        controlStrip,
        note(ctx.t("ws.audit.placeholder")),
        auditList,
      )
    : null;

  // 3. Harness & team status
  const harness = (agentsData && agentsData.harness) || {};
  const teamSpec = (agentsData && agentsData.team_spec) || "classic-5";
  const harnessRows = [
    [ctx.t("ws.harness.name"), labelOr(ctx.t, "ws.harness.name", harness.name || "builtin")],
    [ctx.t("ws.harness.team"), labelOr(ctx.t, "ws.harness.team", teamSpec)],
    [ctx.t("ws.harness.mode"), labelOr(ctx.t, "ws.harness.mode", harness.mode || "single_queue")],
    [ctx.t("ws.harness.level"), labelOr(ctx.t, "ws.harness.level", harness.autonomy_level || "L0")],
    [ctx.t("ws.orch.autonomy"), harness.autonomy_switch_on ? ctx.t("ws.orch.autonomyOn") : ctx.t("ws.orch.autonomyOff")],
  ];

  const harnessSection = show("harness")
    ? h(
        "section",
        { class: "ws-card ws-inspector-card" },
        h("h3", { text: ctx.t("ws.harness.title") }),
        keyValues(harnessRows),
        note(ctx.t("ws.harness.switchNote")),
      )
    : null;

  return h("aside", { class: "ws-inspector", attrs: { "aria-label": ctx.t("ws.needs.title") } }, tabBar, needsSection, auditSection, harnessSection);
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
    inboxData: inboxPayload,
    conversationEntries: [],
    auditEvents: [],
    selection: { kind: "bot", id: "orchestrator" },
    rightTab: "all",
    connState: "connecting",
    darkTheme: false,
    chat: null,
    chatHost: h("div", { class: "ws-chat-host" }),
  };

  let projectStream = null;
  let meStream = null;
  let disposed = false;

  const root = h("div", { class: "page workspace-page" });
  const topStrip = h("div", { class: "ws-topstrip" });
  const grid = h("div", { class: "ws-grid" });
  root.append(topStrip, grid);

  const renderTopStrip = () => {
    clear(topStrip);
    const titleGroup = h("div", { class: "ws-top-title" }, h("h1", { text: ctx.t("ws.title") }), connBadgeView(ctx, state.connState));
    const themeBtn = h("button", {
      class: "button button-quiet",
      attrs: { type: "button" },
      text: state.darkTheme ? ctx.t("ws.themeLight") : ctx.t("ws.themeDark"),
      on: {
        click: () => {
          state.darkTheme = !state.darkTheme;
          root.className = state.darkTheme ? "page workspace-page ws-dark" : "page workspace-page";
          renderTopStrip();
        },
      },
    });
    const refreshBtn = h("button", {
      class: "button button-quiet",
      attrs: { type: "button" },
      text: ctx.t("ws.refresh"),
      on: { click: () => refreshAll() },
    });
    topStrip.append(titleGroup, h("div", { class: "ws-top-actions" }, themeBtn, refreshBtn));
  };

  const renderGrid = () => {
    clear(grid);
    const rail = renderRail(ctx, state, actions);
    let center;
    if (state.selection.kind === "chamber") {
      const chamber = array(state.agentsData && state.agentsData.chambers).find((c) => c.device_id === state.selection.id);
      center = chamber ? renderChamberPane(ctx, chamber) : renderOrchestratorPane(ctx, state, actions);
    } else {
      const agent = array(state.agentsData && state.agentsData.agents).find((a) => a.role === state.selection.id);
      if (agent && !agent.is_lead) center = renderBotPane(ctx, state, agent, actions);
      else center = renderOrchestratorPane(ctx, state, actions);
    }
    const right = renderRightPane(ctx, state, actions);
    grid.append(rail, h("div", { class: "ws-center" }, center), right);
  };

  const redraw = () => {
    if (disposed) return;
    renderTopStrip();
    renderGrid();
  };

  const mountChatForProject = async () => {
    if (!state.projectDetail) return;
    clear(state.chatHost);
    state.chat = conversationSection(ctx, state.projectDetail);
    state.chatHost.append(state.chat.element);
    await state.chat.refresh();
  };

  const loadProjectData = async (projectId, { rebuildChat = false } = {}) => {
    const encoded = encodeURIComponent(projectId);
    const [detail, agents, conv, inbox] = await Promise.all([
      ctx.api.get(`/projects/${encoded}`),
      ctx.api.get(`/projects/${encoded}/agents`),
      ctx.api.get(`/projects/${encoded}/conversation?after=0`).catch(() => ({ entries: [] })),
      ctx.api.get("/inbox").catch(() => ({ items: [], truncated: {} })),
    ]);
    if (disposed || state.selectedProjectId !== projectId) return;
    state.projectDetail = detail;
    state.agentsData = agents;
    state.conversationEntries = array(conv && conv.entries);
    state.inboxData = inbox;
    ctx.setCounts(inboxCounts(inbox));
    if (rebuildChat || !state.chat) {
      await mountChatForProject();
    } else if (state.chat) {
      await state.chat.refresh();
    }
    redraw();
  };

  const refreshAll = singleFlight(async () => {
    if (disposed) return;
    await loadProjectData(state.selectedProjectId, { rebuildChat: false });
  });

  const handleIncomingEvent = (msg) => {
    if (disposed) return;
    const envelope = msg && msg.envelope;
    if (envelope && ["action.applied", "action.reverted", "action.needs_review"].includes(envelope.type)) {
      state.auditEvents = [envelope, ...state.auditEvents].slice(0, MAX_AUDIT_EVENTS);
    }
    refreshAll();
  };

  const connectStreams = () => {
    if (projectStream) projectStream.close();
    if (meStream) meStream.close();
    const projectPath = `/wb/projects/${encodeURIComponent(state.selectedProjectId)}/events`;
    projectStream = createEventStream(projectPath, {
      onEvent: handleIncomingEvent,
      onState: (next) => {
        state.connState = typeof navigator !== "undefined" && navigator.onLine === false ? "offline" : next;
        renderTopStrip();
      },
      onFallbackPoll: () => refreshAll(),
    });
    meStream = createEventStream("/wb/me/events", {
      onEvent: () => refreshAll(),
      onFallbackPoll: null,
    });
  };

  const actions = {
    select(next) {
      state.selection = next;
      renderGrid();
    },
    setRightTab(tab) {
      state.rightTab = tab;
      renderGrid();
    },
    async selectProject(projectId) {
      if (!projectId || projectId === state.selectedProjectId) return;
      state.selectedProjectId = projectId;
      state.selection = { kind: "bot", id: "orchestrator" };
      state.auditEvents = [];
      ctx.replaceHash(hrefFor("workspace", { projectId }));
      await loadProjectData(projectId, { rebuildChat: true });
      connectStreams();
    },
  };

  await loadProjectData(state.selectedProjectId, { rebuildChat: true });
  connectStreams();

  return {
    element: root,
    refresh: refreshAll,
    pollSeconds: POLL_SECONDS,
    cleanup: () => {
      disposed = true;
      if (projectStream) projectStream.close();
      if (meStream) meStream.close();
    },
  };
}
