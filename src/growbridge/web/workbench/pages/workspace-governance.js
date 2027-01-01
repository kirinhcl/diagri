// Right governance & harness inspector for the three-column multi-bot workspace:
// - Needs-you inbox slice
// - Live L2 AI setpoint audit log, 30-min undo countdown, 8-item unreviewed counter,
//   one-click operator undo (with conflict force-undo), approve/veto review, protocol
//   deviation approval, and atomic chamber human takeover / handback
// - Persistent Harness / TeamSpec / Authority tier switcher (keeps select focus across SSE updates)
import { formatAge, formatNumber } from "../format.js";
import { labelOr } from "../i18n.js";
import { hrefFor } from "../router.js";
import { clear, h } from "../ui/dom.js";
import { deviceName, roleLabel } from "../ui/names.js";
import { errorBox, keyValues, note, showErrors, techDetails, timeText } from "../ui/section.js";
import { createSegmentedControl } from "../ui/segmented.js";
import { statePill } from "../ui/status.js";
import { describe, inboxTarget, normalizeInbox } from "./inbox.js";

const array = (value) => (Array.isArray(value) ? value : []);

const KNOWN_VARS = new Set([
  "air.temperature",
  "air.humidity",
  "air.co2",
  "light.ppfd",
  "light.spectrum.red",
  "light.spectrum.blue",
  "light.spectrum.far_red",
  "light.spectrum.white",
  "irrigation.volume_ml",
  "actuator.exhaust",
  "actuator.fan",
]);

function varLabel(ctx, variable) {
  return labelOr(ctx.t, "ws.audit.var", KNOWN_VARS.has(variable) ? variable : "other");
}

export function chamberLabel(ctx, chamber) {
  if (!chamber) return ctx.t("common.unknown");
  if (chamber.name && chamber.name !== chamber.device_id) return chamber.name;
  return deviceName(ctx.t, chamber.device_id);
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

export function chamberMetrics(ctx, chamber, liveEnv = null) {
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

export function renderChamberPane(ctx, chamber, liveEnv) {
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

function formatNum(value, lang) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return formatNumber(value, Math.abs(value) < 10 ? 2 : 1, lang);
}

function isFocusedInside(container) {
  if (typeof document === "undefined" || !container) return false;
  let active = document.activeElement;
  while (active) {
    if (active === container) return true;
    active = active.parentNode;
  }
  return false;
}

function statusKeyForAction(action) {
  if (action.review_state === "reverted" || action.reverted_by_action_id) return "reverted";
  if (action.review_state === "pending_review") return "needs_review";
  if (action.review_state === "approved") return "approved";
  if (action.review_state === "vetoed") return "vetoed";
  if (["applied", "reverted", "pending", "rejected", "unknown"].includes(action.state)) {
    return action.state;
  }
  return "applied";
}

function optionText(ctx, prefix, value) {
  const key = `${prefix}.${value}`;
  const translated = ctx.t(key);
  return translated && translated !== key ? translated : value;
}

export function createInspector(ctx, state, actions) {
  const needsCard = h("section", { class: "ws-card ws-inspector-card" });
  const auditCard = h("section", { class: "ws-card ws-inspector-card" });
  const harnessCard = h("section", { class: "ws-card ws-inspector-card" });

  // Persistent Harness switcher form: Apple Segmented Controls (2–5 options) synced 2-way with
  // persistent <select> elements so focus and unsaved selections survive live SSE refreshes.
  const harnessKvSlot = h("div");
  const harnessErrBox = errorBox();
  const harnessMsg = h("p", { class: "ws-harness-status", attrs: { hidden: true } });
  const teamSelect = h("select", {
    class: "input ws-harness-team-select",
    attrs: { "aria-label": ctx.t("ws.harness.team") },
  });
  const harnessSelect = h("select", {
    class: "input ws-harness-name-select",
    attrs: { "aria-label": ctx.t("ws.harness.name") },
  });
  const levelSelect = h("select", {
    class: "input ws-harness-level-select",
    attrs: { "aria-label": ctx.t("ws.harness.level") },
  });
  let harnessDirty = false;
  let lastHarnessProjectId = null;

  const markDirty = () => {
    harnessDirty = true;
    harnessMsg.hidden = true;
  };

  const teamSegmented = createSegmentedControl({
    label: ctx.t("ws.harness.team"),
    name: "team_spec",
    onChange: (value) => {
      teamSelect.value = value;
      markDirty();
    },
  });
  const harnessSegmented = createSegmentedControl({
    label: ctx.t("ws.harness.name"),
    name: "harness",
    onChange: (value) => {
      harnessSelect.value = value;
      markDirty();
    },
  });
  const levelSegmented = createSegmentedControl({
    label: ctx.t("ws.harness.level"),
    name: "authority_level",
    onChange: (value) => {
      levelSelect.value = value;
      markDirty();
    },
  });

  const pairs = [
    [teamSelect, teamSegmented],
    [harnessSelect, harnessSegmented],
    [levelSelect, levelSegmented],
  ];
  for (const [sel, seg] of pairs) {
    sel.addEventListener("change", () => {
      seg.setValue(sel.value);
      markDirty();
    });
  }

  const applyBtn = h("button", {
    class: "button button-primary ws-harness-apply",
    attrs: { type: "submit" },
    text: ctx.t("ws.harness.apply"),
  });
  const harnessForm = h(
    "form",
    { class: "ws-harness-form" },
    h("div", { class: "ws-harness-field" }, h("span", { class: "ws-harness-field-label", text: ctx.t("ws.harness.team") }), teamSegmented.element, teamSelect),
    h("div", { class: "ws-harness-field" }, h("span", { class: "ws-harness-field-label", text: ctx.t("ws.harness.name") }), harnessSegmented.element, harnessSelect),
    h("div", { class: "ws-harness-field" }, h("span", { class: "ws-harness-field-label", text: ctx.t("ws.harness.level") }), levelSegmented.element, levelSelect),
    applyBtn,
    harnessMsg,
    harnessErrBox,
  );
  harnessForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    harnessErrBox.hidden = true;
    harnessMsg.hidden = true;
    applyBtn.disabled = true;
    for (const [, seg] of pairs) seg.setDisabled(true);
    try {
      await actions.updateHarness({
        team_spec: teamSelect.value,
        harness: harnessSelect.value,
        authority_level: levelSelect.value,
      });
      harnessDirty = false;
      harnessMsg.textContent = ctx.t("ws.harness.saved");
      harnessMsg.hidden = false;
    } catch (error) {
      showErrors(harnessErrBox, error, ctx);
    } finally {
      applyBtn.disabled = false;
      for (const [, seg] of pairs) seg.setDisabled(false);
    }
  });
  const harnessReadOnlyNote = note(ctx.t("ws.harness.readOnly"));
  harnessReadOnlyNote.hidden = true;
  harnessCard.append(
    h("h3", { text: ctx.t("ws.harness.title") }),
    harnessKvSlot,
    harnessForm,
    harnessReadOnlyNote,
  );

  // Persistent error box & conflict map for audit actions
  const auditErrBox = errorBox();
  const auditBodySlot = h("div");
  auditCard.append(auditBodySlot, auditErrBox);
  const undoConflicts = new Map(); // action_id -> { current, expected, previous }

  const root = h("div", { class: "ws-inspector-sections" }, needsCard, auditCard, harnessCard);

  function syncControlOptions(selectEl, segmented, values, prefix, selectedValue) {
    const existing = [...selectEl.children].map((opt) => opt.getAttribute("value"));
    if (existing.length !== values.length || existing.some((v, i) => v !== values[i])) {
      clear(selectEl);
      for (const val of values) {
        selectEl.append(
          h("option", {
            attrs: { value: val, selected: val === selectedValue },
            text: optionText(ctx, prefix, val),
          }),
        );
      }
    }
    if (selectedValue && values.includes(selectedValue)) {
      selectEl.value = selectedValue;
    }
    const items = values.map((val) => ({ value: val, label: optionText(ctx, prefix, val) }));
    const usingSegmented = segmented.setOptions(items, selectEl.value);
    selectEl.classList.toggle("sr-only", usingSegmented);
    if (usingSegmented) {
      selectEl.setAttribute("tabindex", "-1");
      selectEl.setAttribute("aria-hidden", "true");
    } else {
      selectEl.removeAttribute("tabindex");
      selectEl.removeAttribute("aria-hidden");
    }
  }

  function renderNeeds() {
    const normalized = normalizeInbox(state.inboxData);
    const needsItems = normalized.items.slice(0, 8);
    clear(needsCard);
    needsCard.append(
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
              const titleText =
                typeof desc.title === "string" ? desc.title : desc.plain || labelOr(ctx.t, "inbox.kind", item.kind);
              const body = h("span", { class: "ws-needs-body" }, h("strong", { text: titleText }), desc.pill);
              return h("li", {}, href ? h("a", { class: "ws-needs-item", attrs: { href } }, body) : h("div", { class: "ws-needs-item" }, body));
            }),
          )
        : note(ctx.t("ws.needs.empty")),
      h("p", { class: "ws-card-foot" }, h("a", { class: "text-link", attrs: { href: hrefFor("inbox") }, text: ctx.t("ws.needs.openInbox") })),
    );
  }

  function renderChamberControlRow(chamber, govRow) {
    const takenOver = Boolean((govRow && govRow.taken_over) || chamber.taken_over);
    const canTakeover = Boolean(govRow && govRow.can_takeover);
    const modeKey = takenOver ? "manual" : chamber.control_mode || "idle";
    const modeLabel = takenOver ? ctx.t("ws.audit.takenOver") : labelOr(ctx.t, "ws.chamber.mode", modeKey);
    const btn = canTakeover
      ? h("button", {
          class: ["button", takenOver ? "button-tinted" : "button-destructive", "ws-revert-btn"],
          attrs: { type: "button", "data-takeover-device": chamber.device_id },
          text: takenOver ? ctx.t("ws.audit.handback") : ctx.t("ws.audit.takeover"),
          on: {
            click: async () => {
              auditErrBox.hidden = true;
              try {
                if (takenOver) await actions.chamberHandback(chamber.device_id);
                else await actions.chamberTakeover(chamber.device_id);
              } catch (error) {
                showErrors(auditErrBox, error, ctx);
              }
            },
          },
        })
      : null;
    return h(
      "li",
      { class: "ws-control-row" },
      h("span", { text: chamberLabel(ctx, chamber) }),
      h(
        "span",
        { class: "ws-control-actions" },
        h("span", { class: ["ws-mode-tag", `ws-mode-${modeKey}`], text: modeLabel }),
        btn,
      ),
    );
  }

  function renderActionItem(action) {
    const statusKey = statusKeyForAction(action);
    const statusLabel = labelOr(ctx.t, "ws.audit.status", statusKey);
    const deltaText = `${varLabel(ctx, action.target_key)}: ${formatNum(action.previous_value, ctx.lang)} → ${formatNum(
      action.applied_value ?? action.target_value,
      ctx.lang,
    )}`;
    const tags = [h("span", { class: "ws-audit-status", text: statusLabel })];
    if (action.out_of_scope && action.review_state === "pending_review") {
      tags.push(h("span", { class: ["pill", "pill-onsite"], text: ctx.t("ws.audit.outOfScope") }));
    }
    if (action.is_treatment_factor) {
      tags.push(h("span", { class: ["pill", "pill-waiting"], text: ctx.t("ws.audit.treatmentFactor") }));
    }
    const windowLine =
      action.undo_window_until !== null && action.undo_window_until !== undefined
        ? h("p", {
            class: "ws-audit-window",
            text:
              action.within_undo_window && typeof action.undo_remaining_seconds === "number"
                ? ctx.t("ws.audit.undoRemaining", { age: formatAge(ctx.t, action.undo_remaining_seconds) })
                : ctx.t("ws.audit.undoExpired"),
          })
        : null;

    const buttons = [];
    const conflict = undoConflicts.get(action.action_id);
    if (action.can_undo) {
      buttons.push(
        h("button", {
          class: ["button", conflict ? "button-destructive" : "button-quiet", "ws-revert-btn"],
          attrs: { type: "button", "data-undo-action": action.action_id },
          text: conflict ? ctx.t("ws.audit.forceUndo") : ctx.t("ws.audit.undo"),
          on: {
            click: async () => {
              auditErrBox.hidden = true;
              try {
                await actions.undoAction(action.action_id, { force: Boolean(conflict) });
                undoConflicts.delete(action.action_id);
              } catch (error) {
                if (error && error.reason === "device_differs_from_run_sheet" && error.params && Array.isArray(error.params.diffs) && error.params.diffs[0]) {
                  undoConflicts.set(action.action_id, error.params.diffs[0]);
                  renderAudit();
                  return;
                }
                showErrors(auditErrBox, error, ctx);
              }
            },
          },
        }),
      );
    }
    if (action.can_review) {
      buttons.push(
        h("button", {
          class: "button button-tinted ws-revert-btn",
          attrs: { type: "button", "data-review-approve": action.action_id },
          text: ctx.t("ws.audit.approve"),
          on: {
            click: async () => {
              auditErrBox.hidden = true;
              try {
                await actions.reviewAction(action.action_id, "approve");
              } catch (error) {
                showErrors(auditErrBox, error, ctx);
              }
            },
          },
        }),
        h("button", {
          class: "button button-destructive-quiet ws-revert-btn",
          attrs: { type: "button", "data-review-veto": action.action_id },
          text: ctx.t("ws.audit.veto"),
          on: {
            click: async () => {
              auditErrBox.hidden = true;
              try {
                await actions.reviewAction(action.action_id, "veto");
              } catch (error) {
                showErrors(auditErrBox, error, ctx);
              }
            },
          },
        }),
      );
    }

    const conflictNote = conflict
      ? note(
          ctx.t("ws.audit.undoConflict", {
            current: formatNum(conflict.current, ctx.lang),
            expected: formatNum(conflict.expected, ctx.lang),
            previous: formatNum(conflict.previous, ctx.lang),
          }),
        )
      : null;

    return h(
      "li",
      { class: "ws-audit-item" },
      h(
        "div",
        { class: "ws-card-head" },
        h("span", { class: "ws-audit-tags" }, ...tags),
        h("span", { class: "ws-action-time", text: timeText(ctx, action.created_at) }),
      ),
      h("p", { class: "ws-audit-delta", text: deltaText }),
      h("p", { class: "ws-audit-summary", text: `${roleLabel(ctx.t, action.role)} · ${action.reason}` }),
      windowLine,
      conflictNote,
      buttons.length ? h("div", { class: "ws-audit-actions" }, ...buttons) : null,
      techDetails(ctx.t, [
        [ctx.t("tech.id.id"), action.action_id],
        ...(action.device_id ? [[ctx.t("stage.review.device"), action.device_id]] : []),
      ]),
    );
  }

  function renderAudit() {
    const modelActions = state.modelActionsData;
    const chambers = array(state.agentsData && state.agentsData.chambers);
    const govByDevice = new Map(array(modelActions && modelActions.chambers).map((c) => [c.device_id, c]));
    const unreviewed = modelActions ? modelActions.unreviewed_out_of_scope_count || 0 : 0;
    const maxUnreviewed = modelActions ? modelActions.max_unreviewed_out_of_scope || 8 : 8;
    const paused = Boolean(modelActions && modelActions.out_of_scope_paused);
    const realActions = array(modelActions && modelActions.actions);
    const deviations = array(modelActions && modelActions.deviations).filter((d) => !d.approved_at);

    const head = h(
      "div",
      { class: "ws-card-head" },
      h("h3", { text: ctx.t("ws.audit.title") }),
      h("span", { class: "ws-badge", text: ctx.t("ws.audit.unreviewedBadge", { count: unreviewed, max: maxUnreviewed }) }),
    );

    const controlStrip = chambers.length
      ? h(
          "div",
          { class: "ws-control-strip" },
          h("p", { class: "ws-rail-kicker", text: ctx.t("ws.audit.controlStrip") }),
          h(
            "ul",
            { class: "ws-control-list" },
            chambers.map((c) => renderChamberControlRow(c, govByDevice.get(c.device_id))),
          ),
        )
      : null;

    const pausedBanner = paused ? note(ctx.t("ws.audit.pausedNotice")) : null;

    let listEl;
    if (realActions.length) {
      listEl = h("ul", { class: "ws-audit-list" }, realActions.slice(0, 20).map((a) => renderActionItem(a)));
    } else if (state.auditEvents.length) {
      listEl = h(
        "ul",
        { class: "ws-audit-list" },
        state.auditEvents.map((ev) => {
          const statusKey =
            ev.type === "action.reverted" ? "reverted" : ev.type === "action.needs_review" ? "needs_review" : "applied";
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
          );
        }),
      );
    } else {
      listEl = note(ctx.t("ws.audit.empty"));
    }

    const auditData = state.modelActionsData;
    const canWriteAudit = auditData && typeof auditData.can_write === "boolean" ? auditData.can_write : true;
    const deviationsEl = deviations.length
      ? h(
          "div",
          { class: "ws-deviations-box" },
          h("p", { class: "ws-rail-kicker", text: ctx.t("ws.audit.deviationsTitle") }),
          note(ctx.t("ws.audit.exploratoryNotice")),
          h(
            "ul",
            { class: "ws-audit-list" },
            deviations.map((dev) =>
              h(
                "li",
                { class: "ws-audit-item" },
                h("p", { class: "ws-audit-delta", text: `${varLabel(ctx, dev.variable)} → ${formatNum(dev.new_value, ctx.lang)}` }),
                h("p", { class: "ws-audit-summary", text: dev.reason }),
                canWriteAudit
                  ? h("button", {
                      class: "button button-quiet ws-revert-btn",
                      attrs: { type: "button", "data-approve-deviation": dev.deviation_id },
                      text: ctx.t("ws.audit.approveDeviation"),
                      on: {
                        click: async () => {
                          auditErrBox.hidden = true;
                          try {
                            await actions.approveDeviation(dev.deviation_id);
                          } catch (error) {
                            showErrors(auditErrBox, error, ctx);
                          }
                        },
                      },
                    })
                  : null,
              ),
            ),
          ),
        )
      : null;

    clear(auditBodySlot);
    auditBodySlot.append(head, controlStrip, pausedBanner, listEl, deviationsEl);
  }

  function renderHarness() {
    const hData = state.harnessData;
    const agentsHarness = (state.agentsData && state.agentsData.harness) || {};
    const current = (hData && hData.current) || {
      team_spec: (state.agentsData && state.agentsData.team_spec) || "classic-5",
      harness: agentsHarness.name || "builtin",
      mode: agentsHarness.mode || "single_queue",
      authority_level: agentsHarness.autonomy_level || "L0",
      autonomy_switch_on: Boolean(agentsHarness.autonomy_switch_on),
    };

    const rows = [
      [ctx.t("ws.harness.name"), optionText(ctx, "ws.harness.name", current.harness || "builtin")],
      [ctx.t("ws.harness.team"), optionText(ctx, "ws.harness.team", current.team_spec || "classic-5")],
      [ctx.t("ws.harness.mode"), optionText(ctx, "ws.harness.mode", current.mode || "single_queue")],
      [ctx.t("ws.harness.level"), optionText(ctx, "ws.harness.level", current.authority_level || "L0")],
      [ctx.t("ws.orch.autonomy"), current.autonomy_switch_on ? ctx.t("ws.orch.autonomyOn") : ctx.t("ws.orch.autonomyOff")],
    ];
    clear(harnessKvSlot);
    harnessKvSlot.append(keyValues(rows));

    const canSwitch = hData ? Boolean(hData.can_switch) : Boolean(agentsHarness.switchable);
    harnessForm.hidden = !canSwitch;
    harnessReadOnlyNote.hidden = canSwitch;

    if (lastHarnessProjectId !== state.selectedProjectId) {
      lastHarnessProjectId = state.selectedProjectId;
      harnessDirty = false;
      harnessMsg.hidden = true;
      harnessErrBox.hidden = true;
    }

    if (canSwitch && !harnessDirty && !isFocusedInside(harnessForm)) {
      const specs = hData && Array.isArray(hData.available_team_specs)
        ? hData.available_team_specs.map((s) => s.name)
        : ["classic-5", "research-8", "steward-per-chamber"];
      const harnesses = hData && Array.isArray(hData.available_harnesses)
        ? hData.available_harnesses.map((item) => item.name)
        : ["builtin", "scripted", "claude-agent-sdk"];
      const levels = hData && Array.isArray(hData.available_authority_levels)
        ? hData.available_authority_levels
        : ["L0", "L1", "L2"];
      syncControlOptions(teamSelect, teamSegmented, specs, "ws.harness.team", current.team_spec);
      syncControlOptions(harnessSelect, harnessSegmented, harnesses, "ws.harness.name", current.harness);
      syncControlOptions(levelSelect, levelSegmented, levels, "ws.harness.level", current.authority_level);
    }
  }

  function update() {
    const tab = state.rightTab || "all";
    const isOverview = tab === "all" || tab === "overview";
    needsCard.hidden = !(isOverview || tab === "needs");
    auditCard.hidden = !(isOverview || tab === "audit");
    harnessCard.hidden = tab !== "harness";
    renderNeeds();
    renderAudit();
    renderHarness();
  }

  return { element: root, update, harnessForm, teamSelect, harnessSelect, levelSelect };
}
