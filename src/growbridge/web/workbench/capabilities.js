// What the device accepts (level ranges, sensors with units) and the pump cap the control service
// enforces, read once per page load for the forms' hints and range checks.
//
// The cache is keyed on the page's ctx: main.js makes a fresh ctx for every page load (the api is
// shared by all of them), so one load reads once and the next load reads again.
const reads = new WeakMap();

async function read(ctx) {
  try {
    const body = await ctx.api.get("/capabilities");
    return body && typeof body === "object" ? body : null;
  } catch {
    return null; // a form without hints still works; no defaults are invented here
  }
}

// Resolves to {level_ranges, min_running_levels, sensors, max_pump_seconds}, or null when the read
// failed. Never throws.
export function loadCapabilities(ctx) {
  if (!reads.has(ctx)) reads.set(ctx, read(ctx));
  return reads.get(ctx);
}

// The lowest level the controller runs a channel at (design 2026-12-07-exhaust-minimum); 0 when it
// has none or the capabilities are unknown, so the server judges.
export function minimumOf(capabilities, channel) {
  const minimum = capabilities?.min_running_levels?.[channel];
  return Number.isInteger(minimum) && minimum > 0 ? minimum : 0;
}

// A level from 1 up to below the minimum: the controller would run the channel at its minimum.
export const belowMinimum = (level, minimum) => level > 0 && level < minimum;
