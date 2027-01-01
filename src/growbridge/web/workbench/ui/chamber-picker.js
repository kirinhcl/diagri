// Left-rail Chamber Picker for the three-column multi-bot workspace:
// Shows all visible chambers with real-time ownership status:
// - Mine: selectable telemetry card (when linked to project) + Release action (with empty-chamber confirmation)
// - Available (free): one-click Claim action calling POST /wb/greenhouses/lock
// - In use (taken): greyed-out read-only indicator, non-selectable
import { ApiError } from "../api.js";
import { labelOr } from "../i18n.js";
import { confirmWithTick } from "./dialog.js";
import { clear, h } from "./dom.js";
import { errorBox, note, showErrors } from "./section.js";
import { chamberLabel, chamberMetrics } from "../pages/workspace-governance.js";

const array = (value) => (Array.isArray(value) ? value : []);

function takenNamesFromError(error) {
  if (!(error instanceof ApiError) || error.code !== "lock_taken") return [];
  const listed = String(error.message || "").split(":")[1] || "";
  return listed
    .split(",")
    .map((id) => id.trim())
    .filter(Boolean);
}

function buildEntries(agentsChambers, greenhouses) {
  const byGhId = new Map();
  for (const row of greenhouses) {
    if (row && row.id) byGhId.set(row.id, row);
  }
  const seenGh = new Set();
  const mine = [];
  const free = [];
  const taken = [];

  for (const chamber of agentsChambers) {
    const gh = chamber.greenhouse_id ? byGhId.get(chamber.greenhouse_id) || null : null;
    if (gh) seenGh.add(gh.id);
    const entry = { kind: "project", chamber, greenhouse: gh };
    if (gh && gh.state === "free") free.push(entry);
    else if (gh && gh.state === "taken") taken.push(entry);
    else mine.push(entry);
  }

  for (const row of greenhouses) {
    if (!row || !row.id || seenGh.has(row.id)) continue;
    if (row.state === "mine") mine.push({ kind: "greenhouse", chamber: null, greenhouse: row });
    else if (row.state === "free") free.push({ kind: "greenhouse", chamber: null, greenhouse: row });
    else taken.push({ kind: "greenhouse", chamber: null, greenhouse: row });
  }

  return [...mine, ...free, ...taken];
}

export function createChamberPicker(ctx, state, actions) {
  const listSlot = h("div", { class: "ws-chamber-picker-list" });
  const statusNote = h("p", { class: "ws-chamber-notice", attrs: { role: "status", hidden: true } });
  const errBox = errorBox();
  const busyIds = new Set();

  const root = h(
    "div",
    { class: "ws-rail-block ws-chamber-picker" },
    h("p", { class: "ws-rail-kicker", text: ctx.t("ws.rail.chambers") }),
    listSlot,
    statusNote,
    errBox,
  );

  function showStatus(text) {
    statusNote.textContent = text || "";
    statusNote.hidden = !text;
  }

  async function onClaim(row) {
    if (!row || !row.id || busyIds.has(row.id)) return;
    errBox.hidden = true;
    showStatus("");
    busyIds.add(row.id);
    update();
    try {
      await actions.claimChamber(row);
    } catch (error) {
      const taken = takenNamesFromError(error);
      if (taken.length) {
        showStatus(ctx.t("ws.chamber.takenMeanwhile", { name: row.name }));
        if (typeof actions.refresh === "function") {
          await actions.refresh().catch(() => {});
        }
      }
      showErrors(errBox, error, ctx);
    } finally {
      busyIds.delete(row.id);
      update();
    }
  }

  async function onRelease(row) {
    if (!row || !row.id || busyIds.has(row.id)) return;
    errBox.hidden = true;
    showStatus("");
    const confirmed = await confirmWithTick(ctx.t, {
      title: ctx.t("greenhouses.releaseTitle", { name: row.name }),
      lines: [ctx.t("greenhouses.releaseLine")],
      tickLabel: ctx.t("greenhouses.releaseTick"),
      confirmLabel: ctx.t("ws.chamber.release"),
    });
    if (!confirmed) return;
    busyIds.add(row.id);
    update();
    try {
      await actions.releaseChamber(row);
    } catch (error) {
      showErrors(errBox, error, ctx);
    } finally {
      busyIds.delete(row.id);
      update();
    }
  }

  function renderProjectChamber(chamber, gh) {
    const active = state.selection.kind === "chamber" && state.selection.id === chamber.device_id;
    const liveEnv = state.chamberEnvByDevice.get(chamber.device_id) || null;
    const metrics = chamberMetrics(ctx, chamber, liveEnv).slice(0, 4);
    const modeKey = chamber.taken_over ? "manual" : chamber.control_mode || "idle";
    const modeLabel = chamber.taken_over ? ctx.t("ws.audit.takenOver") : labelOr(ctx.t, "ws.chamber.mode", modeKey);
    const ownership = gh && gh.state ? gh.state : "project";
    const busy = Boolean(gh && busyIds.has(gh.id));

    const selectBtn = h(
      "button",
      {
        class: ["ws-chamber-card", active ? "ws-item-active" : ""],
        attrs: { type: "button", "aria-pressed": active ? "true" : "false" },
        on: {
          click: () =>
            actions.select({
              kind: "chamber",
              id: chamber.device_id,
              greenhouseId: chamber.greenhouse_id || (gh && gh.id) || null,
            }),
        },
      },
      h(
        "span",
        { class: "ws-chamber-head" },
        h("strong", { text: chamberLabel(ctx, chamber) }),
        h("span", { class: ["ws-mode-tag", `ws-mode-${modeKey}`], text: modeLabel }),
      ),
      h(
        "span",
        { class: "ws-chamber-mini" },
        metrics.map((m) =>
          h("span", { class: "ws-mini-cell" }, h("span", { class: "ws-mini-label", text: m.label }), h("strong", { class: "num", text: m.value })),
        ),
      ),
    );

    let footer = null;
    if (ownership === "mine") {
      footer = h(
        "div",
        { class: "ws-chamber-foot" },
        h("span", { class: "ws-ownership-pill ws-ownership-mine", text: ctx.t("ws.chamber.ownership.mine") }),
        h("button", {
          class: "button button-destructive-quiet ws-chamber-action-btn",
          attrs: {
            type: "button",
            disabled: busy,
            "data-release-greenhouse": gh.id,
            "aria-label": `${ctx.t("ws.chamber.release")}: ${gh.name}`,
          },
          on: { click: () => onRelease(gh) },
          text: busy ? ctx.t("ws.chamber.releasing") : ctx.t("ws.chamber.release"),
        }),
      );
    } else if (ownership === "free") {
      footer = h(
        "div",
        { class: "ws-chamber-foot" },
        h("span", { class: "ws-ownership-pill ws-ownership-free", text: ctx.t("ws.chamber.ownership.free") }),
        h("button", {
          class: "button button-tinted ws-chamber-action-btn",
          attrs: {
            type: "button",
            disabled: busy,
            "data-claim-greenhouse": gh.id,
            "aria-label": `${ctx.t("ws.chamber.claim")}: ${gh.name}`,
          },
          on: { click: () => onClaim(gh) },
          text: busy ? ctx.t("ws.chamber.claiming") : ctx.t("ws.chamber.claim"),
        }),
      );
    } else if (ownership === "taken") {
      const holderLine =
        ctx.me && ctx.me.role === "admin" && gh.holder
          ? h("span", { class: "ws-chamber-holder", text: ctx.t("ws.chamber.holder", { holder: gh.holder }) })
          : null;
      footer = h(
        "div",
        { class: "ws-chamber-foot" },
        h("span", { class: "ws-ownership-pill ws-ownership-taken", text: ctx.t("ws.chamber.ownership.taken") }),
        holderLine,
      );
    }

    return h(
      "li",
      {
        class: [
          "ws-chamber-item",
          active ? "ws-chamber-active" : "",
          ownership === "free" ? "ws-chamber-free" : "",
          ownership === "taken" ? "ws-chamber-taken" : "",
        ],
        attrs: { "data-chamber-state": ownership },
      },
      selectBtn,
      footer,
    );
  }

  function renderGreenhouseRow(row) {
    const busy = busyIds.has(row.id);
    if (row.state === "mine") {
      return h(
        "li",
        { class: "ws-chamber-item", attrs: { "data-chamber-state": "mine" } },
        h(
          "div",
          { class: "ws-chamber-plain-row" },
          h(
            "div",
            { class: "ws-chamber-plain-info" },
            h("span", { class: "ws-chamber-name", text: row.name }),
            h("span", { class: "ws-ownership-pill ws-ownership-mine", text: ctx.t("ws.chamber.ownership.mine") }),
          ),
          h("button", {
            class: "button button-destructive-quiet ws-chamber-action-btn",
            attrs: {
              type: "button",
              disabled: busy,
              "data-release-greenhouse": row.id,
              "aria-label": `${ctx.t("ws.chamber.release")}: ${row.name}`,
            },
            on: { click: () => onRelease(row) },
            text: busy ? ctx.t("ws.chamber.releasing") : ctx.t("ws.chamber.release"),
          }),
        ),
      );
    }

    if (row.state === "free") {
      return h(
        "li",
        { class: "ws-chamber-item ws-chamber-free", attrs: { "data-chamber-state": "free" } },
        h(
          "div",
          { class: "ws-chamber-plain-row" },
          h(
            "div",
            { class: "ws-chamber-plain-info" },
            h("span", { class: "ws-chamber-name", text: row.name }),
            h("span", { class: "ws-ownership-pill ws-ownership-free", text: ctx.t("ws.chamber.ownership.free") }),
          ),
          h("button", {
            class: "button button-tinted ws-chamber-action-btn",
            attrs: {
              type: "button",
              disabled: busy,
              "data-claim-greenhouse": row.id,
              "aria-label": `${ctx.t("ws.chamber.claim")}: ${row.name}`,
            },
            on: { click: () => onClaim(row) },
            text: busy ? ctx.t("ws.chamber.claiming") : ctx.t("ws.chamber.claim"),
          }),
        ),
      );
    }

    const holderLine =
      ctx.me && ctx.me.role === "admin" && row.holder
        ? h("span", { class: "ws-chamber-holder", text: ctx.t("ws.chamber.holder", { holder: row.holder }) })
        : null;

    return h(
      "li",
      {
        class: "ws-chamber-item ws-chamber-taken",
        attrs: { "data-chamber-state": "taken", "aria-disabled": "true" },
      },
      h(
        "div",
        { class: "ws-chamber-plain-row" },
        h(
          "div",
          { class: "ws-chamber-plain-info" },
          h("span", { class: "ws-chamber-name", text: row.name }),
          holderLine,
        ),
        h("span", { class: "ws-ownership-pill ws-ownership-taken", text: ctx.t("ws.chamber.ownership.taken") }),
      ),
    );
  }

  function update() {
    clear(listSlot);
    const agentsChambers = array(state.agentsData && state.agentsData.chambers);
    const greenhouses = array(state.greenhousesData);
    const entries = buildEntries(agentsChambers, greenhouses);

    if (!entries.length) {
      listSlot.append(note(ctx.t("ws.rail.noChambers")));
      return;
    }

    listSlot.append(
      h(
        "ul",
        { class: "ws-chamber-list" },
        entries.map((entry) =>
          entry.kind === "project" ? renderProjectChamber(entry.chamber, entry.greenhouse) : renderGreenhouseRow(entry.greenhouse),
        ),
      ),
    );
  }

  return { element: root, update };
}
