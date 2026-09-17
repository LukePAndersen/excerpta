/**
 * Textbook lookup tools.
 *
 * Every page of an ingested textbook is rendered to an image and indexed in
 * Supabase (tables tb_books / tb_pages / tb_items, private bucket "textbooks")
 * by Textbooks/_tools/ingest.py. These tools resolve a reference such as
 * "5.23", "example 6.2", "table 1.4", "figure 1.15b", "section 5.2", "page 198"
 * to its pages and hand back the page images, so Claude reads the problem from
 * the printed page rather than from extracted text.
 *
 * Rules baked in from the ingest:
 *   - Page text (tb_pages.body_text) is math-mangled and is SEARCH ONLY. It is never
 *     returned; only headlines from full-text search are, for ranking context.
 *   - An exercise's end_page is the next exercise's start page (inclusive), so a
 *     problem that spans a page break comes back as two images.
 *   - (kind, ref) is unique per book; a key word printed in two chapters exists
 *     once, under the first chapter. Search key words by text, not chapter.
 *   - Suspect items carry a note (e.g. exercise 1.21's misprinted data). Surface it.
 *
 * None of this touches the Canvas token, so it survives Canvas token expiry.
 */
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { SupabaseClient, SupabaseError } from "./supabase.js";

const MAX_PAGES_PER_CALL = 3;
const SIGNED_URL_TTL_SEC = 15 * 60;
const BOOK_CACHE_TTL_MS = 5 * 60_000;

interface Book {
  id: string;
  course_code: string | null;
  title: string;
  authors: string | null;
  edition: string | null;
  isbn: string | null;
  aliases: string[];
  pdf_pages: number | null;
  ingested_at: string | null;
}

interface Item {
  id: number;
  kind: string;
  ref: string;
  chapter: number | null;
  section: string | null;
  title: string | null;
  method: string | null;
  group_name: string | null;
  start_page: number;
  end_page: number | null;
  printed_page: string | null;
  snippet: string | null;
  data_files: string[];
  suspect: boolean;
  extra: Record<string, unknown>;
}

interface PageRow {
  pdf_page: number;
  printed_page: string | null;
  chapter: number | null;
  section: string | null;
  header: string | null;
  image_path: string | null;
  thumb_path: string | null;
}

const ok = (payload: unknown) => ({
  content: [{ type: "text" as const, text: JSON.stringify(payload, null, 2) }],
  structuredContent: payload as Record<string, unknown>,
});

const fail = (message: string) => ({
  content: [{ type: "text" as const, text: `Error: ${message}` }],
  isError: true,
});

async function guard<T>(fn: () => Promise<T>): Promise<T | ReturnType<typeof fail>> {
  try {
    return await fn();
  } catch (err) {
    if (err instanceof SupabaseError) return fail(err.message);
    return fail(err instanceof Error ? err.message : String(err));
  }
}

const ITEM_COLS =
  "id,kind,ref,chapter,section,title,method,group_name,start_page,end_page,printed_page,snippet,data_files,suspect,extra";
const PAGE_COLS = "pdf_page,printed_page,chapter,section,header,image_path,thumb_path";

/** Pages an item occupies (exercise end_page is inclusive; other kinds are one page). */
function itemPages(it: Item): number[] {
  const end = it.end_page && it.end_page > it.start_page ? it.end_page : it.start_page;
  const out: number[] = [];
  for (let p = it.start_page; p <= end; p++) out.push(p);
  return out;
}

function itemOut(it: Item) {
  return {
    kind: it.kind,
    ref: it.ref,
    title: it.title,
    method: it.method,
    group: it.group_name,
    chapter: it.chapter,
    section: it.section,
    printed_page: it.printed_page,
    pdf_pages: itemPages(it),
    data_files: it.data_files ?? [],
    suspect: it.suspect ? { note: (it.extra?.suspect_note as string) ?? "flagged during ingest" } : null,
  };
}

/* ------------------------------------------------------------------------- */
/* reference parsing                                                          */
/* ------------------------------------------------------------------------- */

type Parsed =
  | { type: "item"; kind: string; ref: string }
  | { type: "range"; from: string; to: string }
  | { type: "group"; group: string; section?: string; chapter?: number }
  | { type: "printed"; page: string }
  | { type: "pdf"; page: number }
  | { type: "chapter"; chapter: number }
  | { type: "appendix" }
  | { type: "text"; query: string };

const NUM = String.raw`(\d{1,2}\.\d{1,3})`;

export function parseRef(raw: string, kindHint?: string): Parsed {
  const s = raw.trim().replace(/\s+/g, " ");
  const lower = s.toLowerCase();
  let m: RegExpMatchArray | null;

  if ((m = lower.match(new RegExp(`^${NUM}\\s*[-–—to]+\\s*${NUM}$`)))) return { type: "range", from: m[1], to: m[2] };
  if ((m = lower.match(new RegExp(`^(?:ex|exercise|exercises|problem|prob|q|question)\\.?\\s*#?${NUM}$`))))
    return { type: "item", kind: "exercise", ref: m[1] };
  if ((m = lower.match(new RegExp(`^(?:example|examples|eg)\\.?\\s*${NUM}$`)))) return { type: "item", kind: "example", ref: m[1] };
  if ((m = lower.match(new RegExp(`^(?:table|tbl)\\.?\\s*${NUM}([a-z])?$`)))) return { type: "item", kind: "table", ref: m[1] + (m[2] ?? "") };
  if ((m = lower.match(new RegExp(`^(?:figure|fig)\\.?\\s*${NUM}\\s*\\(?([a-z])?\\)?$`)))) return { type: "item", kind: "figure", ref: m[1] + (m[2] ?? "") };
  if ((m = lower.match(new RegExp(`^(?:section|sec|§)\\.?\\s*${NUM}$`)))) return { type: "item", kind: "section", ref: m[1] };
  if ((m = lower.match(/^(?:chapter|ch|chap)\.?\s*(\d{1,2})$/))) return { type: "chapter", chapter: Number(m[1]) };
  if ((m = lower.match(/^(?:page|pg|p)\.?\s*([0-9]{1,4}|[ivxlc]{1,6})$/))) return { type: "printed", page: m[1] };
  if ((m = lower.match(/^pdf\.?\s*(?:page|p)?\s*(\d{1,4})$/))) return { type: "pdf", page: Number(m[1]) };
  if ((m = lower.match(new RegExp(`^(basic|application)(?:\\s+exercises)?\\s*${NUM}?$`))))
    return { type: "group", group: m[1] === "basic" ? "Basic" : "Application", section: m[2] };
  if ((m = lower.match(/^chapter exercises(?: and applications)?\s*(\d{1,2})?$/)))
    return { type: "group", group: "Chapter Exercises and Applications", chapter: m[1] ? Number(m[1]) : undefined };
  if (/^(appendix|appendix tables?|[a-z]-?\s?table|t table|z table|chi[- ]?square table|f table|binomial table|poisson table|normal table)$/.test(lower))
    return { type: "appendix" };
  if ((m = lower.match(new RegExp(`^${NUM}([a-z])?$`)))) {
    const kind = kindHint && kindHint !== "any" ? kindHint : m[2] ? "figure" : "exercise";
    return { type: "item", kind, ref: m[1] + (m[2] ?? "") };
  }
  return { type: "text", query: s };
}

/* ------------------------------------------------------------------------- */
/* lookups                                                                    */
/* ------------------------------------------------------------------------- */

class TextbookStore {
  private books: { value: Book[]; expires: number } | null = null;
  constructor(private readonly sb: SupabaseClient) {}

  async listBooks(): Promise<Book[]> {
    if (this.books && Date.now() < this.books.expires) return this.books.value;
    const rows = await this.sb.select<Book>("tb_books", {
      select: "id,course_code,title,authors,edition,isbn,aliases,pdf_pages,ingested_at",
    });
    this.books = { value: rows, expires: Date.now() + BOOK_CACHE_TTL_MS };
    return rows;
  }

  /** Resolve "101", "stats", "stats", "intro-stats" … to a book. Omitted → the only book, if there is one. */
  async resolveBook(alias?: string): Promise<Book> {
    const books = await this.listBooks();
    if (books.length === 0) throw new SupabaseError("No textbooks are ingested yet. Run Textbooks/_tools/ingest.py first.");
    const norm = (x: string) => x.toLowerCase().replace(/[\s_-]+/g, "");
    if (!alias || !alias.trim()) {
      if (books.length === 1) return books[0];
      throw new SupabaseError(
        `Which book? Pass "book" as one of: ${books.map((b) => `${b.id} (${b.course_code ?? "?"}; aliases: ${b.aliases.join(", ")})`).join(" | ")}`,
      );
    }
    const key = norm(alias);
    const hits = books.filter(
      (b) =>
        norm(b.id) === key ||
        b.aliases.some((a) => norm(a) === key) ||
        norm(b.course_code ?? "") === key ||
        (key.length >= 4 && (norm(b.title).includes(key) || b.aliases.some((a) => norm(a).includes(key)))),
    );
    if (hits.length === 1) return hits[0];
    if (hits.length === 0)
      throw new SupabaseError(
        `No textbook matches "${alias}". Known: ${books.map((b) => `${b.id} (${b.course_code ?? "?"}; aliases: ${b.aliases.join(", ")})`).join(" | ")}`,
      );
    throw new SupabaseError(`"${alias}" is ambiguous: ${hits.map((b) => b.id).join(", ")}. Use the id.`);
  }

  async item(book: string, kind: string, ref: string): Promise<Item | null> {
    const rows = await this.sb.select<Item>("tb_items", { select: ITEM_COLS, book_id: `eq.${book}`, kind: `eq.${kind}`, ref: `eq.${ref}` }, { limit: 1 });
    return rows[0] ?? null;
  }

  async items(book: string, params: Record<string, string>, limit = 200): Promise<Item[]> {
    return this.sb.select<Item>("tb_items", { select: ITEM_COLS, book_id: `eq.${book}`, ...params }, { limit, order: "start_page.asc,ref.asc" });
  }

  async pages(book: string, pdfPages: number[]): Promise<PageRow[]> {
    if (pdfPages.length === 0) return [];
    return this.sb.select<PageRow>("tb_pages", { select: PAGE_COLS, book_id: `eq.${book}`, pdf_page: `in.(${pdfPages.join(",")})` }, { order: "pdf_page.asc" });
  }

  async pageByPrinted(book: string, printed: string): Promise<PageRow | null> {
    const rows = await this.sb.select<PageRow>("tb_pages", { select: PAGE_COLS, book_id: `eq.${book}`, printed_page: `eq.${printed}` }, { limit: 2, order: "pdf_page.asc" });
    return rows[0] ?? null;
  }
}

/** Sort exercise refs numerically ("5.9" before "5.10"). */
function refNum(ref: string): [number, number] {
  const [a, b] = ref.split(".");
  return [Number(a), Number.parseInt(b ?? "0", 10)];
}

/* ------------------------------------------------------------------------- */
/* registration                                                               */
/* ------------------------------------------------------------------------- */

export function registerTextbookTools(server: McpServer, sb: SupabaseClient): void {
  const store = new TextbookStore(sb);
  const bookArg = z
    .string()
    .max(60)
    .optional()
    .describe('Book alias or id, e.g. "101", "stats", "stats", "intro-stats". Omit when only one book is ingested.');
  const RO = { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false };

  server.registerTool(
    "textbook_list_books",
    {
      title: "List ingested textbooks",
      description: `List the textbooks available for lookup, with their aliases and what was indexed.

Returns: { count, books: [{ id, course_code, title, authors, edition, isbn, aliases[], pdf_pages, ingested_at, items: { exercise, example, table, figure, section, keyword, datafile, ... } }] }

Use a book's id or any alias as the "book" argument of the other textbook_* tools.`,
      inputSchema: {},
      annotations: RO,
    },
    async () =>
      guard(async () => {
        const books = await store.listBooks();
        const out = [];
        for (const b of books) {
          const stats = await sb.rpc<{ kind: string; n: number }>("tb_book_stats", { p_book: b.id });
          out.push({ ...b, items: Object.fromEntries(stats.map((s) => [s.kind, Number(s.n)])) });
        }
        return ok({ count: out.length, books: out });
      }),
  );

  server.registerTool(
    "textbook_outline",
    {
      title: "Textbook outline (chapters, or one chapter in detail)",
      description: `Chapter map of a book, or the full structure of one chapter.

Args:
  - book (string, optional): alias/id. Omit if only one book is ingested.
  - chapter (number, optional): chapter number for the detailed view.

Without chapter → { book, chapters: [{ chapter, title, printed_pages, pdf_pages, sections, exercises, examples, tables, figures, keywords, datafiles }] }
With chapter → { book, chapter, title, sections: [{ ref, title, printed_page, pdf_page }], exercise_groups: [{ section, group, first, last, count, pdf_pages }], examples: [{ ref, title, method, printed_page, pdf_page }], tables: [...], figures: [...], keywords: [term…], datafiles: [name…] }

Use it to answer "what's in chapter 5", "which exercises are in section 5.3", or to find an example by method before calling textbook_get_pages.`,
      inputSchema: { book: bookArg, chapter: z.number().int().min(1).max(60).optional().describe("Chapter number for the detailed view") },
      annotations: RO,
    },
    async ({ book, chapter }) =>
      guard(async () => {
        const b = await store.resolveBook(book);
        const chapterItems = await store.items(b.id, { kind: "eq.chapter" }, 100);
        const titles = new Map(chapterItems.map((c) => [Number(c.ref), c.title]));
        if (chapter === undefined) {
          const stats = await sb.rpc<Record<string, unknown>>("tb_chapter_stats", { p_book: b.id });
          const chapters = stats.map((s) => ({
            chapter: Number(s.chapter),
            title: titles.get(Number(s.chapter)) ?? null,
            printed_pages: `${s.first_printed ?? "?"}–${s.last_printed ?? "?"}`,
            pdf_pages: `${s.first_pdf}–${s.last_pdf}`,
            sections: Number(s.sections),
            exercises: Number(s.exercises),
            examples: Number(s.examples),
            tables: Number(s.tables_),
            figures: Number(s.figures),
            keywords: Number(s.keywords),
            datafiles: Number(s.datafiles),
          }));
          return ok({ book: b.id, title: b.title, chapters });
        }
        const items = await store.items(b.id, { chapter: `eq.${chapter}` }, 1000);
        if (items.length === 0) return fail(`Chapter ${chapter} has no indexed items in ${b.id}.`);
        const by = (k: string) => items.filter((i) => i.kind === k);
        const groups = new Map<string, Item[]>();
        for (const e of by("exercise")) {
          const key = `${e.section ?? "?"}|${e.group_name ?? "?"}`;
          if (!groups.has(key)) groups.set(key, []);
          groups.get(key)!.push(e);
        }
        const exercise_groups = [...groups.entries()].map(([key, list]) => {
          list.sort((x, y) => refNum(x.ref)[1] - refNum(y.ref)[1]);
          const pages = [...new Set(list.flatMap(itemPages))].sort((x, y) => x - y);
          const [section, group] = key.split("|");
          return { section, group, first: list[0].ref, last: list[list.length - 1].ref, count: list.length, pdf_pages: `${pages[0]}–${pages[pages.length - 1]}` };
        });
        const brief = (i: Item) => ({ ref: i.ref, title: i.title, method: i.method ?? undefined, printed_page: i.printed_page, pdf_page: i.start_page });
        return ok({
          book: b.id,
          chapter,
          title: titles.get(chapter) ?? null,
          sections: by("section").map(brief),
          exercise_groups,
          examples: by("example").map(brief),
          tables: by("table").map(brief),
          figures: by("figure").map(brief),
          keywords: by("keyword").map((k) => k.ref),
          datafiles: by("datafile").map((d) => d.ref),
        });
      }),
  );

  server.registerTool(
    "textbook_find",
    {
      title: "Find an exercise, example, table, figure, section, page or term",
      description: `Resolve a reference to its location in the book (no images — use textbook_get_pages to see it).

Args:
  - book (string, optional): alias/id.
  - ref (string): what to find. Accepted forms:
      "5.23" (exercise)  ·  "5.23-5.27" (exercise range)  ·  "example 6.2"  ·  "table 1.4"  ·  "figure 1.15b"
      "section 5.2"  ·  "chapter 5"  ·  "page 198" (printed page)  ·  "pdf 221"
      "application 5.3" / "basic 5.3" (an exercise group in a section)  ·  "chapter exercises 5"
      "t table" / "appendix"  ·  any other text → searched as a key word / example method / section title
  - kind (string, optional): force how a bare "N.M" is read: exercise | example | table | figure | section. Default exercise.

Returns: { book, query, matches: [{ kind, ref, title, method, group, chapter, section, printed_page, pdf_pages[], data_files[], suspect }], note }

A match's pdf_pages are what textbook_get_pages needs. Exercises that cross a page break list two pages. If "suspect" is set, the book's printed data for that item is known to be wrong — say so when you show it.`,
      inputSchema: {
        book: bookArg,
        ref: z.string().min(1).max(120).describe('Reference, e.g. "5.23", "example 6.2", "page 198", "application 5.3", "central limit theorem"'),
        kind: z.enum(["any", "exercise", "example", "table", "figure", "section"]).default("any").describe('How to read a bare "N.M"'),
      },
      annotations: RO,
    },
    async ({ book, ref, kind }) =>
      guard(async () => {
        const b = await store.resolveBook(book);
        const p = parseRef(ref, kind);
        const done = (matches: unknown[], note?: string) => ok({ book: b.id, query: ref, parsed: p, count: matches.length, matches, note: note ?? null });

        switch (p.type) {
          case "item": {
            const it = await store.item(b.id, p.kind, p.ref);
            if (it) return done([itemOut(it)]);
            // fall back: same ref under any kind
            const any = await store.items(b.id, { ref: `eq.${p.ref}` }, 10);
            if (any.length) return done(any.map(itemOut), `No ${p.kind} ${p.ref}; showing other items with that number.`);
            return fail(`${p.kind} ${p.ref} is not indexed in ${b.id}. Check the chapter with textbook_outline.`);
          }
          case "range": {
            const [c1, n1] = refNum(p.from);
            const [c2, n2] = refNum(p.to);
            if (c1 !== c2) return fail("A range must stay inside one chapter, e.g. 5.23-5.27.");
            const list = await store.items(b.id, { kind: "eq.exercise", chapter: `eq.${c1}` }, 500);
            const hit = list.filter((e) => { const n = refNum(e.ref)[1]; return n >= n1 && n <= n2; }).sort((x, y) => refNum(x.ref)[1] - refNum(y.ref)[1]);
            return hit.length ? done(hit.map(itemOut)) : fail(`No exercises ${p.from}–${p.to} in ${b.id}.`);
          }
          case "group": {
            const params: Record<string, string> = { kind: "eq.exercise", group_name: `eq.${p.group}` };
            if (p.section) params.section = `eq.${p.section}`;
            if (p.chapter) params.chapter = `eq.${p.chapter}`;
            if (!p.section && !p.chapter) return fail('Say which section or chapter, e.g. "application 5.3" or "chapter exercises 5".');
            const list = (await store.items(b.id, params, 500)).sort((x, y) => refNum(x.ref)[1] - refNum(y.ref)[1]);
            return list.length ? done(list.map(itemOut)) : fail(`No ${p.group} exercises found for ${p.section ?? `chapter ${p.chapter}`}.`);
          }
          case "chapter": {
            const it = await store.item(b.id, "chapter", String(p.chapter));
            return it ? done([itemOut(it)], "Use textbook_outline for the chapter's contents.") : fail(`Chapter ${p.chapter} not found.`);
          }
          case "printed": {
            const pg = await store.pageByPrinted(b.id, p.page);
            if (!pg) return fail(`No page printed "${p.page}" in ${b.id}.`);
            const onPage = await store.items(b.id, { start_page: `eq.${pg.pdf_page}`, kind: `in.(exercise,example,table,figure,section)` }, 100);
            return done([{ kind: "page", printed_page: pg.printed_page, pdf_pages: [pg.pdf_page], chapter: pg.chapter, section: pg.section, header: pg.header, items_starting_here: onPage.map((i) => `${i.kind} ${i.ref}`) }]);
          }
          case "pdf": {
            const [pg] = await store.pages(b.id, [p.page]);
            if (!pg) return fail(`pdf page ${p.page} is out of range for ${b.id}.`);
            const onPage = await store.items(b.id, { start_page: `eq.${pg.pdf_page}`, kind: `in.(exercise,example,table,figure,section)` }, 100);
            return done([{ kind: "page", printed_page: pg.printed_page, pdf_pages: [pg.pdf_page], chapter: pg.chapter, section: pg.section, header: pg.header, items_starting_here: onPage.map((i) => `${i.kind} ${i.ref}`) }]);
          }
          case "appendix": {
            const it = await store.item(b.id, "appendix", "Appendix Tables");
            return it
              ? done([itemOut(it)], "Appendix tables are not itemized; this is the first appendix page. Page forward with textbook_get_pages pdf_pages (the t table and chi-square table follow the normal table).")
              : fail("No appendix marker in this book.");
          }
          case "text": {
            const items = await sb.rpc<Item & { score: number }>("tb_search_items", { p_book: b.id, p_query: p.query, p_kind: null, p_chapter: null, p_limit: 12 });
            const pages = await sb.rpc<{ pdf_page: number; printed_page: string; chapter: number; section: string; headline: string; rank: number }>(
              "tb_search_pages",
              { p_book: b.id, p_query: p.query, p_chapter: null, p_limit: 6 },
            );
            const matches: unknown[] = [
              ...items.map((i) => ({ ...itemOut(i), score: Number(i.score.toFixed(2)) })),
              ...pages.map((pg) => ({ kind: "page", printed_page: pg.printed_page, pdf_pages: [pg.pdf_page], chapter: pg.chapter, section: pg.section, headline: pg.headline.replace(/\s+/g, " ") })),
            ];
            return matches.length
              ? done(matches, "Text search. Items are key words / examples / sections matched by name; pages are full-text hits (headline is extracted text — math in it is unreliable, read the page image).")
              : fail(`Nothing matched "${p.query}" in ${b.id}.`);
          }
        }
      }),
  );

  server.registerTool(
    "textbook_get_pages",
    {
      title: "Get page images for a reference or page numbers",
      description: `Return page images (inline) and/or time-limited links for a reference or explicit pages. THIS is how to read an exercise: the text layer is unreliable for math, so always work from the image.

Args:
  - book (string, optional): alias/id.
  - ref (string, optional): same forms as textbook_find ("5.23", "example 6.2", "page 198", "figure 1.15b"...). Resolves to the pages that item occupies.
  - pdf_pages (number[], optional): explicit pdf page numbers instead of ref (max ${MAX_PAGES_PER_CALL}).
  - format ("both" | "inline" | "link"): "inline" returns image content blocks; "link" returns ${SIGNED_URL_TTL_SEC / 60}-minute signed URLs only (lighter); "both" (default) returns both.

Returns: image blocks (one per page, in order) plus a JSON block { book, ref, item, pages: [{ pdf_page, printed_page, chapter, section, url, thumb_url }], note }.

At most ${MAX_PAGES_PER_CALL} pages per call — an exercise never needs more; for a longer stretch call again with the next pdf_pages. Any "suspect" note on the item must be passed on to the reader.`,
      inputSchema: {
        book: bookArg,
        ref: z.string().min(1).max(120).optional().describe("Reference to show"),
        pdf_pages: z.array(z.number().int().min(1).max(5000)).min(1).max(MAX_PAGES_PER_CALL).optional().describe("Explicit pdf page numbers"),
        format: z.enum(["both", "inline", "link"]).default("both"),
      },
      annotations: RO,
    },
    async ({ book, ref, pdf_pages, format }) =>
      guard(async () => {
        const b = await store.resolveBook(book);
        let wanted: number[] = [];
        let item: ReturnType<typeof itemOut> | null = null;
        let note: string | null = null;

        if (pdf_pages?.length) {
          wanted = [...new Set(pdf_pages)].sort((x, y) => x - y);
        } else if (ref) {
          const p = parseRef(ref);
          if (p.type === "item") {
            const it = (await store.item(b.id, p.kind, p.ref)) ?? (await store.items(b.id, { ref: `eq.${p.ref}` }, 1))[0];
            if (!it) return fail(`${p.kind} ${p.ref} is not indexed in ${b.id}.`);
            item = itemOut(it);
            wanted = itemPages(it);
          } else if (p.type === "printed") {
            const pg = await store.pageByPrinted(b.id, p.page);
            if (!pg) return fail(`No page printed "${p.page}" in ${b.id}.`);
            wanted = [pg.pdf_page];
          } else if (p.type === "pdf") {
            wanted = [p.page];
          } else if (p.type === "chapter" || p.type === "appendix") {
            const it = await store.item(b.id, p.type === "chapter" ? "chapter" : "appendix", p.type === "chapter" ? String(p.chapter) : "Appendix Tables");
            if (!it) return fail(`Not found: ${ref}`);
            item = itemOut(it);
            wanted = [it.start_page];
          } else {
            return fail(`"${ref}" resolves to several items. Call textbook_find first, then pass one ref or pdf_pages.`);
          }
        } else {
          return fail("Pass either ref or pdf_pages.");
        }

        if (wanted.length > MAX_PAGES_PER_CALL) {
          note = `Item spans ${wanted.length} pages; showing the first ${MAX_PAGES_PER_CALL}. Next: pdf_pages [${wanted.slice(MAX_PAGES_PER_CALL).join(", ")}].`;
          wanted = wanted.slice(0, MAX_PAGES_PER_CALL);
        }

        const rows = await store.pages(b.id, wanted);
        if (rows.length === 0) return fail(`Pages ${wanted.join(", ")} are out of range for ${b.id} (${b.pdf_pages ?? "?"} pdf pages).`);

        const content: Array<{ type: "image"; data: string; mimeType: string } | { type: "text"; text: string }> = [];
        const pages = [];
        for (const r of rows) {
          if (!r.image_path) continue;
          const url = format === "inline" ? null : await sb.signedUrl(r.image_path, SIGNED_URL_TTL_SEC);
          const thumb_url = format === "inline" || !r.thumb_path ? null : await sb.signedUrl(r.thumb_path, SIGNED_URL_TTL_SEC);
          if (format !== "link") {
            const { bytes, mimeType } = await sb.download(r.image_path);
            content.push({ type: "image", data: bytes.toString("base64"), mimeType: mimeType.startsWith("image/") ? mimeType : "image/png" });
          }
          pages.push({ pdf_page: r.pdf_page, printed_page: r.printed_page, chapter: r.chapter, section: r.section, url, thumb_url });
        }
        const payload = {
          book: b.id,
          ref: ref ?? null,
          item,
          pages,
          links_expire_in_minutes: format === "inline" ? null : SIGNED_URL_TTL_SEC / 60,
          note: [note, item?.suspect ? `SUSPECT DATA: ${item.suspect.note}` : null].filter(Boolean).join(" ") || null,
        };
        content.push({ type: "text", text: JSON.stringify(payload, null, 2) });
        return { content, structuredContent: payload as Record<string, unknown> };
      }),
  );

  server.registerTool(
    "textbook_search",
    {
      title: "Search a textbook",
      description: `Full-text search across a book's pages plus name search over indexed items (key words, examples by method, sections, data files).

Args:
  - book (string, optional): alias/id.
  - query (string): words or a phrase, e.g. "central limit theorem", "Pareto diagram", "hypothesis test two proportions".
  - scope ("all" | "pages" | "items"): default "all".
  - kind (string, optional): limit items to one kind: keyword | example | section | datafile | table | figure | exercise.
  - chapter (number, optional): limit to one chapter.
  - limit (number): per scope, 1–25, default 8.

Returns: { book, query, items: [{ kind, ref, title, method, chapter, section, printed_page, pdf_pages[], score }], pages: [{ pdf_page, printed_page, chapter, section, headline, rank }] }

Page headlines come from extracted text where math is mangled — use them to pick a page, then textbook_get_pages to read it.`,
      inputSchema: {
        book: bookArg,
        query: z.string().min(2).max(200),
        scope: z.enum(["all", "pages", "items"]).default("all"),
        kind: z.enum(["keyword", "example", "section", "datafile", "table", "figure", "exercise"]).optional(),
        chapter: z.number().int().min(1).max(60).optional(),
        limit: z.number().int().min(1).max(25).default(8),
      },
      annotations: RO,
    },
    async ({ book, query, scope, kind, chapter, limit }) =>
      guard(async () => {
        const b = await store.resolveBook(book);
        const items =
          scope === "pages"
            ? []
            : await sb.rpc<Item & { score: number }>("tb_search_items", { p_book: b.id, p_query: query, p_kind: kind ?? null, p_chapter: chapter ?? null, p_limit: limit });
        const pages =
          scope === "items"
            ? []
            : await sb.rpc<{ pdf_page: number; printed_page: string; chapter: number; section: string; headline: string; rank: number }>("tb_search_pages", {
                p_book: b.id,
                p_query: query,
                p_chapter: chapter ?? null,
                p_limit: limit,
              });
        return ok({
          book: b.id,
          query,
          items: items.map((i) => ({ ...itemOut(i), score: Number(i.score.toFixed(2)) })),
          pages: pages.map((pg) => ({ pdf_page: pg.pdf_page, printed_page: pg.printed_page, chapter: pg.chapter, section: pg.section, headline: pg.headline.replace(/\s+/g, " "), rank: Number(pg.rank.toFixed(3)) })),
        });
      }),
  );
}
