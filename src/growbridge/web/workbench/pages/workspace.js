// Orca-style three-column multi-bot workspace:
// Left rail: operator/project switcher, pinned Orchestrator, specialist bots with live status dots,
//            and owned chamber thumbnail cards.
// Center pane: Orchestrator overview & conversation (permanently mounted so input focus survives
//              live SSE updates), specialist bot zero-token status card & activity feed, or selected
//              chamber telemetry view.
// Right pane: Needs-you pending decisions, setpoint change audit/revert placeholder, and
//             harness/team status.
import { formatMoney, formatNumber } from "../format.js";
import { labelOr } from "../i18n.js";
import { hrefFor } from "../router.js";
import { createEventStream } from "../sse.js";
import { createChamberPicker } from "../ui/chamber-picker.js";
import { clear, h } from "../ui/dom.js";
import { deviceName, displayName, roleLabel } from "../ui/names.js";
import { errorBox, keyValues, note, showErrors, techDetails, timeText } from "../ui/section.js";
import { conversationSection } from "./conversation.js";
import { inboxCounts, normalizeInbox } from "./inbox.js";
import { chamberLabel, createInspector, renderChamberPane } from "./workspace-governance.js";

const FALLBACK_POLL_MS = 8000;
const MAX_AUDIT_EVENTS = 25;
const MAX_CONVERSATION_ENTRIES = 500;
let pendingFocusProjectId = null;

export function focusWorkspaceChatOnMount(projectId) {
  pendingFocusProjectId = projectId || null;
}

const array = (value) => (Array.isArray(value) ? value : []);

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

function updateRailLists(ctx, state, actions, { leadSlot, botsSlot, chamberPicker }) {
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

  chamberPicker.update();
}

// --- Center pane updatable views -----------------------------------------------------------------

function updateOrchestratorHeader(ctx, state, _actions, { orchHeadSlot, orchOverviewSlot }) {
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

  const summaryLine = ctx.t("ws.orch.summary", {
    rounds: formatNumber(roundsCount, 0, ctx.lang),
    active: formatNumber(activeCount, 0, ctx.lang),
    pending: formatNumber(inboxItems.length, 0, ctx.lang),
    autonomy: autonomyOn ? ctx.t("ws.orch.autonomyOn") : ctx.t("ws.orch.autonomyOff"),
  });

  clear(orchOverviewSlot);
  orchOverviewSlot.append(h("span", { class: "ws-orch-summary-text num", text: summaryLine }));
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

function quickProjectForm(ctx, { formClass, inputClass, buttonClass, rowClass, hidden = false, onCreated }) {
  const input = h("input", {
    class: ["input", inputClass],
    attrs: { type: "text", name: "name", required: true, maxlength: "200", placeholder: ctx.t("ws.quickstart.placeholder"), "aria-label": ctx.t("projects.newName") },
  });
  const submit = h("button", { class: ["button", "button-primary", buttonClass], attrs: { type: "submit" }, text: ctx.t("ws.quickstart.start") });
  const errBox = errorBox();
  const body = rowClass ? [h("div", { class: rowClass }, input, submit), errBox] : [h("div", { class: "ws-quickstart-form" }, input, submit), errBox];
  const form = h("form", { class: formClass, attrs: hidden ? { hidden: true } : {} }, ...body);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const name = input.value.trim();
    if (!name) {
      input.focus();
      return;
    }
    errBox.hidden = true;
    submit.disabled = true;
    try {
      const made = await ctx.api.post("/projects", { name, language: ctx.lang, welcome: true }, { action: ctx.t("projects.create") });
      input.value = "";
      ctx.notify(ctx.t("projects.madeNotice", { name }), "ok");
      await onCreated(made, name);
    } catch (error) {
      showErrors(errBox, error, ctx);
    } finally {
      submit.disabled = false;
    }
  });
  return { form, input, errBox };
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
    const { form } = quickProjectForm(ctx, {
      formClass: "ws-quickstart-wrap",
      inputClass: "ws-quickstart-input",
      buttonClass: "",
      onCreated: (made) => {
        if (made && made.project_id) {
          focusWorkspaceChatOnMount(made.project_id);
          ctx.navigate(hrefFor("workspace", { projectId: made.project_id }));
        } else {
          ctx.reload();
        }
      },
    });
    const card = h("section", { class: "ws-card ws-quickstart-card" }, h("h1", { text: ctx.t("ws.title") }), note(ctx.t("ws.quickstart.lead")), form);
    return { element: h("div", { class: "page ws-empty-page" }, card) };
  }

  const initialProject = projects.find((p) => p.project_id === params.projectId) || projects[0];
  const state = {
    projects,
    selectedProjectId: initialProject.project_id,
    projectDetail: null,
    agentsData: null,
    greenhousesData: [],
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
    chat: null,
    chatHost: h("div", { class: "ws-chat-host" }),
  };

  let projectStream = null;
  let meStream = null;
  let disposed = false;
  let refreshPromise = null;
  let dirty = false;

  // Persistent DOM scaffold: left switcher, Orchestrator chatHost, and right inspector/harness form
  // stay mounted across SSE and polling updates so input focus and dropdown state are preserved.
  const root = h("div", { class: "page workspace-page" });

  const connSlot = h("span", { class: "ws-conn-slot" });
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
    h("div", { class: "ws-top-actions" }, refreshBtn),
  );

  // Left rail: persistent operator/project switcher + inline one-step project creation.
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
  const newToggle = h("button", {
    class: "button button-quiet ws-new-project-toggle",
    attrs: { type: "button", "aria-expanded": "false" },
    text: ctx.t("ws.rail.newProject"),
  });
  let closeQuickCreate = () => {};
  const { form: quickForm, input: quickInput, errBox: quickErr } = quickProjectForm(ctx, {
    formClass: "ws-inline-create",
    inputClass: "ws-inline-create-input",
    buttonClass: "ws-inline-create-btn",
    rowClass: "ws-inline-create-row",
    hidden: true,
    onCreated: async (made, name) => {
      if (disposed) return;
      closeQuickCreate();
      if (made && made.project_id) {
        const created = { project_id: made.project_id, name };
        state.projects = [created, ...state.projects.filter((p) => p.project_id !== made.project_id)];
        const option = h("option", { attrs: { value: made.project_id }, text: displayName(ctx, "project", created) });
        projectSelect.insertBefore(option, projectSelect.firstChild);
        projectSelect.value = made.project_id;
        await actions.selectProject(made.project_id, { focusChat: true });
      }
    },
  });
  closeQuickCreate = () => {
    quickForm.hidden = true;
    newToggle.setAttribute("aria-expanded", "false");
    quickErr.hidden = true;
  };
  newToggle.addEventListener("click", () => {
    const opening = quickForm.hidden;
    quickForm.hidden = !opening;
    newToggle.setAttribute("aria-expanded", opening ? "true" : "false");
    if (opening) {
      quickErr.hidden = true;
      quickInput.focus();
    }
  });
  quickInput.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      closeQuickCreate();
      newToggle.focus();
    }
  });
  const switcher = h(
    "div",
    { class: "ws-rail-block ws-switcher" },
    h("p", { class: "ws-rail-kicker", text: ctx.t("ws.rail.operator") }),
    h("p", { class: "ws-operator-name", text: operatorName }),
    h("div", { class: "ws-project-bar-head" }, h("label", { class: "ws-rail-kicker", text: ctx.t("ws.rail.project") }), newToggle),
    projectSelect,
    quickForm,
  );
  const leadSlot = h("div", { class: "ws-rail-block" });
  const botsSlot = h("div", { class: "ws-rail-block" });
  let chamberPicker = null;
  const railEl = h("aside", { class: "ws-rail", attrs: { "aria-label": ctx.t("ws.rail.bots") } }, switcher, leadSlot, botsSlot);

  // Center pane: persistent Orchestrator pane (keeps chatHost mounted!) + detail pane for bot/chamber.
  const orchHeadSlot = h("header", { class: "ws-pane-head" });
  const orchOverviewSlot = h("div", { class: "ws-orch-summary-bar" });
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
      updateRailLists(ctx, state, actions, { leadSlot, botsSlot, chamberPicker });
      updateCenterPane();
      if (next.kind === "chamber") {
        loadSelectedChamberEnv().then(() => {
          if (!disposed && state.selection.kind === "chamber" && state.selection.id === next.id) {
            updateRailLists(ctx, state, actions, { leadSlot, botsSlot, chamberPicker });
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
    async selectProject(projectId, { focusChat = false } = {}) {
      if (!projectId || projectId === state.selectedProjectId) return;
      state.selectedProjectId = projectId;
      projectSelect.value = projectId;
      state.selection = { kind: "bot", id: "orchestrator" };
      state.auditEvents = [];
      state.seenAuditSeqs = new Set();
      state.chamberEnvByDevice.clear();
      ctx.replaceHash(hrefFor("workspace", { projectId }));
      try {
        await loadProjectData(projectId, { rebuildChat: true });
        if (disposed || state.selectedProjectId !== projectId) return;
        connectStreams();
        if (focusChat && state.chat && typeof state.chat.focusInput === "function") {
          state.chat.focusInput();
        }
      } catch {
        // Leave connection badge / fallback intact if project switch fails transiently.
      }
    },
    refresh() {
      return scheduleRefresh();
    },
    async claimChamber(row) {
      await ctx.api.post("/greenhouses/lock", { greenhouse_ids: [row.id] }, { action: ctx.t("ws.chamber.claim") });
      ctx.notify(ctx.t("ws.chamber.claimed", { name: row.name }), "ok");
      await scheduleRefresh();
      const matched = array(state.agentsData && state.agentsData.chambers).find((c) => c.greenhouse_id === row.id);
      if (matched) {
        actions.select({ kind: "chamber", id: matched.device_id, greenhouseId: matched.greenhouse_id || row.id });
      }
    },
    async releaseChamber(row) {
      const gid = encodeURIComponent(row.id);
      await ctx.api.post(`/greenhouses/${gid}/release`, { plants_removed: true }, { action: ctx.t("ws.chamber.release") });
      ctx.notify(ctx.t("greenhouses.released", { name: row.name }), "ok");
      if (state.selection.kind === "chamber" && state.selection.greenhouseId === row.id) {
        const lead = array(state.agentsData && state.agentsData.agents).find((a) => a.is_lead);
        state.selection = { kind: "bot", id: lead ? lead.role : "orchestrator" };
      }
      await scheduleRefresh();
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

  chamberPicker = createChamberPicker(ctx, state, actions);
  railEl.append(chamberPicker.element);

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
    updateRailLists(ctx, state, actions, { leadSlot, botsSlot, chamberPicker });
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
    const [detail, agents, modelActions, harness, inbox, greenhouses] = await Promise.all([
      ctx.api.get(`/projects/${encoded}`),
      ctx.api.get(`/projects/${encoded}/agents`),
      ctx.api.get(`/projects/${encoded}/model-actions`).catch(() => null),
      ctx.api.get(`/projects/${encoded}/harness`).catch(() => null),
      ctx.api.get("/inbox").catch(() => ({ items: [], truncated: {} })),
      ctx.api.get("/greenhouses").catch(() => null),
    ]);
    if (disposed || state.selectedProjectId !== projectId) return;
    state.projectDetail = detail;
    state.agentsData = agents;
    state.greenhousesData = array(greenhouses && greenhouses.greenhouses);
    const loadedAgents = array(agents && agents.agents);
    const leadAgent = loadedAgents.find((a) => a.is_lead);
    if (
      leadAgent &&
      state.selection.kind === "bot" &&
      !loadedAgents.some((a) => a.role === state.selection.id)
    ) {
      state.selection = { kind: "bot", id: leadAgent.role };
    }
    if (
      state.selection.kind === "chamber" &&
      !array(agents && agents.chambers).some((c) => c.device_id === state.selection.id)
    ) {
      state.selection = { kind: "bot", id: leadAgent ? leadAgent.role : "orchestrator" };
    }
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
    if (refreshPromise) {
      dirty = true;
      return refreshPromise;
    }
    refreshPromise = (async () => {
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
        refreshPromise = null;
      }
    })();
    return refreshPromise;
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
    if (disposed) return;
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
  const shouldFocusChat = Boolean(pendingFocusProjectId && pendingFocusProjectId === state.selectedProjectId);
  if (shouldFocusChat) pendingFocusProjectId = null;

  return {
    element: root,
    refresh: scheduleRefresh,
    onMount: shouldFocusChat ? () => { if (!disposed && state.chat?.focusInput) state.chat.focusInput(); } : undefined,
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
