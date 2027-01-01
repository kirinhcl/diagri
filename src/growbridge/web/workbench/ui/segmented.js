// Apple HIG Segmented Control component.
// Renders an accessible group of 2–5 equal-choice buttons with Left/Right arrow navigation,
// 44px touch hit targets on narrow viewports, and in-place DOM reuse across live SSE updates
// so keyboard focus never jumps.
import { clear, h } from "./dom.js";

const MAX_SEGMENTS = 5;

export function createSegmentedControl({ label, name = "", onChange } = {}) {
  const track = h("div", {
    class: "apple-segmented",
    attrs: {
      role: "group",
      "aria-label": label || "",
      ...(name ? { "data-segmented": name } : {}),
    },
  });

  let items = []; // [{ value, label }]
  let selected = "";
  const buttons = new Map();

  const updatePressed = () => {
    for (const [val, btn] of buttons) {
      btn.setAttribute("aria-pressed", val === selected ? "true" : "false");
    }
  };

  const selectValue = (value, { notify = true } = {}) => {
    if (!buttons.has(value)) return;
    if (selected === value) return;
    selected = value;
    updatePressed();
    if (notify && typeof onChange === "function") onChange(value);
  };

  const onKeyDown = (event) => {
    const val = event.currentTarget.getAttribute("data-segment-value");
    const idx = items.findIndex((item) => item.value === val);
    if (idx < 0 || items.length < 2) return;
    let nextIdx = -1;
    if (event.key === "ArrowRight") nextIdx = (idx + 1) % items.length;
    else if (event.key === "ArrowLeft") nextIdx = (idx - 1 + items.length) % items.length;
    if (nextIdx >= 0) {
      event.preventDefault();
      const nextVal = items[nextIdx].value;
      selectValue(nextVal, { notify: true });
      const target = buttons.get(nextVal);
      if (target && typeof target.focus === "function") target.focus();
    }
  };

  function setOptions(nextItems, nextSelected) {
    const list = Array.isArray(nextItems) ? nextItems : [];
    const sameShape =
      list.length === items.length &&
      list.every((item, i) => item.value === items[i].value && item.label === items[i].label);

    if (!sameShape) {
      items = list.map((item) => ({ value: String(item.value), label: String(item.label) }));
      buttons.clear();
      clear(track);
      for (const item of items) {
        const btn = h("button", {
          class: "apple-segment-btn",
          attrs: {
            type: "button",
            "data-segment-value": item.value,
            "aria-pressed": "false",
            title: item.label,
          },
          on: {
            click: () => selectValue(item.value, { notify: true }),
            keydown: onKeyDown,
          },
          text: item.label,
        });
        buttons.set(item.value, btn);
        track.append(btn);
      }
    }

    selected =
      nextSelected !== undefined && buttons.has(String(nextSelected))
        ? String(nextSelected)
        : items[0]
          ? items[0].value
          : "";
    updatePressed();
    track.hidden = items.length < 2 || items.length > MAX_SEGMENTS;
    return !track.hidden;
  }

  function setValue(nextValue) {
    const val = String(nextValue ?? "");
    if (buttons.has(val)) {
      selected = val;
      updatePressed();
    }
  }

  function getValue() {
    return selected;
  }

  function setDisabled(disabled) {
    for (const btn of buttons.values()) btn.disabled = Boolean(disabled);
  }

  return { element: track, setOptions, setValue, getValue, setDisabled };
}
