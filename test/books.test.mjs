import { test, afterEach } from "node:test";
import assert from "node:assert/strict";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import { parseRef, refVariants } from "../dist/books.js";
import { buildServer, createDeps } from "../dist/server.js";
import { SB_URL, baseConfig, mockFetch } from "./helpers.mjs";

let mock;
afterEach(() => mock?.restore());

async function connect(config = baseConfig()) {
  const server = buildServer(createDeps(config));
  const [a, b] = InMemoryTransport.createLinkedPair();
  const client = new Client({ name: "test", version: "0" });
  await Promise.all([server.connect(a), client.connect(b)]);
  return client;
}

const call = async (client, name, args = {}) => {
  const r = await client.callTool({ name, arguments: args });
  return { ...r, data: r.structuredContent ?? null };
};

const BOOKS = [
  { id: "intro-stats", course_code: null, title: "Intro Stats Demo", authors: "A. Author", edition: "1", isbn: null, aliases: ["stats"], pdf_pages: 400, ingested_at: null, notes: "Read problems from the page image." },
  { id: "corp-finance-demo", course_code: null, title: "Corporate Finance Demo", authors: null, edition: null, isbn: null, aliases: ["finance"], pdf_pages: 600, ingested_at: null, notes: null },
];

const ITEM = {
  id: 1, kind: "exercise", ref: "5.23", chapter: 5, section: "5.2", title: "Commute Times", method: null, group_name: "Basic",
  start_page: 220, end_page: 221, printed_page: "198", snippet: null, data_files: ["commute.csv"], suspect: false, extra: {},
};

/** A tiny fake of the PostgREST / Storage endpoints the book tools call. */
function supabaseFixture() {
  return mockFetch((url, init) => {
    assert.equal(url.origin, SB_URL.toLowerCase(), "only the configured Supabase project is called");
    const p = url.pathname;
    const q = url.searchParams;
    if (p === "/rest/v1/tb_books") return { body: BOOKS };
    if (p === "/rest/v1/rpc/tb_book_stats") {
      const { p_book } = JSON.parse(init.body);
      return { body: p_book === "intro-stats" ? [{ kind: "exercise", n: 120 }, { kind: "example", n: 30 }] : [] };
    }
    if (p === "/rest/v1/tb_chunks") return { body: q.get("book_id") === "eq.intro-stats" ? [{ id: 9 }] : [] };
    if (p === "/rest/v1/tb_items") {
      const refs = q.get("ref") ?? "";
      return { body: refs.includes('"5.23"') ? [ITEM] : [] };
    }
    if (p === "/rest/v1/tb_pages") {
      return { body: [220, 221].map((n) => ({ pdf_page: n, printed_page: String(n - 22), chapter: 5, section: "5.2", header: null, image_path: `intro-stats/p${n}.png`, thumb_path: null })) };
    }
    if (p.startsWith("/storage/v1/object/sign/textbooks/")) return { body: { signedURL: `/object/sign/textbooks/x.png?token=abc` } };
  });
}

test("refVariants: dot and hyphen spellings are the same ref", () => {
  assert.ok(refVariants("3.1").includes("3-1"));
  assert.ok(refVariants("3-1").includes("3.1"));
  assert.ok(refVariants("14a-2").includes("14A-2"));
});

test("parseRef: common reference forms", () => {
  assert.deepEqual(parseRef("5.23"), { type: "item", kind: "exercise", ref: "5.23", explicit: false });
  assert.deepEqual(parseRef("problem 3-1"), { type: "item", kind: "problem", ref: "3-1", explicit: true });
  assert.deepEqual(parseRef("5.23-5.27"), { type: "range", kind: "exercise", from: "5.23", to: "5.27" });
  assert.deepEqual(parseRef("page 198"), { type: "printed", page: "198" });
  assert.deepEqual(parseRef("pdf 221"), { type: "pdf", page: 221 });
  assert.deepEqual(parseRef("chapter 5"), { type: "chapter", chapter: 5 });
  assert.deepEqual(parseRef("LG 3-1"), { type: "item", kind: "learning_goal", ref: "LG3-1", explicit: true });
  assert.deepEqual(parseRef("figure 1.15b"), { type: "item", kind: "figure", ref: "1.15b", explicit: true });
  assert.equal(parseRef("application 5.3").type, "group");
  assert.equal(parseRef("t table").type, "appendix");
  assert.deepEqual(parseRef("central limit theorem"), { type: "text", query: "central limit theorem" });
});

test("tools/list: exactly the 6 read-only book_* tools", async () => {
  const client = await connect();
  const tools = (await client.listTools()).tools;
  assert.deepEqual(tools.map((t) => t.name).sort(), ["book_ask", "book_find", "book_get_pages", "book_list", "book_outline", "book_search"]);
  for (const t of tools) {
    assert.equal(t.annotations.readOnlyHint, true, t.name);
    assert.doesNotMatch(t.description, new RegExp(["text", "book_"].join("")), `${t.name} description uses an old tool name`);
  }
});

test("book_list returns aliases, counts, ask_ready and manifest notes", async () => {
  mock = supabaseFixture();
  const client = await connect();
  const r = await call(client, "book_list");
  assert.equal(r.isError, undefined);
  assert.equal(r.data.count, 2);
  const stats = r.data.books.find((b) => b.id === "intro-stats");
  assert.deepEqual(stats.items, { exercise: 120, example: 30 });
  assert.equal(stats.ask_ready, true);
  assert.equal(stats.notes, "Read problems from the page image.");
  const fin = r.data.books.find((b) => b.id === "corp-finance-demo");
  assert.equal(fin.ask_ready, false);
  assert.equal(fin.notes, null);
});

test("book_find resolves an alias and a ref; unknown book is a clean error", async () => {
  mock = supabaseFixture();
  const client = await connect();
  const r = await call(client, "book_find", { book: "stats", ref: "5.23" });
  assert.equal(r.isError, undefined, JSON.stringify(r.content));
  assert.equal(r.data.book, "intro-stats");
  assert.equal(r.data.matches[0].ref, "5.23");
  assert.deepEqual(r.data.matches[0].pdf_pages, [220, 221]);
  const bad = await call(client, "book_find", { book: "nonesuch", ref: "5.23" });
  assert.equal(bad.isError, true);
  assert.match(bad.content[0].text, /No book matches "nonesuch"/);
  const which = await call(client, "book_find", { ref: "5.23" });
  assert.equal(which.isError, true);
  assert.match(which.content[0].text, /Which book\?/);
});

test("book_get_pages (link) returns signed URLs for every page of the item", async () => {
  mock = supabaseFixture();
  const client = await connect();
  const r = await call(client, "book_get_pages", { book: "stats", ref: "5.23", format: "link" });
  assert.equal(r.isError, undefined, JSON.stringify(r.content));
  assert.deepEqual(r.data.pages.map((p) => p.pdf_page), [220, 221]);
  assert.ok(r.data.pages.every((p) => p.url.startsWith(`${SB_URL}/storage/v1/object/sign/`)));
  assert.equal(r.data.links_expire_in_minutes, 15);
});

test("book_ask on a book without passages says it is not indexed for ask", async () => {
  mock = supabaseFixture();
  const client = await connect();
  const r = await call(client, "book_ask", { book: "finance", question: "What is the cost of capital?" });
  assert.equal(r.isError, true);
  assert.match(r.content[0].text, /not indexed for book_ask/);
});
