import test from "node:test";
import assert from "node:assert/strict";
import { ApiError, createApi, singleFlight } from "../../src/growbridge/web/workbench/api.js";

function reply(status, body) {
  const text = typeof body === "string" ? body : JSON.stringify(body);
  return { ok: status >= 200 && status < 300, status, text: async () => text };
}

function fakeFetch(responses) {
  const calls = [];
  const impl = async (url, init = {}) => {
    calls.push({ url, init });
    const next = responses.shift();
    if (next instanceof Error) throw next;
    return next;
  };
  impl.calls = calls;
  return impl;
}

const denial = (code) => reply(403, { detail: { code, message: code } });

test("post sends JSON and the UI header", async () => {
  const f = fakeFetch([reply(200, { ok: true })]);
  const api = createApi({ fetchImpl: f });
  const out = await api.post("/pause", { a: 1 });
  assert.deepEqual(out, { ok: true });
  assert.equal(f.calls[0].url, "/wb/pause");
  assert.equal(f.calls[0].init.method, "POST");
  assert.equal(f.calls[0].init.headers["x-growbridge-ui"], "1");
  assert.equal(f.calls[0].init.headers["content-type"], "application/json");
  assert.equal(f.calls[0].init.body, JSON.stringify({ a: 1 }));
});

test("a denial becomes an ApiError with its code", async () => {
  const f = fakeFetch([reply(409, { detail: { code: "state", message: "m" } })]);
  const api = createApi({ fetchImpl: f });
  await assert.rejects(api.get("/inbox"), (e) => {
    assert.ok(e instanceof ApiError);
    assert.equal(e.status, 409);
    assert.equal(e.code, "state");
    return true;
  });
});

test("422 keeps the field errors", async () => {
  const detail = [{ loc: ["body", "name"], msg: "field required" }];
  const f = fakeFetch([reply(422, { detail })]);
  const api = createApi({ fetchImpl: f });
  await assert.rejects(api.post("/x", {}), (e) => {
    assert.equal(e.code, "validation");
    assert.deepEqual(e.fields[0].loc, ["body", "name"]);
    assert.equal(e.fields[0].msg, "field required");
    return true;
  });
});

test("422 fields carry the type and only the plain numbers and texts of ctx", async () => {
  const detail = [{ type: "greater_than", loc: ["body", "items", 0, "n"], msg: "x", ctx: { gt: 0, error: { a: 1 }, name: "n", bad: null } }];
  const api = createApi({ fetchImpl: fakeFetch([reply(422, { detail })]) });
  await assert.rejects(api.post("/x", {}), (e) => {
    assert.equal(e.fields[0].type, "greater_than");
    assert.deepEqual(e.fields[0].loc, ["body", "items", 0, "n"]);
    assert.deepEqual(e.fields[0].limits, { gt: 0, name: "n" });
    return true;
  });
});

test("a network failure becomes code network", async () => {
  const f = fakeFetch([new TypeError("failed")]);
  const api = createApi({ fetchImpl: f });
  await assert.rejects(api.get("/inbox"), (e) => e.code === "network");
});

test("retries once after reauth", async () => {
  const f = fakeFetch([denial("reauth_required"), reply(200, {}), reply(200, { done: 1 })]);
  const seen = [];
  const api = createApi({
    fetchImpl: f,
    askReauth: async (action) => {
      seen.push(action);
      return "secret";
    },
  });
  const out = await api.post("/stages/s1/start", {}, { action: "start" });
  assert.deepEqual(out, { done: 1 });
  assert.deepEqual(seen, ["start"]);
  assert.equal(f.calls.length, 3);
  assert.equal(f.calls[1].url, "/wb/reauth");
  assert.equal(f.calls[1].init.body, JSON.stringify({ secret: "secret" }));
});

test("a second reauth_required is not retried again", async () => {
  const f = fakeFetch([denial("reauth_required"), reply(200, {}), denial("reauth_required")]);
  let asked = 0;
  const api = createApi({
    fetchImpl: f,
    askReauth: async () => {
      asked += 1;
      return "s";
    },
  });
  await assert.rejects(api.post("/x"), (e) => e.code === "reauth_required");
  assert.equal(asked, 1);
  assert.equal(f.calls.length, 3);
});

test("a cancelled reauth sends nothing more", async () => {
  const f = fakeFetch([denial("reauth_required")]);
  const api = createApi({ fetchImpl: f, askReauth: async () => null });
  await assert.rejects(api.post("/x"), (e) => e.code === "reauth_required");
  assert.equal(f.calls.length, 1);
});

test("a lost session calls onSessionLost", async () => {
  const f = fakeFetch([reply(401, { detail: { code: "session", message: "m" } })]);
  let lost = 0;
  const api = createApi({ fetchImpl: f, onSessionLost: () => (lost += 1) });
  await assert.rejects(api.get("/me"), (e) => e.code === "session");
  assert.equal(lost, 1);
});

test("singleFlight ignores calls while one is pending", async () => {
  let n = 0;
  let release;
  const fn = singleFlight(
    () =>
      new Promise((resolve) => {
        n += 1;
        release = resolve;
      }),
  );
  const a = fn();
  const b = fn();
  assert.equal(a, b);
  assert.equal(n, 1);
  release(1);
  await a;
  const c = fn();
  assert.equal(n, 2);
  release(2);
  await c;
});

const lostSession = () => reply(401, { detail: { code: "session", message: "m" } });

test("a session error during the retry calls onSessionLost", async () => {
  const f = fakeFetch([denial("reauth_required"), reply(200, {}), lostSession()]);
  let lost = 0;
  const api = createApi({ fetchImpl: f, askReauth: async () => "s", onSessionLost: () => (lost += 1) });
  await assert.rejects(api.post("/x"), (e) => e.code === "session");
  assert.equal(lost, 1);
});

test("a wrong re-auth secret keeps the session", async () => {
  const f = fakeFetch([denial("reauth_required"), lostSession(), reply(200, { name: "ann" })]);
  let lost = 0;
  const api = createApi({ fetchImpl: f, askReauth: async () => "bad", onSessionLost: () => (lost += 1) });
  await assert.rejects(api.post("/x"), (e) => e.code === "reauth_failed" && e.status === 401);
  assert.equal(lost, 0);
  assert.equal(f.calls.length, 3);
  assert.equal(f.calls[2].url, "/wb/me");
  assert.equal(f.calls[2].init.method, "GET");
});

test("a re-auth that finds the session gone calls onSessionLost", async () => {
  const f = fakeFetch([denial("reauth_required"), lostSession(), lostSession()]);
  let lost = 0;
  const api = createApi({ fetchImpl: f, askReauth: async () => "s", onSessionLost: () => (lost += 1) });
  await assert.rejects(api.post("/x"), (e) => e.code === "session");
  assert.equal(lost, 1);
  assert.equal(f.calls.length, 3);
});

test("a failed probe for another reason does not call onSessionLost", async () => {
  const f = fakeFetch([denial("reauth_required"), lostSession(), new TypeError("down")]);
  let lost = 0;
  const api = createApi({ fetchImpl: f, askReauth: async () => "s", onSessionLost: () => (lost += 1) });
  await assert.rejects(api.post("/x"), (e) => e.code === "network");
  assert.equal(lost, 0);
});

test("a locked re-auth is thrown as it is", async () => {
  const f = fakeFetch([denial("reauth_required"), reply(429, { detail: { code: "locked", message: "m" } })]);
  const api = createApi({ fetchImpl: f, askReauth: async () => "s" });
  await assert.rejects(api.post("/x"), (e) => e.code === "locked" && e.status === 429);
  assert.equal(f.calls.length, 2);
});

test("a failed reauth (403) does not retry the original request", async () => {
  const f = fakeFetch([denial("reauth_required"), denial("session_wrong")]);
  const api = createApi({ fetchImpl: f, askReauth: async () => "bad" });
  await assert.rejects(api.post("/x"), (e) => e.status === 403 && e.code === "session_wrong");
  assert.equal(f.calls.length, 2);
});

test("an HTML error page is a server error with its status, not a lost connection", async () => {
  const f = fakeFetch([reply(502, "<html>Bad Gateway</html>"), reply(503, "")]);
  const api = createApi({ fetchImpl: f });
  await assert.rejects(api.get("/x"), (e) => e.code === "server_error" && e.status === 502);
  await assert.rejects(api.get("/x"), (e) => e.code === "server_error" && e.status === 503);
});

test("a 2xx response that is not JSON is a server error", async () => {
  const f = fakeFetch([reply(200, "<html>oops</html>"), reply(204, "")]);
  const api = createApi({ fetchImpl: f });
  await assert.rejects(api.get("/x"), (e) => e.code === "server_error" && e.status === 200);
  assert.equal(await api.get("/x"), null);
});

test("a 5xx JSON answer is a server error, with or without a refusal object", async () => {
  const f = fakeFetch([reply(500, { detail: "Internal Server Error" }), reply(503, { detail: { code: "unavailable", message: "m" } })]);
  const api = createApi({ fetchImpl: f });
  await assert.rejects(api.post("/x"), (e) => e.code === "server_error" && e.status === 500);
  await assert.rejects(api.post("/x"), (e) => e.code === "server_error" && e.status === 503);
});

test("a 4xx JSON answer without a refusal object keeps no code", async () => {
  const f = fakeFetch([reply(404, { detail: "Unknown request id" })]);
  const api = createApi({ fetchImpl: f });
  await assert.rejects(api.get("/receipts/x"), (e) => e.code === null && e.status === 404);
});

test("a 5xx is never reported as a definitive refusal, whatever its body says", async () => {
  const f = fakeFetch([reply(500, { detail: { code: "state", message: "refused" } }), reply(502, { detail: { code: "locked", message: "x" } })]);
  const api = createApi({ fetchImpl: f });
  await assert.rejects(api.post("/x"), (e) => e.code === "server_error" && e.status === 500);
  await assert.rejects(api.post("/x"), (e) => e.code === "server_error" && e.status === 502);
});

test("a 5xx answer with a reason in its body is still a server error", async () => {
  const f = fakeFetch([reply(500, { detail: { code: "state", reason: "demo_paused", message: "m" } })]);
  const api = createApi({ fetchImpl: f });
  const error = await api.get("/inbox").catch((e) => e);
  assert.equal(error.code, "server_error");
  assert.equal(error.reason, null);
});

test("a denial carries its reason and params; params that are not an object become {}", async () => {
  const body = (params) => reply(409, { detail: { code: "state", reason: "demo_paused", params, message: "m" } });
  const f = fakeFetch([body({ state: "paused" }), body([1]), body("x")]);
  const api = createApi({ fetchImpl: f });
  const first = await api.get("/a").catch((e) => e);
  assert.equal(first.reason, "demo_paused");
  assert.deepEqual(first.params, { state: "paused" });
  for (const _ of [1, 2]) assert.deepEqual((await api.get("/a").catch((e) => e)).params, {});
});

function binaryReply(status, bytes, headers = {}) {
  const lower = Object.fromEntries(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), v]));
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (name) => lower[name.toLowerCase()] ?? null },
    blob: async () => new Blob([bytes]),
    text: async () => new TextDecoder().decode(bytes),
  };
}

test("api.download reads the filename from Content-Disposition", async () => {
  const disposition = 'attachment; filename="diagri-lettuce-round-1.zip"';
  const f = fakeFetch([binaryReply(200, new Uint8Array([80, 75]), { "Content-Disposition": disposition })]);
  const api = createApi({ fetchImpl: f });
  const { blob, filename } = await api.download("/rounds/r1/export?lang=en");
  assert.equal(filename, "diagri-lettuce-round-1.zip");
  assert.equal(blob.size, 2);
  assert.equal(f.calls[0].url, "/wb/rounds/r1/export?lang=en");
  assert.equal(f.calls[0].init.method, "GET");
  assert.equal(f.calls[0].init.headers["x-growbridge-ui"], "1");
});

test("api.download falls back to a plain name and turns a refusal into an ApiError", async () => {
  const f = fakeFetch([
    binaryReply(200, new Uint8Array([1])),
    reply(409, { detail: { code: "state", reason: "export_not_ready", params: { round_id: "r1" } } }),
  ]);
  const api = createApi({ fetchImpl: f });
  assert.equal((await api.download("/rounds/r1/export")).filename, "diagri-export.zip");
  await assert.rejects(api.download("/rounds/r1/export"), (e) => {
    assert.ok(e instanceof ApiError);
    assert.equal(e.status, 409);
    assert.equal(e.reason, "export_not_ready");
    return true;
  });
});
