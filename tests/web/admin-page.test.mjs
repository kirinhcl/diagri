import assert from "node:assert/strict";
import test from "node:test";

import { navGroups, navItems, shell } from "../../src/growbridge/web/workbench/ui/layout.js";
import { homeFor, hrefFor, parseHash } from "../../src/growbridge/web/workbench/router.js";
import { ApiError } from "../../src/growbridge/web/workbench/api.js";
import { bindFormContext } from "../../src/growbridge/web/workbench/ui/forms.js";
import { renderPage, testCtx } from "./support/render-page.mjs";
import { visibleText } from "./support/leaks.mjs";

const pages = (me) => navItems(me).map((item) => item.page);

test("the administration page lists accounts, locks and their history", async () => {
  const { element } = await renderPage("admin", {}, { lang: "en" });
  const text = visibleText(element);

  for (const expected of ["alice", "Administrator", "Disabled", "Greenhouse 1", "Released by force", "bob left"]) {
    assert.match(text, new RegExp(expected));
  }
});

test("the administration page lists account changes and who made them", async () => {
  const { element } = await renderPage("admin", {}, { lang: "en" });
  const text = visibleText(element);

  for (const expected of ["Account history", "Password reset", "Account disabled", "Account added", "the command line"]) {
    assert.match(text, new RegExp(expected));
  }
});

test("the sidebar offers greenhouses only with multi-user, and administration only to administrators", () => {
  assert.ok(!pages({ multi_user: false, role: "admin" }).includes("greenhouses"));
  assert.ok(!pages(null).includes("admin"));
  assert.ok(pages({ multi_user: true, role: "user" }).includes("greenhouses"));
  assert.ok(!pages({ multi_user: true, role: "user" }).includes("admin"));
  assert.ok(pages({ multi_user: true, role: "admin" }).includes("admin"));
});

test("the new pages round-trip through the router", () => {
  for (const page of ["greenhouses", "admin"]) assert.deepEqual(parseHash(hrefFor(page)), { page, params: {} });
});

test("a newly signed-in operator always starts directly in the workspace", () => {
  assert.equal(homeFor({ multi_user: true, greenhouses: [] }), "#/workspace");
  assert.equal(homeFor({ multi_user: true, greenhouses: ["gh-01"] }), "#/workspace");
  assert.equal(homeFor({ multi_user: false }), "#/workspace");
  assert.equal(homeFor(null), "#/workspace");
});

test("navGroups splits navigation into 4 primary pages and collapsible secondary pages with role filtering", () => {
  const single = navGroups({ multi_user: false, role: "admin" });
  assert.deepEqual(
    single.primary.map((item) => item.page),
    ["workspace", "environment", "projects", "inbox"],
  );
  assert.deepEqual(
    single.secondary.map((item) => item.page),
    ["alerts", "evidence", "catalog", "rulebook", "compute", "safety"],
  );

  const user = navGroups({ multi_user: true, role: "user" });
  assert.deepEqual(
    user.primary.map((item) => item.page),
    ["workspace", "environment", "projects", "inbox"],
  );
  assert.deepEqual(
    user.secondary.map((item) => item.page),
    ["alerts", "greenhouses", "evidence", "catalog", "rulebook", "compute", "safety"],
  );

  const admin = navGroups({ multi_user: true, role: "admin" });
  assert.deepEqual(
    admin.secondary.map((item) => item.page),
    ["alerts", "greenhouses", "evidence", "catalog", "rulebook", "compute", "safety", "admin"],
  );
});

test("the sidebar More drawer auto-expands for secondary pages and mirrors active alert badges", () => {
  const ctx = testCtx({ lang: "en" });
  const frame = shell(ctx);
  const descendants = (node) => [...(node.children || [])].flatMap((child) => [child, ...descendants(child)]);
  const more = descendants(frame.root).find((el) => (el.getAttribute?.("class") || "").includes("wb-nav-more"));
  const moreBadge = descendants(more).find((el) => (el.getAttribute?.("class") || "").includes("wb-nav-more-badge"));
  assert.ok(more && moreBadge);
  assert.equal(more.open, false);
  assert.equal(moreBadge.hidden, true);

  frame.setCounts({ inbox: 2, alerts: 5 });
  assert.equal(moreBadge.hidden, false);
  assert.equal(moreBadge.textContent, "5");

  frame.setActive("workspace");
  assert.equal(more.open, false);
  frame.setActive("safety");
  assert.equal(more.open, true);
});

for (const page of ["environment", "safety"]) {
  test(`the ${page} page asks to lock the greenhouse first instead of failing`, async () => {
    const ctx = testCtx({ lang: "en" });
    bindFormContext(ctx);
    ctx.api.get = async () => {
      throw new ApiError(403, "not_lock_holder", "lock this greenhouse first");
    };
    const module = await import(`../../src/growbridge/web/workbench/pages/${page}.js`);

    const { element } = await module.render(ctx);

    assert.match(visibleText(element), /you do not hold this one/);
    assert.match(visibleText(element), /Lock a greenhouse/);
  });
}

test("the administration page can hand a project to another operator", async () => {
  const { element, ctx } = await renderPage("admin", {}, { lang: "en" });
  const descendants = (node) => [...(node.children || [])].flatMap((child) => [child, ...descendants(child)]);
  const forms = descendants(element).filter((el) => el.nodeName === "FORM");
  const transfer = forms.find((form) => /Hand over the project/.test(visibleText(form)));
  assert.ok(transfer, "a transfer form");
  const field = (name) => descendants(transfer).find((el) => el.getAttribute("name") === name);
  field("project_id").value = "project-old";
  field("owner").value = "alice";
  field("note").value = "imported before multi-user";

  transfer.dispatchEvent(Object.assign(new Event("submit"), { preventDefault() {} }));
  await new Promise((resolve) => setTimeout(resolve, 0));

  const call = ctx.api.calls.find((c) => c.method === "POST");
  assert.equal(call.path, "/admin/projects/project-old/owner");
  assert.deepEqual(call.body, { owner: "alice", note: "imported before multi-user" });
});
