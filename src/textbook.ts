/**
 * Textbook tools.
 *
 * Two layers, both in Supabase (private bucket "textbooks", RLS on with no policies):
 *
 *   lookup layer   tb_books / tb_pages / tb_items. Every page of an ingested textbook is an
 *                  image; these tools resolve a reference such as "5.23", "problem 3-1",
 *                  "example 6.2", "table 1.4", "LG 3-1", "section 5.2", "page 198" to its pages
 *                  and hand back the page images.
 *   content layer  tb_chunks. Passages of clean text with full-text + gte-small embeddings
 *                  (Edge Function tb-embed). textbook_ask answers "what does the book say about X"
 *                  from them. Only books whose text is clean have chunks.
 *
 * Rules that hold for every book:
 *   - "page N" always resolves through tb_pages.printed_page. There is no folio offset in code.
 *     A printed page can be more than one row (tall e-book pages are split into several images).
 *   - Refs are stored as the book prints them ("5.23" in one book, "3-1" in another). "3.1" and
 *     "3-1" are treated as the same reference, and "exercise" / "problem" are synonyms.
 *   - (kind, ref) is unique per book; a key word printed in two chapters exists once.
 *   - Suspect items carry a note (publisher misprints). Surface it.
 *   - Image paths come from tb_pages.image_path; nothing is built from a pattern.
 *
 * Book-specific:
 *   - intro-stats: page text is math-mangled and is SEARCH ONLY (never returned). No chunks.
 *   - corp-finance-demo: text is clean; pdf_page is a sequential image number, not a PDF page.
 *
 * None of this touches the Canvas token, so it survives Canvas token expiry.
 */
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { SupabaseClient, SupabaseError } from "./supabase.js";

const MAX_PAGES_PER_CALL = 3;
const SIGNED_URL_TTL_SEC = 15 * 60;
const BOOK_CACHE_TTL_MS = 5 * 60_000;
const EMBED_FUNCTION = "tb-embed";
/** gte-small cosine similarity of the best passage below which an answer is flagged as weak. */
const LOW_CONFIDENCE_SIMILARITY = 0.83;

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

interface PageModel {
  printed_to_pdf?: Record<string, number[]>;
  approx_printed_pages?: string[];
  no_marker_printed_pages?: string[];
  note?: string;
}

interface Chunk {
  id: number;
  book_id: string;
  chapter: number | null;
  section_ref: string | null;
  heading_path: string | null;
  kind: string;
  start_page: number | null;
  end_page: number | null;
  printed_start: string | null;
  printed_end: string | null;
  text: string;
  extra: Record<string, unknown>;
  fts_rank: number;
  similarity: number;
  score: number;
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

/** Every kind tb_items can hold (the DB CHECK constraint mirrors this list). */
const ITEM_KINDS = [
  "chapter",
  "section",
  "exercise",
  "problem",
  "question",
  "self_test",
  "example",
  "figure",
  "table",
  "exhibit",
  "equation",
  "learning_goal",
  "time_out",
  "box",
  "keyword",
  "definition",
  "datafile",
  "appendix",
  "index",
] as const;

/** Kinds that can stand in for each other when the asked-for kind has no such ref in the book. */
const KIND_FALLBACKS: Record<string, string[]> = {
  exercise: ["exercise", "problem", "question", "exhibit"],
  problem: ["problem", "exercise"],
  question: ["question", "exercise"],
  // a book that labels everything "Exhibit N.N" has no figures or tables of its own, and the other way round
  figure: ["figure", "exhibit"],
  table: ["table", "exhibit"],
  exhibit: ["exhibit", "figure", "table"],
};

/** Pages an item occupies (end_page is inclusive; most kinds are one page). */
function itemPages(it: Item): number[] {
  const end = it.end_page && it.end_page > it.start_page ? it.end_page : it.start_page;
  const out: number[] = [];
  for (let p = it.start_page; p <= end; p++) out.push(p);
  return out;
}

function itemOut(it: Item) {
  const x = it.extra ?? {};
  const note = (x.suspect_note as string) ?? (x.note as string) ?? null;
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
    page_approx: x.page_approx === true ? true : undefined,
    learning_goals: Array.isArray(x.lg) && x.lg.length ? (x.lg as string[]) : undefined,
    note: !it.suspect && note ? note : undefined,
    data_files: it.data_files ?? [],
    suspect: it.suspect ? { note: note ?? "flagged during ingest" } : null,
  };
}

/* ------------------------------------------------------------------------- */
/* reference parsing                                                          */
/* ------------------------------------------------------------------------- */

type Parsed =
  | { type: "item"; kind: string; ref: string; explicit: boolean }
  | { type: "range"; kind: string; from: string; to: string }
  | { type: "group"; group: string; section?: string; chapter?: number }
  | { type: "printed"; page: string }
  | { type: "pdf"; page: number }
  | { type: "chapter"; chapter: number }
  | { type: "appendix" }
  | { type: "text"; query: string };

/** "5.23", "3-1", "14A-2": chapter, a dot or hyphen, a number. */
const NUM = String.raw`(\d{1,2}[a-z]?[.-]\d{1,3})`;

/** "3.1" <-> "3-1" (and the stored upper-case form of an appendix letter, "14a-2" -> "14A-2"). */
export function refVariants(ref: string): string[] {
  const out = new Set<string>();
  for (const r of [ref, ref.toUpperCase(), ref.toLowerCase()]) {
    out.add(r);
    out.add(r.replace(/^(\d{1,2}[A-Za-z]?)[.-](\d)/, "$1-$2"));
    out.add(r.replace(/^(\d{1,2}[A-Za-z]?)[.-](\d)/, "$1.$2"));
  }
  // "1.15b" is stored lower-case; "14A-2" upper-case: keep the letter case variants of the suffix too
  for (const r of [...out]) {
    const m = r.match(/^(\d{1,2})([A-Za-z]?)([.-]\d{1,3})([A-Za-z]?)$/);
    if (m) {
      out.add(`${m[1]}${m[2].toUpperCase()}${m[3]}${m[4].toLowerCase()}`);
    }
  }
  return [...out];
}

/** Numeric sort key for "5.9" / "5-10" / "14A-2" (second number). */
function refNum(ref: string): [number, number] {
  const m = ref.match(/^(\d{1,2})[A-Za-z]?[.-](\d{1,3})/);
  return m ? [Number(m[1]), Number(m[2])] : [0, 0];
}

export function parseRef(raw: string, kindHint?: string): Parsed {
  const s = raw.trim().replace(/\s+/g, " ");
  const lower = s.toLowerCase();
  let m: RegExpMatchArray | null;
  const item = (kind: string, ref: string): Parsed => ({ type: "item", kind, ref, explicit: true });

  // ranges: "5.23-5.27", "3-1 to 3-5", "problems 3-1 through 3-5"
  if ((m = lower.match(new RegExp(`^(?:(exhibits?|exh|ex|exercises?|problems?|prob|questions?)\\.?\\s*)?${NUM}\\s*(?:-|–|—|to|through|thru)\\s*${NUM}$`)))) {
    const kind = !m[1] ? "exercise" : m[1].startsWith("exh") ? "exhibit" : m[1].startsWith("q") ? "question" : m[1].startsWith("p") ? "problem" : "exercise";
    return { type: "range", kind, from: m[2], to: m[3] };
  }
  if ((m = lower.match(new RegExp(`^(?:exhibit|exhibits|exh)\\.?\\s*${NUM}\\s*\\(?([a-z])?\\)?$`)))) return item("exhibit", m[1] + (m[2] ?? ""));
  if ((m = lower.match(new RegExp(`^(?:ex|exercise|exercises)\\.?\\s*#?${NUM}$`)))) return item("exercise", m[1]);
  if ((m = lower.match(new RegExp(`^(?:problem|problems|prob)\\.?\\s*#?${NUM}$`)))) return item("problem", m[1]);
  if ((m = lower.match(new RegExp(`^(?:q|question|questions)\\.?\\s*#?${NUM}$`)))) return item("question", m[1]);
  if ((m = lower.match(new RegExp(`^(?:self[- ]?test(?: problem)?|st)\\.?\\s*#?${NUM}$`)))) return item("self_test", m[1]);
  if ((m = lower.match(new RegExp(`^(?:example|examples|eg)\\.?\\s*${NUM}$`)))) return item("example", m[1]);
  if ((m = lower.match(new RegExp(`^(?:lg|learning goal|learning goals)\\s*${NUM}$`)))) return item("learning_goal", `LG${m[1].replace(".", "-")}`);
  if ((m = lower.match(new RegExp(`^(?:time ?out|to)\\s*${NUM}$`)))) return item("time_out", m[1]);
  if ((m = lower.match(new RegExp(`^(?:equation|eq|eqn|formula)\\.?\\s*\\(?${NUM}\\)?$`)))) return item("equation", m[1]);
  if ((m = lower.match(/^(?:appendix )?(?:table|tbl)\.?\s*([a-z])[-. ]?(\d{1,2})$/))) return item("table", `${m[1].toUpperCase()}-${m[2]}`);
  if ((m = lower.match(new RegExp(`^(?:table|tbl)\\.?\\s*${NUM}([a-z])?$`)))) return item("table", m[1] + (m[2] ?? ""));
  if ((m = lower.match(new RegExp(`^(?:figure|fig)\\.?\\s*${NUM}\\s*\\(?([a-z])?\\)?$`)))) return item("figure", m[1] + (m[2] ?? ""));
  if ((m = lower.match(/^(?:section|sec|§)\.?\s*(\d{1,2}\.\d{1,2}\.\d{1,2})$/))) return item("section", m[1]);
  if ((m = lower.match(new RegExp(`^(?:section|sec|§)\\.?\\s*${NUM}$`)))) return item("section", m[1]);
  if ((m = lower.match(/^appendix\s*(\d{1,2}[a-z])$/))) return item("appendix", m[1].toUpperCase());
  if ((m = lower.match(/^appendix\s*(\d{1,2})[.-](\d{1,2})$/))) return item("appendix", `${m[1]}.${m[2]}`);
  if ((m = lower.match(/^(?:chapter|ch|chap)\.?\s*(\d{1,2})$/))) return { type: "chapter", chapter: Number(m[1]) };
  if ((m = lower.match(/^(?:page|pg|p)\.?\s*([0-9]{1,4}|[ivxlc]{1,7})$/))) return { type: "printed", page: m[1] };
  if ((m = lower.match(/^pdf\.?\s*(?:page|p)?\s*(\d{1,4})$/))) return { type: "pdf", page: Number(m[1]) };
  if ((m = lower.match(new RegExp(`^(basic|application|intermediate|advanced)(?:\\s+(?:exercises|problems))?\\s*(?:${NUM}|(?:chapter |ch\\.? ?)?(\\d{1,2}))?$`)))) {
    const group = m[1][0].toUpperCase() + m[1].slice(1);
    return { type: "group", group, section: m[2]?.replace("-", "."), chapter: m[3] ? Number(m[3]) : undefined };
  }
  if ((m = lower.match(/^chapter exercises(?: and applications)?\s*(\d{1,2})?$/)))
    return { type: "group", group: "Chapter Exercises and Applications", chapter: m[1] ? Number(m[1]) : undefined };
  if (/^(appendix|appendix tables?|[a-z]-?\s?table|t table|z table|chi[- ]?square table|f table|binomial table|poisson table|normal table|present value tables?|future value tables?|pv tables?|fv tables?|annuity tables?)$/.test(lower))
    return { type: "appendix" };
  if ((m = lower.match(new RegExp(`^${NUM}([a-z])?$`)))) {
    const kind = kindHint && kindHint !== "any" ? kindHint : m[2] ? "figure" : "exercise";
    return { type: "item", kind, ref: m[1] + (m[2] ?? ""), explicit: Boolean(kindHint && kindHint !== "any") };
  }
  return { type: "text", query: s };
}

/* ------------------------------------------------------------------------- */
/* lookups                                                                    */
/* ------------------------------------------------------------------------- */

class TextbookStore {
  private books: { value: Book[]; expires: number } | null = null;
  private models = new Map<string, { value: PageModel; expires: number }>();
  constructor(private readonly sb: SupabaseClient) {}

  async listBooks(): Promise<Book[]> {
    if (this.books && Date.now() < this.books.expires) return this.books.value;
    const rows = await this.sb.select<Book>("tb_books", {
      select: "id,course_code,title,authors,edition,isbn,aliases,pdf_pages,ingested_at",
    });
    this.books = { value: rows, expires: Date.now() + BOOK_CACHE_TTL_MS };
    return rows;
  }

  /** Resolve "101", "finance", "stats", "finance", "intro-stats" … to a book. Omitted → the only book, if there is one. */
  async resolveBook(alias?: string): Promise<Book> {
    const books = await this.listBooks();
    if (books.length === 0) throw new SupabaseError("No textbooks are ingested yet.");
    const norm = (x: string) => x.toLowerCase().replace(/[\s_-]+/g, "");
    const known = () => books.map((b) => `${b.id} (${b.course_code ?? "?"}; aliases: ${b.aliases.join(", ")})`).join(" | ");
    if (!alias || !alias.trim()) {
      if (books.length === 1) return books[0];
      throw new SupabaseError(`Which book? Pass "book" as one of: ${known()}`);
    }
    const key = norm(alias);
    const exact = books.filter((b) => norm(b.id) === key || b.aliases.some((a) => norm(a) === key) || norm(b.course_code ?? "") === key);
    if (exact.length === 1) return exact[0];
    const hits = exact.length
      ? exact
      : books.filter((b) => key.length >= 4 && (norm(b.title).includes(key) || b.aliases.some((a) => norm(a).includes(key))));
    if (hits.length === 1) return hits[0];
    if (hits.length === 0) throw new SupabaseError(`No textbook matches "${alias}". Known: ${known()}`);
    throw new SupabaseError(`"${alias}" is ambiguous: ${hits.map((b) => b.id).join(", ")}. Use the id.`);
  }

  /** The book's page model from its manifest (printed → pdf map, approximate pages). Empty for PDF books. */
  async pageModel(book: string): Promise<PageModel> {
    const hit = this.models.get(book);
    if (hit && Date.now() < hit.expires) return hit.value;
    const rows = await this.sb.select<{ page_model: PageModel | null }>("tb_books", { select: "page_model:manifest->page_model", id: `eq.${book}` }, { limit: 1 });
    const value = rows[0]?.page_model ?? {};
    this.models.set(book, { value, expires: Date.now() + BOOK_CACHE_TTL_MS });
    return value;
  }

  /** One item by kind + ref, trying "3.1"/"3-1" spellings and, unless the kind was explicit and exists, sibling kinds. */
  async findItem(book: string, kind: string, ref: string): Promise<Item | null> {
    const kinds = KIND_FALLBACKS[kind] ?? [kind];
    const refs = refVariants(ref);
    const rows = await this.sb.select<Item>(
      "tb_items",
      { select: ITEM_COLS, book_id: `eq.${book}`, kind: `in.(${kinds.join(",")})`, ref: `in.(${refs.map((r) => `"${r}"`).join(",")})` },
      { limit: 20 },
    );
    if (rows.length === 0) return null;
    rows.sort((a, b) => kinds.indexOf(a.kind) - kinds.indexOf(b.kind) || refs.indexOf(a.ref) - refs.indexOf(b.ref));
    return rows[0];
  }

  /** Any item carrying this number, whatever its kind. */
  async itemsByRef(book: string, ref: string, limit = 10): Promise<Item[]> {
    return this.items(book, { ref: `in.(${refVariants(ref).map((r) => `"${r}"`).join(",")})` }, limit);
  }

  async items(book: string, params: Record<string, string>, limit = 200): Promise<Item[]> {
    return this.sb.select<Item>("tb_items", { select: ITEM_COLS, book_id: `eq.${book}`, ...params }, { limit, order: "start_page.asc,ref.asc" });
  }

  async pages(book: string, pdfPages: number[]): Promise<PageRow[]> {
    if (pdfPages.length === 0) return [];
    return this.sb.select<PageRow>("tb_pages", { select: PAGE_COLS, book_id: `eq.${book}`, pdf_page: `in.(${pdfPages.join(",")})` }, { order: "pdf_page.asc" });
  }

  /**
   * Every row for a printed page ("198", "xiv"). Always through tb_pages.printed_page; if the book's
   * e-book edition has no marker for that page, the manifest's printed → pdf map says where it sits.
   */
  async pagesByPrinted(book: string, printed: string): Promise<{ rows: PageRow[]; approx: boolean; viaMap: boolean }> {
    const key = /^\d+$/.test(printed) ? String(Number(printed)) : printed.toLowerCase();
    const model = await this.pageModel(book);
    const approx = (model.approx_printed_pages ?? []).includes(key) || (model.no_marker_printed_pages ?? []).includes(key);
    let rows = await this.sb.select<PageRow>("tb_pages", { select: PAGE_COLS, book_id: `eq.${book}`, printed_page: `eq.${key}` }, { limit: 12, order: "pdf_page.asc" });
    let viaMap = false;
    const mapped = model.printed_to_pdf?.[key];
    if (mapped?.length && (rows.length === 0 || mapped.some((p) => !rows.some((r) => r.pdf_page === p)))) {
      const all = [...new Set([...rows.map((r) => r.pdf_page), ...mapped])].sort((a, b) => a - b).slice(0, 12);
      viaMap = rows.length === 0;
      rows = await this.pages(book, all);
    }
    return { rows, approx, viaMap };
  }

  async hasChunks(book: string): Promise<boolean> {
    const rows = await this.sb.select<{ id: number }>("tb_chunks", { select: "id", book_id: `eq.${book}` }, { limit: 1 });
    return rows.length > 0;
  }
}

const APPROX_NOTE =
  "The publisher's e-book does not mark exactly where this printed page begins, so the page number is an estimate (the content shown is complete).";

/* ------------------------------------------------------------------------- */
/* registration                                                               */
/* ------------------------------------------------------------------------- */

export function registerTextbookTools(server: McpServer, sb: SupabaseClient): void {
  const store = new TextbookStore(sb);
  const bookArg = z
    .string()
    .max(60)
    .optional()
    .describe('Book alias or id, e.g. "101", "stats", "intro-stats", "201", "finance", "corp-finance-demo". Omit when only one book is ingested.');
  const RO = { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false };

  server.registerTool(
    "textbook_list_books",
    {
      title: "List ingested textbooks",
      description: `List the textbooks available for lookup, with their aliases and what was indexed.

Returns: { count, books: [{ id, course_code, title, authors, edition, isbn, aliases[], pdf_pages, ingested_at, items: { exercise, problem, question, example, table, figure, section, keyword, ... }, ask_ready }] }

"ask_ready" is true when the book has text passages indexed for textbook_ask. Use a book's id or any alias as the "book" argument of the other textbook_* tools.`,
      inputSchema: {},
      annotations: RO,
    },
    async () =>
      guard(async () => {
        const books = await store.listBooks();
        const out = [];
        for (const b of books) {
          const stats = await sb.rpc<{ kind: string; n: number }>("tb_book_stats", { p_book: b.id });
          out.push({ ...b, items: Object.fromEntries(stats.map((s) => [s.kind, Number(s.n)])), ask_ready: await store.hasChunks(b.id) });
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

Without chapter → { book, chapters: [{ chapter, title, printed_pages, pdf_pages, items: { section, exercise | problem, question, example, table, figure, ... } }] }
With chapter → { book, chapter, title, sections, learning_goals, exercise_groups: [{ kind, section, group, first, last, count, pdf_pages }], questions, examples, tables, figures, equations, time_outs, self_tests, boxes, keywords, datafiles }

Use it to answer "what's in chapter 5", "which problems are in chapter 3", or to find an example before calling textbook_get_pages.`,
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
          const counts = await sb.rpc<{ chapter: number | null; kind: string; n: number }>("tb_kind_counts", { p_book: b.id });
          const byCh = new Map<number, Record<string, number>>();
          for (const c of counts) {
            if (c.chapter === null || c.kind === "chapter") continue;
            if (!byCh.has(c.chapter)) byCh.set(c.chapter, {});
            byCh.get(c.chapter)![c.kind] = Number(c.n);
          }
          const chapters = stats.map((s) => ({
            chapter: Number(s.chapter),
            title: titles.get(Number(s.chapter)) ?? null,
            printed_pages: `${s.first_printed ?? "?"}–${s.last_printed ?? "?"}`,
            pdf_pages: `${s.first_pdf}–${s.last_pdf}`,
            items: byCh.get(Number(s.chapter)) ?? {},
          }));
          return ok({ book: b.id, title: b.title, chapters });
        }
        const items = await store.items(b.id, { chapter: `eq.${chapter}` }, 1000);
        if (items.length === 0) return fail(`Chapter ${chapter} has no indexed items in ${b.id}.`);
        const by = (k: string) => items.filter((i) => i.kind === k);
        const groups = new Map<string, Item[]>();
        for (const e of items.filter((i) => i.kind === "exercise" || i.kind === "problem")) {
          const key = `${e.kind}|${e.section ?? ""}|${e.group_name ?? ""}`;
          if (!groups.has(key)) groups.set(key, []);
          groups.get(key)!.push(e);
        }
        const exercise_groups = [...groups.entries()].map(([key, list]) => {
          list.sort((x, y) => refNum(x.ref)[1] - refNum(y.ref)[1]);
          const pages = [...new Set(list.flatMap(itemPages))].sort((x, y) => x - y);
          const [kind, section, group] = key.split("|");
          return { kind, section: section || null, group: group || null, first: list[0].ref, last: list[list.length - 1].ref, count: list.length, pdf_pages: `${pages[0]}–${pages[pages.length - 1]}` };
        });
        const brief = (i: Item) => ({ ref: i.ref, title: i.title, method: i.method ?? undefined, printed_page: i.printed_page, pdf_page: i.start_page });
        const span = (list: Item[]) => {
          if (!list.length) return null;
          const sorted = [...list].sort((x, y) => refNum(x.ref)[1] - refNum(y.ref)[1]);
          return { first: sorted[0].ref, last: sorted[sorted.length - 1].ref, count: sorted.length, printed_page: sorted[0].printed_page, pdf_page: sorted[0].start_page };
        };
        return ok({
          book: b.id,
          chapter,
          title: titles.get(chapter) ?? null,
          sections: by("section").map(brief),
          learning_goals: by("learning_goal").map((i) => ({ ref: i.ref, text: i.title })),
          exercise_groups,
          questions: span(by("question")),
          examples: by("example").map(brief),
          tables: by("table").map(brief),
          figures: by("figure").map(brief),
          exhibits: by("exhibit").map(brief),
          equations: by("equation").map((i) => ({ ref: i.ref, text: i.title, printed_page: i.printed_page, pdf_page: i.start_page })),
          time_outs: span(by("time_out")),
          self_tests: by("self_test").map(brief),
          boxes: by("box").map((i) => ({ ref: i.ref, type: i.group_name, title: i.title, printed_page: i.printed_page, pdf_page: i.start_page })),
          keywords: by("keyword").map((k) => k.ref),
          datafiles: by("datafile").map((d) => d.ref),
        });
      }),
  );

  server.registerTool(
    "textbook_find",
    {
      title: "Find an exercise, problem, example, table, figure, section, page or term",
      description: `Resolve a reference to its location in the book (no images — use textbook_get_pages to see it).

Args:
  - book (string, optional): alias/id.
  - ref (string): what to find. Dots and hyphens are interchangeable ("3.1" = "3-1"). Accepted forms:
      "5.23" / "3-1" (exercise or end-of-chapter problem)  ·  "5.23-5.27" / "problems 3-1 to 3-5" (range)
      "problem 3-1"  ·  "question 3-4"  ·  "self-test 3-1"  ·  "example 6.2"  ·  "table 1.4"  ·  "figure 1.15b"  ·  "table A-1"
      "exhibit 3.12" / "exhibit 3.22(a)" (books that label tables and charts as exhibits; there a bare "3.12", "figure 3.12" or "table 3.12" means the exhibit)
      "LG 3-1" (learning goal)  ·  "time out 3-2"  ·  "equation 3-5"  ·  "section 5.2"  ·  "chapter 5"  ·  "appendix 12A"
      "page 198" / "page xiv" (printed page)  ·  "pdf 221" (sequential page image number)
      "application 5.3" / "basic 5.3" (an exercise group in a section)  ·  "intermediate problems 3"  ·  "chapter exercises 5"
      "t table" / "appendix" / "present value tables"  ·  any other text → searched as a key term / example / section title
  - kind (string, optional): force how a bare "N.M" / "N-M" is read. Default: exercise or problem, whichever the book has.

Returns: { book, query, matches: [{ kind, ref, title, method, group, chapter, section, printed_page, pdf_pages[], page_approx, learning_goals, data_files[], suspect }], note }

A match's pdf_pages are what textbook_get_pages needs. Items that cross a page break list several pages. "page_approx" means the printed page number is an estimate. If "suspect" is set, the book's printed data for that item is known to be wrong — say so when you show it.`,
      inputSchema: {
        book: bookArg,
        ref: z.string().min(1).max(120).describe('Reference, e.g. "5.23", "problem 3-1", "example 6.2", "LG 3-1", "page 198", "application 5.3", "central limit theorem"'),
        kind: z
          .enum(["any", "exercise", "problem", "question", "self_test", "example", "table", "figure", "exhibit", "section", "equation", "learning_goal", "time_out"])
          .default("any")
          .describe('How to read a bare "N.M" / "N-M"'),
      },
      annotations: RO,
    },
    async ({ book, ref, kind }) =>
      guard(async () => {
        const b = await store.resolveBook(book);
        const p = parseRef(ref, kind);
        const done = (matches: unknown[], note?: string) => ok({ book: b.id, query: ref, parsed: p, count: matches.length, matches, note: note ?? null });
        const startingHere = async (pdfPage: number) =>
          (await store.items(b.id, { start_page: `eq.${pdfPage}`, kind: "not.in.(keyword,datafile,chapter,index)" }, 100)).map((i) => `${i.kind} ${i.ref}`);

        switch (p.type) {
          case "item": {
            const ref2 = p.kind === "learning_goal" ? p.ref.toUpperCase() : p.ref;
            const it = await store.findItem(b.id, p.kind, ref2);
            if (it) {
              // a bare number can be several things in one book ("3-1" is a problem, a question, an example…)
              if (!p.explicit) {
                const others = (await store.itemsByRef(b.id, ref2, 12)).filter((o) => o.id !== it.id && o.kind !== "section");
                if (others.length) return done([itemOut(it), ...others.map(itemOut)], `Read as ${it.kind} ${it.ref}; other items with that number follow. Name the kind ("example ${it.ref}") to pick one.`);
              }
              return done([itemOut(it)]);
            }
            const any = await store.itemsByRef(b.id, ref2);
            if (any.length) return done(any.map(itemOut), `No ${p.kind} ${p.ref}; showing other items with that number.`);
            return fail(`${p.kind} ${p.ref} is not indexed in ${b.id}. Check the chapter with textbook_outline.`);
          }
          case "range": {
            const [c1, n1] = refNum(p.from);
            const [c2, n2] = refNum(p.to);
            if (c1 !== c2) return fail("A range must stay inside one chapter, e.g. 5.23-5.27 or 3-1 to 3-5.");
            const kinds = KIND_FALLBACKS[p.kind] ?? [p.kind];
            const list = await store.items(b.id, { kind: `in.(${kinds.join(",")})`, chapter: `eq.${c1}` }, 1000);
            const best = kinds.find((k) => list.some((e) => e.kind === k));
            const hit = list
              .filter((e) => e.kind === best && refNum(e.ref)[1] >= n1 && refNum(e.ref)[1] <= n2)
              .sort((x, y) => refNum(x.ref)[1] - refNum(y.ref)[1]);
            return hit.length ? done(hit.map(itemOut)) : fail(`No ${p.kind}s ${p.from}–${p.to} in ${b.id}.`);
          }
          case "group": {
            const params: Record<string, string> = { kind: "in.(exercise,problem)", group_name: `eq.${p.group}` };
            if (p.section) params.section = `eq.${p.section}`;
            if (p.chapter) params.chapter = `eq.${p.chapter}`;
            if (!p.section && !p.chapter) return fail('Say which section or chapter, e.g. "application 5.3", "intermediate problems 3" or "chapter exercises 5".');
            let list = await store.items(b.id, params, 500);
            if (!list.length && p.section) {
              // "basic 5-3" in a book whose groups are per chapter
              delete params.section;
              params.chapter = `eq.${p.section.split(".")[0]}`;
              list = await store.items(b.id, params, 500);
            }
            list.sort((x, y) => refNum(x.ref)[1] - refNum(y.ref)[1]);
            return list.length ? done(list.map(itemOut)) : fail(`No ${p.group} exercises/problems found for ${p.section ?? `chapter ${p.chapter}`}.`);
          }
          case "chapter": {
            const it = await store.findItem(b.id, "chapter", String(p.chapter));
            return it ? done([itemOut(it)], "Use textbook_outline for the chapter's contents.") : fail(`Chapter ${p.chapter} not found.`);
          }
          case "printed": {
            const { rows, approx } = await store.pagesByPrinted(b.id, p.page);
            if (!rows.length) return fail(`No page printed "${p.page}" in ${b.id}.`);
            const first = rows[0];
            const here = (await Promise.all(rows.map((r) => startingHere(r.pdf_page)))).flat();
            return done(
              [{ kind: "page", printed_page: p.page, pdf_pages: rows.map((r) => r.pdf_page), chapter: first.chapter, section: first.section, header: first.header, page_approx: approx || undefined, items_starting_here: here }],
              [rows.length > 1 ? `Printed page ${p.page} is ${rows.length} page images.` : null, approx ? APPROX_NOTE : null].filter(Boolean).join(" ") || undefined,
            );
          }
          case "pdf": {
            const [pg] = await store.pages(b.id, [p.page]);
            if (!pg) return fail(`pdf page ${p.page} is out of range for ${b.id}.`);
            return done([{ kind: "page", printed_page: pg.printed_page, pdf_pages: [pg.pdf_page], chapter: pg.chapter, section: pg.section, header: pg.header, items_starting_here: await startingHere(pg.pdf_page) }]);
          }
          case "appendix": {
            const it = await store.findItem(b.id, "appendix", "Appendix Tables");
            if (!it) return fail("No appendix marker in this book.");
            const tables = (await store.items(b.id, { kind: "eq.table", start_page: `gte.${it.start_page}`, chapter: "is.null" }, 50)).map(itemOut);
            return done(
              [itemOut(it), ...tables],
              tables.length
                ? "The appendix and the tables indexed inside it."
                : "Appendix tables are not itemized; this is the first appendix page. Page forward with textbook_get_pages pdf_pages.",
            );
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
              ? done(matches, "Text search. Items are key terms / examples / sections matched by name; pages are full-text hits. For a conceptual question, textbook_ask returns the passages themselves.")
              : fail(`Nothing matched "${p.query}" in ${b.id}.`);
          }
        }
      }),
  );

  server.registerTool(
    "textbook_get_pages",
    {
      title: "Get page images for a reference or page numbers",
      description: `Return page images (inline) and/or time-limited links for a reference or explicit pages. THIS is how to read an exercise or problem exactly as printed (numbers, tables, figures).

Args:
  - book (string, optional): alias/id.
  - ref (string, optional): same forms as textbook_find ("5.23", "problem 3-1", "example 6.2", "page 198", "figure 1.15b"...). Resolves to the pages that item occupies.
  - pdf_pages (number[], optional): explicit pdf page numbers instead of ref (max ${MAX_PAGES_PER_CALL}).
  - format ("both" | "inline" | "link"): "inline" returns image content blocks; "link" returns ${SIGNED_URL_TTL_SEC / 60}-minute signed URLs only (lighter); "both" (default) returns both.

Returns: image blocks (one per page, in order) plus a JSON block { book, ref, item, pages: [{ pdf_page, printed_page, chapter, section, url, thumb_url }], note }.

At most ${MAX_PAGES_PER_CALL} pages per call; for a longer stretch call again with the next pdf_pages. Any "suspect" note on the item must be passed on to the reader.`,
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
        const notes: string[] = [];

        if (pdf_pages?.length) {
          wanted = [...new Set(pdf_pages)].sort((x, y) => x - y);
        } else if (ref) {
          const p = parseRef(ref);
          if (p.type === "item") {
            const ref2 = p.kind === "learning_goal" ? p.ref.toUpperCase() : p.ref;
            const it = (await store.findItem(b.id, p.kind, ref2)) ?? (await store.itemsByRef(b.id, ref2, 1))[0];
            if (!it) return fail(`${p.kind} ${p.ref} is not indexed in ${b.id}.`);
            item = itemOut(it);
            wanted = itemPages(it);
            if (it.extra?.page_approx === true) notes.push("Printed page number is an estimate.");
          } else if (p.type === "printed") {
            const { rows, approx } = await store.pagesByPrinted(b.id, p.page);
            if (!rows.length) return fail(`No page printed "${p.page}" in ${b.id}.`);
            wanted = rows.map((r) => r.pdf_page);
            if (approx) notes.push(APPROX_NOTE);
          } else if (p.type === "pdf") {
            wanted = [p.page];
          } else if (p.type === "chapter" || p.type === "appendix") {
            const it = await store.findItem(b.id, p.type === "chapter" ? "chapter" : "appendix", p.type === "chapter" ? String(p.chapter) : "Appendix Tables");
            if (!it) return fail(`Not found: ${ref}`);
            item = itemOut(it);
            wanted = p.type === "appendix" ? itemPages(it) : [it.start_page];
          } else {
            return fail(`"${ref}" resolves to several items. Call textbook_find first, then pass one ref or pdf_pages.`);
          }
        } else {
          return fail("Pass either ref or pdf_pages.");
        }

        if (wanted.length > MAX_PAGES_PER_CALL) {
          notes.push(`Spans ${wanted.length} page images; showing the first ${MAX_PAGES_PER_CALL}. Next: pdf_pages [${wanted.slice(MAX_PAGES_PER_CALL).join(", ")}].`);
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
        if (item?.suspect) notes.push(`SUSPECT DATA: ${item.suspect.note}`);
        else if (item?.note) notes.push(item.note);
        const payload = {
          book: b.id,
          ref: ref ?? null,
          item,
          pages,
          links_expire_in_minutes: format === "inline" ? null : SIGNED_URL_TTL_SEC / 60,
          note: notes.join(" ") || null,
        };
        content.push({ type: "text", text: JSON.stringify(payload, null, 2) });
        return { content, structuredContent: payload as Record<string, unknown> };
      }),
  );

  server.registerTool(
    "textbook_search",
    {
      title: "Search a textbook",
      description: `Full-text search across a book's pages plus name search over indexed items (key terms, examples, sections, problems, boxes, data files). Returns locations, not the text itself — for "what does the book say about X" use textbook_ask.

Args:
  - book (string, optional): alias/id.
  - query (string): words or a phrase, e.g. "central limit theorem", "Pareto diagram", "yield to maturity".
  - scope ("all" | "pages" | "items"): default "all".
  - kind (string, optional): limit items to one kind.
  - chapter (number, optional): limit to one chapter.
  - limit (number): per scope, 1–25, default 8.

Returns: { book, query, items: [{ kind, ref, title, method, chapter, section, printed_page, pdf_pages[], score }], pages: [{ pdf_page, printed_page, chapter, section, headline, rank }] }

Use a hit's pdf_pages with textbook_get_pages to read the page. In intro-stats the headlines come from extracted text where math is mangled.`,
      inputSchema: {
        book: bookArg,
        query: z.string().min(2).max(200),
        scope: z.enum(["all", "pages", "items"]).default("all"),
        kind: z.enum(ITEM_KINDS).optional(),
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

  server.registerTool(
    "textbook_ask",
    {
      title: "Ask what the textbook says about a topic",
      description: `Answer a conceptual question from the textbook's own text. Finds the most relevant passages (hybrid keyword + semantic search) and returns them as TEXT with their printed page numbers.

Use this for "what does the book say about X", "how does the textbook explain Y", "why does Z happen according to the book". Answer from the returned passages, cite the printed pages (e.g. "p. 239"), and do not add outside material unless the user asks for it. For a specific numbered problem, example, table or page, use textbook_find / textbook_get_pages instead.

Args:
  - question (string): the question in plain words.
  - book (string, optional): alias/id. Omit to search every book that has passages indexed.
  - k (number): passages to return, 1–12, default 6.
  - include_page_link (boolean): also return one ${SIGNED_URL_TTL_SEC / 60}-minute signed link to the page image of the top passage. Default false (no images).

Returns: { question, books: [{ id, title }], low_confidence, passages: [{ book, book_title, heading_path, kind, printed_pages, pdf_pages[], page_approx, text, similarity }], page_link, note }

Passage kinds: prose, example, box (Time Out / Finance at Work / Math Coach …), table, figure, learning_goals, summary, key_terms, question, problem. Tables are markdown; figures are the caption plus the publisher's text description.

If low_confidence is true the best match was weak: say the book may not cover this rather than stretching the passages. A book with no passages indexed (intro-stats) returns a clear "not indexed for ask" message — use textbook_search there.`,
      inputSchema: {
        question: z.string().min(3).max(500).describe('The question, e.g. "How does a rise in interest rates affect bond prices?"'),
        book: bookArg,
        k: z.number().int().min(1).max(12).default(6).describe("How many passages to return"),
        include_page_link: z.boolean().default(false).describe("Add a signed link to the top passage's page image"),
      },
      annotations: RO,
    },
    async ({ question, book, k, include_page_link }) =>
      guard(async () => {
        const all = await store.listBooks();
        let books: Book[];
        if (book && book.trim()) {
          const b = await store.resolveBook(book);
          if (!(await store.hasChunks(b.id)))
            return fail(`${b.id} (${b.title}) is not indexed for textbook_ask yet: it has no text passages. Use textbook_search to find pages, then textbook_get_pages to read them.`);
          books = [b];
        } else {
          books = [];
          for (const b of all) if (await store.hasChunks(b.id)) books.push(b);
          if (!books.length) return fail("No book is indexed for textbook_ask yet. Use textbook_search.");
        }

        const embedded = await sb.invoke<{ embeddings?: number[][] }>(EMBED_FUNCTION, { texts: [question] });
        const vec = embedded.embeddings?.[0];
        if (!Array.isArray(vec) || vec.length !== 384) throw new SupabaseError(`${EMBED_FUNCTION} did not return a 384-dim embedding.`);

        const rows = await sb.rpc<Chunk>("tb_search_chunks", { q: question, q_embedding: JSON.stringify(vec), books: books.map((b) => b.id), k });
        if (!rows.length) return fail(`No passages matched in ${books.map((b) => b.id).join(", ")}.`);

        const titleOf = new Map(all.map((b) => [b.id, b.title]));
        const best = Math.max(...rows.map((r) => Number(r.similarity) || 0));
        const low = best < LOW_CONFIDENCE_SIMILARITY;
        const pagesOf = (c: Chunk) => {
          const out: number[] = [];
          if (c.start_page != null) for (let p = c.start_page; p <= (c.end_page ?? c.start_page) && out.length < 8; p++) out.push(p);
          return out;
        };
        const printed = (c: Chunk) =>
          !c.printed_start ? null : c.printed_end && c.printed_end !== c.printed_start ? `${c.printed_start}–${c.printed_end}` : c.printed_start;
        const passages = rows.map((c) => ({
          book: c.book_id,
          book_title: titleOf.get(c.book_id) ?? c.book_id,
          heading_path: c.heading_path,
          kind: c.kind,
          printed_pages: printed(c),
          pdf_pages: pagesOf(c),
          page_approx: c.extra?.page_approx === true ? true : undefined,
          text: c.text,
          similarity: Number(Number(c.similarity).toFixed(3)),
        }));

        let page_link: { book: string; pdf_page: number; printed_page: string | null; url: string; expires_in_minutes: number } | null = null;
        if (include_page_link && rows[0].start_page != null) {
          const [pg] = await store.pages(rows[0].book_id, [rows[0].start_page]);
          if (pg?.image_path) {
            page_link = { book: rows[0].book_id, pdf_page: pg.pdf_page, printed_page: pg.printed_page, url: await sb.signedUrl(pg.image_path, SIGNED_URL_TTL_SEC), expires_in_minutes: SIGNED_URL_TTL_SEC / 60 };
          }
        }

        const note = low
          ? "LOW CONFIDENCE: the closest passages are only weakly related to the question. The book may not cover this; say so instead of stretching these passages."
          : "Answer from these passages and cite the printed pages. Do not add outside material unless the user asks.";
        const payload = { question, books: books.map((b) => ({ id: b.id, title: b.title })), low_confidence: low, passages, page_link, note };

        // Readable text for the model; the same data is in structuredContent.
        const lines: string[] = [`Question: ${question}`, `Books searched: ${books.map((b) => `${b.title} (${b.id})`).join("; ")}`, note, ""];
        passages.forEach((p, i) => {
          lines.push(
            `--- Passage ${i + 1} of ${passages.length} · ${p.book_title} · ${p.heading_path ?? ""} · ${p.printed_pages ? `p. ${p.printed_pages}` : "page n/a"}${p.page_approx ? " (page approximate)" : ""} · ${p.kind} · similarity ${p.similarity}`,
            p.text,
            "",
          );
        });
        if (page_link) lines.push(`Page image of the top passage (expires in ${page_link.expires_in_minutes} min): ${page_link.url}`);
        return { content: [{ type: "text" as const, text: lines.join("\n") }], structuredContent: payload as Record<string, unknown> };
      }),
  );
}
