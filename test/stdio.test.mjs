import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

const entry = fileURLToPath(new URL("../dist/index.js", import.meta.url));
const baseEnv = { PATH: process.env.PATH ?? "", HOME: process.env.HOME ?? "" };
const SB_ENV = { SUPABASE_URL: "https://YOUR-PROJECT-REF.supabase.co", SUPABASE_SERVICE_ROLE_KEY: "sb_secret_dummy_dummy_dummy_dummy" };

test("stdio: node dist/index.js starts with dummy env and lists exactly the 6 book tools", async () => {
  const transport = new StdioClientTransport({
    command: process.execPath,
    args: [entry],
    env: { ...baseEnv, TRANSPORT: "stdio", ...SB_ENV },
    stderr: "pipe",
  });
  const client = new Client({ name: "stdio-test", version: "0" });
  await client.connect(transport);
  try {
    const tools = (await client.listTools()).tools;
    const names = tools.map((t) => t.name).sort();
    assert.deepEqual(names, ["book_ask", "book_find", "book_get_pages", "book_list", "book_outline", "book_search"]);
    for (const t of tools) assert.equal(t.annotations?.readOnlyHint, true, t.name);
    const info = client.getServerVersion();
    assert.equal(info.name, "excerpta");
    assert.equal(info.version, "1.0.0");
  } finally {
    await client.close();
  }
});

test("missing SUPABASE_URL exits non-zero naming the variable", async () => {
  const child = spawn(process.execPath, [entry], { env: { ...baseEnv, TRANSPORT: "stdio", SUPABASE_SERVICE_ROLE_KEY: SB_ENV.SUPABASE_SERVICE_ROLE_KEY } });
  let err = "";
  child.stderr.on("data", (d) => (err += d));
  const code = await new Promise((r) => child.on("close", r));
  assert.notEqual(code, 0);
  assert.match(err, /SUPABASE_URL/);
});
