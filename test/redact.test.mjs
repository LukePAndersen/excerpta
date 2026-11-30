import { test, afterEach } from "node:test";
import assert from "node:assert/strict";
import { redact, redactUpstream, UPSTREAM_ERROR_MAX } from "../dist/redact.js";
import { SupabaseClient, looksLikeJwt } from "../dist/supabase.js";
import { mockFetch } from "./helpers.mjs";

let mock;
afterEach(() => mock?.restore());

const JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoic2VydmljZV9yb2xlIn0.c2lnbmF0dXJlLXNpZ25hdHVyZQ"; // gitleaks:allow

test("redact: bearer, query-string URLs, JWTs, long tokens", () => {
  const out = redact(`failed: Authorization: Bearer abc.def.ghi at https://cdn.example.com/obj/x.png?token=SECRET&exp=1 key ${JWT} raw ${"Z".repeat(40)} sb_secret_abc123XYZ`);
  assert.doesNotMatch(out, /abc\.def\.ghi/);
  assert.doesNotMatch(out, /SECRET/);
  assert.match(out, /https:\/\/cdn\.example\.com\/obj\/x\.png\?\[redacted\]/);
  assert.doesNotMatch(out, /eyJhbGci/);
  assert.doesNotMatch(out, /Z{20}/);
  assert.doesNotMatch(out, /sb_secret_abc/);
  assert.equal(redact("plain https://example.com/path is fine"), "plain https://example.com/path is fine");
  assert.equal(redact("my-secret-path-token here", ["my-secret-path-token"]), "[redacted] here");
});

test("redactUpstream caps at 200 chars", () => {
  const s = redactUpstream("word ".repeat(200));
  assert.ok(s.length <= UPSTREAM_ERROR_MAX + 1);
  assert.equal(UPSTREAM_ERROR_MAX, 200);
});

test("Supabase upstream error text is redacted and capped", async () => {
  mock = mockFetch(() => ({ status: 400, body: `bad request for Bearer LEAKTOKEN ${"z ".repeat(400)}` }));
  const sb = new SupabaseClient({ url: "https://YOUR-PROJECT-REF.supabase.co", serviceKey: JWT, bucket: "textbooks" });
  await assert.rejects(sb.select("tb_books", {}), (err) => {
    assert.doesNotMatch(err.message, /LEAK/);
    assert.ok(err.message.length < 300);
    return true;
  });
});

test("Supabase keys: apikey always, Bearer only for JWT keys, embed secret for tb-embed", async () => {
  assert.equal(looksLikeJwt(JWT), true);
  assert.equal(looksLikeJwt("sb_secret_abcdefghijklmnopqrst"), false);
  mock = mockFetch(() => ({ body: { embeddings: [[0]] } }));
  const jwtClient = new SupabaseClient({ url: "https://YOUR-PROJECT-REF.supabase.co", serviceKey: JWT, bucket: "textbooks" });
  await jwtClient.select("tb_books", { select: "id" });
  assert.equal(mock.calls[0].headers.apikey, JWT);
  assert.equal(mock.calls[0].headers.Authorization, `Bearer ${JWT}`);
  await jwtClient.invoke("tb-embed", { texts: ["q"] });
  assert.equal(mock.calls[1].headers.Authorization, `Bearer ${JWT}`);

  const newKey = new SupabaseClient({ url: "https://db.self-hosted.example.org", serviceKey: "sb_secret_abcdefghijklmnopqrst", bucket: "textbooks", embedSecret: "embed-secret-value" });
  await newKey.select("tb_books", { select: "id" });
  assert.equal(mock.calls[2].headers.apikey, "sb_secret_abcdefghijklmnopqrst");
  assert.equal(mock.calls[2].headers.Authorization, undefined);
  await newKey.invoke("tb-embed", { texts: ["q"] });
  assert.equal(mock.calls[3].headers.Authorization, "Bearer embed-secret-value");
  assert.equal(mock.calls[3].url.pathname, "/functions/v1/tb-embed");

  assert.throws(() => new SupabaseClient({ url: "http://insecure.example.org", serviceKey: JWT, bucket: "b" }));
  assert.throws(() => new SupabaseClient({ url: "https://YOUR-PROJECT-REF.supabase.co", serviceKey: "short", bucket: "b" }));
});
