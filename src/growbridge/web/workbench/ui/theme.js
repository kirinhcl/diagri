// Light / Dark / System theme preference for the DiAGRI Workbench.
// Stores only the non-sensitive preference string ("system" | "light" | "dark") in localStorage.
import { h } from "./dom.js";

export const THEME_KEY = "growbridge-workbench-theme";
export const THEMES = ["system", "light", "dark"];
const THEME_KEYS = { system: "theme.system", light: "theme.light", dark: "theme.dark" };

export function normalizeTheme(value) {
  return THEMES.includes(value) ? value : "system";
}

export function readTheme() {
  try {
    return normalizeTheme(localStorage.getItem(THEME_KEY));
  } catch {
    return "system";
  }
}

export function writeTheme(theme) {
  const mode = normalizeTheme(theme);
  try {
    localStorage.setItem(THEME_KEY, mode);
  } catch {
    // Storage blocked: the choice still holds for the current session.
  }
  return mode;
}

export function applyTheme(theme) {
  const mode = normalizeTheme(theme);
  if (typeof document !== "undefined" && document.documentElement) {
    if (mode === "system") document.documentElement.removeAttribute("data-theme");
    else document.documentElement.setAttribute("data-theme", mode);
    if (typeof document.querySelector === "function") {
      const meta = document.querySelector('meta[name="color-scheme"]');
      if (meta) meta.setAttribute("content", mode === "system" ? "light dark" : mode);
    }
  }
  return mode;
}

export function initTheme() {
  const mode = readTheme();
  applyTheme(mode);
  return mode;
}

// Compact Apple-style segmented control for the top toolbar: System / Light / Dark.
export function themeSwitch(ctx, id = "wb-theme") {
  let current = normalizeTheme((ctx && ctx.theme) || readTheme());
  const buttons = new Map();

  const sync = (nextMode) => {
    current = normalizeTheme(nextMode);
    for (const [mode, btn] of buttons) {
      btn.setAttribute("aria-pressed", mode === current ? "true" : "false");
    }
  };

  const choose = (mode) => {
    const next = normalizeTheme(mode);
    if (ctx && typeof ctx.setTheme === "function") {
      ctx.setTheme(next);
    } else {
      writeTheme(next);
      applyTheme(next);
    }
    sync(next);
  };

  const onKeyDown = (event) => {
    const order = THEMES;
    const idx = order.indexOf(event.currentTarget.getAttribute("data-theme-choice"));
    if (idx < 0) return;
    let nextIdx = -1;
    if (event.key === "ArrowRight") nextIdx = (idx + 1) % order.length;
    else if (event.key === "ArrowLeft") nextIdx = (idx - 1 + order.length) % order.length;
    if (nextIdx >= 0) {
      event.preventDefault();
      const nextMode = order[nextIdx];
      choose(nextMode);
      const target = buttons.get(nextMode);
      if (target && typeof target.focus === "function") target.focus();
    }
  };

  const items = THEMES.map((mode) => {
    const btn = h("button", {
      class: "apple-segment-btn",
      attrs: {
        type: "button",
        "data-theme-choice": mode,
        "aria-pressed": mode === current ? "true" : "false",
      },
      on: { click: () => choose(mode), keydown: onKeyDown },
      text: ctx.t(THEME_KEYS[mode]),
    });
    buttons.set(mode, btn);
    return btn;
  });

  const group = h(
    "div",
    {
      class: "apple-segmented apple-segmented-compact wb-theme-switch",
      attrs: { id, role: "group", "aria-label": ctx.t("theme.label") },
    },
    items,
  );
  group.syncTheme = sync;
  return group;
}
