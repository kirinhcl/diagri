// The export button: it downloads in the console's language, explains why it cannot, ignores a
// second click while packing, and shows a refusal beside itself.
import assert from "node:assert/strict";
import { test } from "node:test";

import { ApiError } from "../../src/growbridge/web/workbench/api.js";
import { exportButton } from "../../src/growbridge/web/workbench/ui/export-button.js";
import { installFakeDom, testCtx } from "./support/render-page.mjs";

const settle = () => new Promise((resolve) => setImmediate(resolve));
const READY = { ready: true, reason: null };

function find(node, test) {
  if (test(node)) return node;
  for (const child of node.children || []) {
    const found = find(child, test);
    if (found) return found;
  }
  return null;
}
const buttonOf = (root) => find(root, (n) => n.localName === "button");

// Downloads are saved through a temporary link; the fake DOM's links record their click instead.
function recordSaves() {
  if (typeof document === "undefined") installFakeDom();
  const saved = [];
  const proto = Object.getPrototypeOf(document.createElement("a"));
  proto.click = function click() {
    saved.push(this.getAttribute("download"));
  };
  return saved;
}

function ctxWith(download, lang = "zh") {
  const ctx = testCtx({ lang });
  ctx.api.download = download;
  return ctx;
}

test("ready button downloads with the console language", async () => {
  const saved = recordSaves();
  const paths = [];
  const ctx = ctxWith(async (path) => {
    paths.push(path);
    return { blob: new Blob(["PK"]), filename: "diagri-x-round-1.zip" };
  });
  const root = exportButton(ctx, { scope: "round", id: "r1", state: READY });
  const button = buttonOf(root);
  assert.equal(button.textContent, "导出本轮结果");
  button.dispatchEvent(new Event("click"));
  await settle();
  await settle();
  assert.deepEqual(paths, ["/rounds/r1/export?lang=zh"]);
  assert.deepEqual(saved, ["diagri-x-round-1.zip"]);
  assert.equal(button.disabled, false);
});

test("the project button asks for the project zip", async () => {
  recordSaves();
  const paths = [];
  const ctx = ctxWith(async (path) => {
    paths.push(path);
    return { blob: new Blob(["PK"]), filename: "p.zip" };
  }, "en");
  const root = exportButton(ctx, { scope: "project", id: "p 1", state: READY });
  assert.equal(buttonOf(root).textContent, "Export the whole project");
  buttonOf(root).dispatchEvent(new Event("click"));
  await settle();
  assert.deepEqual(paths, ["/projects/p%201/export?lang=en"]);
});

test("not ready shows the reason text and is disabled", () => {
  let called = false;
  const ctx = ctxWith(async () => {
    called = true;
  });
  const root = exportButton(ctx, { scope: "round", id: "r1", state: { ready: false, reason: "export_not_ready" } });
  assert.equal(buttonOf(root).disabled, true);
  assert.match(root.textContent, /还没有冻结/);
  const other = exportButton(ctx, { scope: "round", id: "r1", state: { ready: false, reason: "something_new" } });
  assert.ok(!other.textContent.includes("something_new"));
  assert.ok(other.textContent.length > "导出本轮结果".length);
  assert.equal(called, false);
});

test("second click while busy sends no second request", async () => {
  recordSaves();
  let release;
  let calls = 0;
  const ctx = ctxWith(() => {
    calls += 1;
    return new Promise((resolve) => {
      release = () => resolve({ blob: new Blob(["PK"]), filename: "a.zip" });
    });
  });
  const button = buttonOf(exportButton(ctx, { scope: "round", id: "r1", state: READY }));
  button.dispatchEvent(new Event("click"));
  await settle();
  assert.equal(button.disabled, true);
  assert.equal(button.textContent, "正在打包…");
  button.dispatchEvent(new Event("click"));
  await settle();
  assert.equal(calls, 1);
  release();
  await settle();
  await settle();
  assert.equal(button.disabled, false);
  assert.equal(button.textContent, "导出本轮结果");
});

test("a 409 shows its reason text", async () => {
  const ctx = ctxWith(async () => {
    throw new ApiError(409, "state", "m", [], { reason: "export_holdout_conflict", params: { round_id: "r1" } });
  });
  const root = exportButton(ctx, { scope: "round", id: "r1", state: READY });
  buttonOf(root).dispatchEvent(new Event("click"));
  await settle();
  await settle();
  assert.match(root.textContent, /留出的结果数据/);
  assert.equal(buttonOf(root).disabled, false);
});

test("the compact button is labelled for assistive technology", () => {
  const ctx = ctxWith(async () => ({}), "en");
  const button = buttonOf(exportButton(ctx, { scope: "round", id: "r1", state: READY, compact: true }));
  assert.equal(button.getAttribute("aria-label"), "Export round");
});
