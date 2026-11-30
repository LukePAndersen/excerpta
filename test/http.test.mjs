import { test } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import { AuthLimiter } from "../dist/ratelimit.js";
import { createApp, jsonRpcErrorHandler, loadConfig, ConfigError } from "../dist/index.js";
import { TOKEN, baseConfig } from "./helpers.mjs";

/** Plain node:http request (fetch is mocked in other tests; this never leaves localhost). */
function request(port, { method = "POST", path = "/mcp", headers = {}, body, raw } = {}) {
  return new Promise((resolve, reject) => {
    const data = raw !== undefined ? raw : body === undefined ? undefined : JSON.stringify(body);
    const req = http.request(
      { host: "127.0.0.1", port, method, path, headers: { "content-type": "application/json", accept: "application/json, text/event-stream", ...headers } },
      (res) => {
        let text = "";
        res.on("data", (c) => (text += c));
        res.on("end", () => resolve({ status: res.statusCode, headers: res.headers, text }));
      },
    );
    req.on("error", reject);
    if (data) req.write(data);
    req.end();
  });
}

const INIT = { jsonrpc: "2.0", id: 1, method: "initialize", params: { protocolVersion: "2025-03-26", capabilities: {}, clientInfo: { name: "t", version: "0" } } };

async function withServer(config, fn, limiter) {
  const app = createApp(config, { limiter });
  const server = await new Promise((r) => {
    const s = app.listen(0, "127.0.0.1", () => r(s));
  });
  try {
    await fn(server.address().port);
  } finally {
    await new Promise((r) => server.close(r));
  }
}

test("AuthLimiter: blocks after 10 failures in the window, unblocks after 10 minutes", () => {
  const l = new AuthLimiter();
  let t = 0;
  for (let i = 0; i < 9; i++) assert.equal(l.recordFailure("1.2.3.4", (t += 1000)), false);
  assert.equal(l.blockedFor("1.2.3.4", t), 0);
  assert.equal(l.recordFailure("1.2.3.4", (t += 1000)), true);
  assert.ok(l.blockedFor("1.2.3.4", t) > 0);
  assert.equal(l.blockedFor("5.6.7.8", t), 0, "other IPs unaffected");
  assert.equal(l.blockedFor("1.2.3.4", t + 10 * 60_000), 0);
  // failures spread beyond the window do not add up
  const l2 = new AuthLimiter();
  for (let i = 0; i < 20; i++) assert.equal(l2.recordFailure("9.9.9.9", i * 2 * 60_000), false);
});

test("/health reveals nothing; bearer auth; 429 after 10 failures; correct token never 429", async () => {
  await withServer(baseConfig(), async (port) => {
    const h = await request(port, { method: "GET", path: "/health" });
    assert.equal(h.status, 200);
    assert.deepEqual(JSON.parse(h.text), { ok: true });

    const ip = { "x-forwarded-for": "203.0.113.9" };
    for (let i = 0; i < 10; i++) {
      const r = await request(port, { headers: { ...ip, authorization: "Bearer wrong" }, body: INIT });
      assert.equal(r.status, 401, `attempt ${i + 1}`);
    }
    const blocked = await request(port, { headers: { ...ip, authorization: "Bearer wrong" }, body: INIT });
    assert.equal(blocked.status, 429);
    assert.ok(blocked.headers["retry-after"]);
    const noHeader = await request(port, { headers: ip, body: INIT });
    assert.equal(noHeader.status, 429);

    const good = await request(port, { headers: { ...ip, authorization: `Bearer ${TOKEN}` }, body: INIT });
    assert.equal(good.status, 200, good.text);
    assert.match(good.text, /"serverInfo"/);
    assert.match(good.text, /"excerpta"/);

    const otherIp = await request(port, { headers: { "x-forwarded-for": "198.51.100.7", authorization: "Bearer wrong" }, body: INIT });
    assert.equal(otherIp.status, 401);

    const get = await request(port, { method: "GET", headers: { authorization: `Bearer ${TOKEN}` } });
    assert.equal(get.status, 405);
    // path token is not accepted unless AUTH_IN_PATH
    const path = await request(port, { path: `/mcp/${TOKEN}`, body: INIT });
    assert.equal(path.status, 404);
  });
});

test("AUTH_IN_PATH: /mcp/<token> accepted, wrong path token counts as a failure", async () => {
  await withServer(baseConfig({ authInPath: true }), async (port) => {
    const ok = await request(port, { path: `/mcp/${TOKEN}`, body: INIT });
    assert.equal(ok.status, 200, ok.text);
    const del = await request(port, { method: "DELETE", path: `/mcp/${TOKEN}` });
    assert.equal(del.status, 405);
    const bearer = await request(port, { headers: { authorization: `Bearer ${TOKEN}` }, body: INIT });
    assert.equal(bearer.status, 200, "bearer header always works");
    const ip = { "x-forwarded-for": "192.0.2.44" };
    for (let i = 0; i < 10; i++) assert.equal((await request(port, { path: "/mcp/not-the-token", headers: ip, body: INIT })).status, 401);
    assert.equal((await request(port, { path: "/mcp/not-the-token", headers: ip, body: INIT })).status, 429);
    assert.equal((await request(port, { path: `/mcp/${TOKEN}`, headers: ip, body: INIT })).status, 200);
  });
});

test("config: required vars named; MCP_AUTH_TOKEN only for http; defaults", () => {
  const SB = { SUPABASE_URL: "https://YOUR-PROJECT-REF.supabase.co", SUPABASE_SERVICE_ROLE_KEY: "sb_secret_abcdefghijklmnop" };
  assert.throws(() => loadConfig({ TRANSPORT: "stdio" }), (e) => e instanceof ConfigError && /SUPABASE_URL/.test(e.message) && /SUPABASE_SERVICE_ROLE_KEY/.test(e.message));
  assert.throws(() => loadConfig({ TRANSPORT: "stdio", SUPABASE_URL: SB.SUPABASE_URL }), /SUPABASE_SERVICE_ROLE_KEY/);
  assert.throws(() => loadConfig({ TRANSPORT: "stdio", SUPABASE_SERVICE_ROLE_KEY: SB.SUPABASE_SERVICE_ROLE_KEY }), /SUPABASE_URL/);
  assert.throws(() => loadConfig({ ...SB, TRANSPORT: "stdio", SUPABASE_URL: "http://insecure.example.org" }), /https:\/\//);
  assert.throws(() => loadConfig({ ...SB, TRANSPORT: "stdio", SUPABASE_SERVICE_ROLE_KEY: "short" }), /too short/);
  assert.throws(() => loadConfig(SB), /MCP_AUTH_TOKEN/);
  assert.throws(() => loadConfig({ ...SB, MCP_AUTH_TOKEN: "short" }), /too short/);
  assert.throws(() => loadConfig({ ...SB, MCP_AUTH_TOKEN: "x".repeat(23) + "/", AUTH_IN_PATH: "true" }), /URL-safe/);
  assert.throws(() => loadConfig({ ...SB, TRANSPORT: "carrier-pigeon" }), /TRANSPORT/);
  const stdio = loadConfig({ ...SB, TRANSPORT: "stdio" });
  assert.equal(stdio.authToken, undefined);
  assert.equal(stdio.trustProxy, 1);
  assert.equal(stdio.port, 3000);
  assert.equal(stdio.supabase.bucket, "textbooks");
  assert.equal(stdio.supabase.embedSecret, undefined);
  const full = loadConfig({
    ...SB,
    SUPABASE_URL: "https://db.self-hosted.example.org",
    MCP_AUTH_TOKEN: TOKEN,
    AUTH_IN_PATH: "true",
    TRUST_PROXY: "2",
    PORT: "8080",
    TEXTBOOK_BUCKET: "books",
    TB_EMBED_SECRET: "embed-secret-value",
  });
  assert.equal(full.authInPath, true);
  assert.equal(full.trustProxy, 2);
  assert.equal(full.port, 8080);
  assert.equal(full.supabase.bucket, "books");
  assert.equal(full.supabase.embedSecret, "embed-secret-value");
});

test("malformed JSON body -> 400 JSON-RPC parse error, no HTML or stack", async () => {
  await withServer(baseConfig(), async (port) => {
    const r = await request(port, { headers: { authorization: `Bearer ${TOKEN}` }, raw: '{"jsonrpc": "2.0", "id": 1, bad' });
    assert.equal(r.status, 400);
    assert.match(r.headers["content-type"], /application\/json/);
    assert.deepEqual(JSON.parse(r.text), { jsonrpc: "2.0", error: { code: -32700, message: "Parse error" }, id: null });
    assert.doesNotMatch(r.text, /at .*\.js|<html|SyntaxError/i);
  });
});

test("error handler: unknown middleware error -> 500 generic JSON-RPC error", () => {
  let status;
  let payload;
  const res = { headersSent: false, status(s) { status = s; return this; }, json(p) { payload = p; return this; } };
  const original = console.error;
  console.error = () => {};
  try {
    jsonRpcErrorHandler(new Error("db exploded at /secret/path"), {}, res, () => assert.fail("next called"));
  } finally {
    console.error = original;
  }
  assert.equal(status, 500);
  assert.deepEqual(payload, { jsonrpc: "2.0", error: { code: -32603, message: "Internal server error" }, id: null });
  let passed = false;
  jsonRpcErrorHandler(new Error("x"), {}, { headersSent: true }, () => (passed = true));
  assert.equal(passed, true, "delegates when headers were already sent");
});

test("AuthLimiter: a full map never lifts an active block", () => {
  const l = new AuthLimiter({ maxFailures: 2, maxTrackedIps: 10 });
  const t = 1_000_000;
  // 5 blocked IPs
  for (let i = 0; i < 5; i++) {
    l.recordFailure(`10.0.0.${i}`, t);
    l.recordFailure(`10.0.0.${i}`, t);
  }
  // fill the rest with single, still-in-window failures, then overflow
  for (let i = 0; i < 20; i++) l.recordFailure(`10.1.0.${i}`, t + 1000 + i);
  assert.ok(l.size <= 10, `size ${l.size}`);
  for (let i = 0; i < 5; i++) assert.ok(l.blockedFor(`10.0.0.${i}`, t + 30_000) > 0, `block on 10.0.0.${i} kept`);
  assert.equal(l.isTracked("10.1.0.19"), true, "newest entry tracked");
  assert.equal(l.isTracked("10.1.0.0"), false, "oldest non-blocked entry evicted");
});
