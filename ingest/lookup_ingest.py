#!/usr/bin/env python3
"""
Lookup-layer ingest for a PDF book: page images + an index of numbered items.

Reads a book PDF, builds a page map (pdf page <-> printed page, chapter,
section), indexes items (exercises, examples, tables, figures, key words, data
files), renders page images, and upserts everything into Supabase (tables
tb_books / tb_pages / tb_items, the private bucket named by TEXTBOOK_BUCKET).

Use this path for books whose text layer is good enough to find numbered things
but not clean enough to quote (math-heavy PDFs often garble symbols). Text is
stored for search only; answers are read from the page images. For a PDF with a
clean text layer, pdf_ingest.py builds the content layer (passages) as well.

Every pattern, font size and layout threshold comes from the book's manifest
(see MANIFEST.md). The parser is heuristic: a new publisher's layout needs a
dry run with --no-upload and some manifest tuning.

Usage (M = path to a book's manifest.json; the PDF sits next to it):

  python lookup_ingest.py --manifest M --chapters 1 --no-upload              # dry run, report only
  python lookup_ingest.py --manifest M --pdf sample.pdf --assume-chapter 1 --no-upload   # single-chapter sample PDF
  python lookup_ingest.py --manifest M --no-upload --spot-check 10           # whole book, save 10 pages to eyeball
  python lookup_ingest.py --manifest M                                       # upload the whole book
  python lookup_ingest.py --manifest M --verify                              # row counts in Supabase

Config: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, TEXTBOOK_BUCKET from the
environment or ingest/.env (see .env.example).

Design rules:
  * Text is SEARCH ONLY. Exercises / examples / tables are read from page images.
  * Multi-column layout: lines are cut into bands, then read column-first.
  * An exercise's end page = the start page of the next exercise.
  * Chapter openers often have no folio -> printed page filled from neighbours.
  * Suspect data is flagged (manifest known_typos), never fixed.
"""
from __future__ import annotations

import argparse
import random
import re
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

try:
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    sys.exit("pip install -r requirements.txt  (PyMuPDF is missing)")

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

OUT = common.HERE / "out"                        # set per book in main()

ROMAN = re.compile(r"^(?=[ivxlcdm]+$)m{0,4}(cm|cd|d?c{0,3})(xc|xl|l?x{0,3})(ix|iv|v?i{0,3})$", re.I)

# Defaults for every manifest field this script reads (documented in MANIFEST.md).
DEFAULT_PATTERNS = {
    "toc_chapter": r"^(?:Chapter\s+)?(\d{1,2})\b[\s:.-]*(.*)$",
    "toc_section": r"^(\d{1,2}\.\d{1,2})\s+(.*)$",
    "contents_chapter": r"CHAPTER\s*(\d{1,2})\s*\n?\s*([^\n]+?)\s{2,}(\d{1,4})\s*\n",
    "header_chapter": r"Chapter\s+(\d{1,2})",
    "folio_fallback": [r"^(\d{1,3})\s+Chapter\s+\d+\b", r"^.+?\s+(\d{1,3})$"],
    "section_heading": r"^(\d{1,2})\.(\d{1,2})\s+([A-Z][A-Z0-9 ,:;'\-–()/&]+)$",
    "exercise_ref": r"^(\d{1,2})\.(\d{1,3})\b",
    "exercise_block_start": ["EXERCISES"],
    "exercise_block_end": ["KEY WORDS", "DATA FILES", "REFERENCES", "APPENDIX"],
    "exercise_groups": [
        {"match": "CHAPTER EXERCISES", "name": "Chapter Exercises and Applications"},
        {"match": "BASIC", "name": "Basic"},
        {"match": "APPLICATION", "name": "Application"},
    ],
    "exercise_group_default": "Basic",
    "example": r"^\W*Example\s+(\d{1,2}\.\d{1,3})\s*(.*)$",
    "example_method": r"\(([^)]+)\)\s*$",
    "table": r"^Table\s+(\d{1,2}\.\d{1,3}[a-z]?)\s*(.*)$",
    "figure": r"^Figure\s+(\d{1,2}\.\d{1,3})(?:\(([a-z])\))?\s*(.*)$",
    "keywords_heading": "KEY WORDS",
    "datafiles_heading": "DATA FILES",
    "keyword_line": r"^(.+?),\s*(\d{1,3})\s*$",
    "datafile_line": r"^([A-Za-z0-9_&\-\.' ]+?),\s*([\d,\s]+)$",
    "bullet": r"^[•▪●\-*]\s*",
}
DEFAULT_LAYOUT = {
    "render_dpi": 150,
    "thumb_dpi": 60,
    "column_bin_width": 150,
    "band_break_font_size": 12,
    "wide_line_fraction": 0.55,
    "folio_edge_fraction": 0.08,
    "folio_max_font_size": 11,
    "contents_scan_pages": 40,
    "section_heading_min_size": 13,
    "example_min_size": 11,
    "exercise_number_style": {},
}


def cfg(manifest: dict) -> tuple[dict, dict]:
    P = {**DEFAULT_PATTERNS, **manifest.get("patterns", {})}
    L = {**DEFAULT_LAYOUT, **manifest.get("layout", {})}
    return P, L


# --------------------------------------------------------------------------- #
# data
# --------------------------------------------------------------------------- #
@dataclass
class Page:
    pdf_page: int                     # 1-based
    printed_page: str | None = None
    chapter: int | None = None
    section: str | None = None
    header: str | None = None
    body_text: str = ""
    lines: list[dict] = field(default_factory=list)   # {text, bold, size, x, y, col}
    image_path: str | None = None
    thumb_path: str | None = None


@dataclass
class Item:
    kind: str
    ref: str
    start_page: int
    chapter: int | None = None
    section: str | None = None
    title: str | None = None
    method: str | None = None
    group_name: str | None = None
    end_page: int | None = None
    printed_page: str | None = None
    snippet: str | None = None
    data_files: list[str] = field(default_factory=list)
    suspect: bool = False
    extra: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# pdf reading
# --------------------------------------------------------------------------- #
def read_lines(page: fitz.Page, layout: dict) -> list[dict]:
    """Text lines with font info, in reading order.

    The page is cut into horizontal *bands* at every full-width or large-font
    line (section headings, exercise-block headings ...). Inside a band, lines
    are grouped into columns by x position (bin width from the manifest) and
    read column by column, top to bottom. This keeps a two-column exercise
    block, a three-column key-word list and a full-width heading on the same
    page in the right order.
    """
    width = page.rect.width
    bin_w = float(layout["column_bin_width"])
    band_size = float(layout["band_break_font_size"])
    wide_frac = float(layout["wide_line_fraction"])
    raw: list[dict] = []
    for block in page.get_text("dict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for ln in block.get("lines", []):
            spans = ln.get("spans", [])
            if not spans:
                continue
            text = "".join(s["text"] for s in spans).strip()
            if not text:
                continue
            x0, y0, x1 = ln["bbox"][0], ln["bbox"][1], ln["bbox"][2]
            s0 = spans[0]
            bold = ("bold" in s0["font"].lower()) or bool(s0["flags"] & 16)
            size = round(max(s["size"] for s in spans), 1)
            wide = (x1 - x0) > width * wide_frac
            raw.append({"text": text, "bold": bold, "size": size, "font": s0["font"],
                        "x": round(x0, 1), "y": round(y0, 1), "w": round(x1 - x0, 1),
                        "col": 0 if wide else int(x0 // bin_w),
                        "brk": wide or size >= band_size})
    raw.sort(key=lambda l: (l["y"], l["x"]))
    band = 0
    for l in raw:
        if l["brk"]:
            band += 1
            l["band"] = band
            band += 1
        else:
            l["band"] = band
    raw.sort(key=lambda l: (l["band"], l["col"], l["y"], l["x"]))
    return raw


def detect_header(lines: list[dict], page_height: float, layout: dict, fallbacks: list[re.Pattern]) -> tuple[str | None, str | None]:
    """Running header/footer -> (header text, printed page). (None, None) on chapter openers.

    The folio is a small integer (or lowercase roman numeral in the front
    matter) in the top or bottom edge band of the page; the running title
    printed on the same baseline becomes the header text.
    """
    if not lines:
        return None, None
    edge = float(layout["folio_edge_fraction"])
    max_size = float(layout["folio_max_font_size"])
    edge_lines = [l for l in lines if l["y"] < page_height * edge or l["y"] > page_height * (1 - edge)]
    folio = None
    for l in edge_lines:
        t = l["text"]
        if l["size"] <= max_size and (re.fullmatch(r"\d{1,3}", t) or (ROMAN.match(t) and t.islower())):
            folio = l
            break
    if folio is None:
        # fallback: "12 Chapter 1 Title" or "1.2 Section 13" on one line
        for l in edge_lines:
            m = next((m for m in (rx.match(l["text"]) for rx in fallbacks) if m), None)
            if m and l["size"] <= max_size:
                return l["text"], m.group(1)
        return None, None
    title = [l["text"] for l in edge_lines if l is not folio and abs(l["y"] - folio["y"]) < 4]
    header = (" ".join(title + [folio["text"]])).strip() if title else folio["text"]
    return header, folio["text"]


def drop_inconsistent_folios(pages: list[Page]) -> int:
    """A stray small integer in the edge band can masquerade as the folio
    (figure labels, data-table cells, appendix table entries). A real folio
    agrees +/-1-per-page with a neighbouring page's folio; drop any arabic
    folio that agrees with no neighbour within two pages, and let
    fill_missing_printed refill it. Roman folios are left alone.
    """
    vals = [int(p.printed_page) if p.printed_page and p.printed_page.isdigit() else None
            for p in pages]
    dropped = 0
    for i, v in enumerate(vals):
        if v is None:
            continue
        ok = any(vals[j] is not None and vals[j] == v - (i - j)
                 for j in range(max(0, i - 2), i)) or \
             any(vals[j] is not None and vals[j] == v + (j - i)
                 for j in range(i + 1, min(len(vals), i + 3)))
        if not ok:
            pages[i].printed_page = None
            dropped += 1
    return dropped


def fill_missing_printed(pages: list[Page]) -> None:
    """Chapter openers carry no header. Fill from the nearest numbered neighbour."""
    n = len(pages)
    for i, p in enumerate(pages):
        if p.printed_page is not None:
            continue
        for j in range(i - 1, -1, -1):
            q = pages[j].printed_page
            if q and q.isdigit():
                p.printed_page = str(int(q) + (i - j))
                break
        else:
            for j in range(i + 1, n):
                q = pages[j].printed_page
                if q and q.isdigit():
                    # cover / promo pages sit before the roman folios: an arabic
                    # number counted back past printed page 1 is meaningless
                    if int(q) - (j - i) >= 1:
                        p.printed_page = str(int(q) - (j - i))
                    break


def toc_map(doc: fitz.Document, P: dict) -> tuple[dict[int, tuple[int, str]], dict[int, tuple[str, str]], list[Item]]:
    """Bookmarks -> chapter starts, section starts, and chapter/section items."""
    rx_ch = re.compile(P["toc_chapter"], re.I)
    rx_sec = re.compile(P["toc_section"])
    chapters: dict[int, tuple[int, str]] = {}    # pdf_page -> (chapter no, title)
    sections: dict[int, tuple[str, str]] = {}    # pdf_page -> (section no, title)
    items: list[Item] = []
    for level, title, pno in doc.get_toc():
        title = re.sub(r"\s+", " ", title).strip()
        m_ch = rx_ch.match(title)
        m_sec = rx_sec.match(title)
        if level == 1 and m_ch and not m_sec:
            ch = int(m_ch.group(1))
            chapters[pno] = (ch, m_ch.group(2) or title)
            items.append(Item(kind="chapter", ref=str(ch), start_page=pno, chapter=ch, title=m_ch.group(2) or title))
        elif m_sec:
            sec = m_sec.group(1)
            sections[pno] = (sec, m_sec.group(2))
            items.append(Item(kind="section", ref=sec, start_page=pno, chapter=int(sec.split(".")[0]),
                              section=sec, title=m_sec.group(2)))
        elif level == 1:
            # Appendix / Index / References etc.
            kind = "index" if "index" in title.lower() else "appendix"
            items.append(Item(kind=kind, ref=title, start_page=pno, title=title))
    return chapters, sections, items


def printed_toc_map(doc: fitz.Document, pages: list[Page], manifest: dict, P: dict, L: dict) -> tuple[dict[int, tuple[int, str]], list[Item]]:
    """No-bookmark fallback: chapter starts from the book's printed Contents pages.

    patterns.contents_chapter must capture (chapter number, title, printed
    start page). Printed start pages become pdf pages via the folio offset,
    taken as the majority of (pdf_page - arabic folio) over the whole book --
    majority, because appendix tables drop stray integers into the footer
    band. Appendix / index starts come from manifest['back_matter'].
    """
    rx = re.compile(P["contents_chapter"])
    entries: dict[int, tuple[str, int]] = {}
    for i in range(min(int(L["contents_scan_pages"]), len(doc))):
        for m in rx.finditer(doc[i].get_text()):
            ch = int(m.group(1))
            if ch not in entries:
                entries[ch] = (re.sub(r"\s+", " ", m.group(2)).strip(), int(m.group(3)))
    offsets = Counter(p.pdf_page - int(p.printed_page) for p in pages
                      if p.printed_page and p.printed_page.isdigit())
    if not entries or not offsets:
        return {}, []
    off = offsets.most_common(1)[0][0]
    chapters: dict[int, tuple[int, str]] = {}
    items: list[Item] = []
    for ch, (title, printed) in sorted(entries.items()):
        chapters[printed + off] = (ch, title)
        items.append(Item(kind="chapter", ref=str(ch), start_page=printed + off, chapter=ch,
                          title=title, printed_page=str(printed)))
    bm = manifest.get("back_matter", {})
    for key, kind, title in (("appendix_tables_printed_page", "appendix", "Appendix Tables"),
                             ("index_printed_page", "index", "Index")):
        printed = bm.get(key)
        if printed:
            items.append(Item(kind=kind, ref=title, start_page=printed + off, title=title,
                              printed_page=str(printed)))
    print(f"no bookmarks: {len(chapters)} chapter starts taken from the printed Contents, folio offset {off:+d}")
    return chapters, items


# --------------------------------------------------------------------------- #
# item extraction
# --------------------------------------------------------------------------- #
def extract_items(pages: list[Page], manifest: dict, chapter_filter: set[int] | None) -> list[Item]:
    P, L = cfg(manifest)
    ex_style = L.get("exercise_number_style") or {}
    ex_size = ex_style.get("size")                       # e.g. 9.0
    ex_font = (ex_style.get("font_contains") or "").lower()
    ex_margin = float(ex_style.get("max_x_from_margin", 6))
    ex_margins = [float(x) for x in ex_style.get("column_margins_x", [])]
    rx_ex = re.compile(P["exercise_ref"])
    rx_example = re.compile(P["example"], re.I)
    rx_method = re.compile(P["example_method"])
    rx_table = re.compile(P["table"], re.I)
    rx_figure = re.compile(P["figure"], re.I)
    rx_kw = re.compile(P["keyword_line"])
    rx_df = re.compile(P["datafile_line"])
    rx_section = re.compile(P["section_heading"])
    kw_head = P["keywords_heading"].upper()
    df_head = P["datafiles_heading"].upper()
    starts = [s.upper() for s in P["exercise_block_start"]]
    ends = [e.upper() for e in P["exercise_block_end"]]
    groups = [(g["match"].upper(), g["name"]) for g in P["exercise_groups"]]
    group_default = P["exercise_group_default"]
    bullet = re.compile(P["bullet"])

    items: list[Item] = []
    state = None            # None | 'exercises' | 'keywords' | 'datafiles'
    group = None
    seen_ex: set[str] = set()
    seen_ref: set[tuple[str, str]] = set()
    pending = ""            # wrapped key word / data file line

    def add(it: Item) -> None:
        key = (it.kind, it.ref)
        if key in seen_ref:
            return
        seen_ref.add(key)
        items.append(it)

    cur_sec: str | None = None
    cur_sec_ch: int | None = None
    for p in pages:
        if p.chapter is None:
            # front / back matter: an Index entry such as 'Data files, 22' would
            # flip the state machine and swallow every following index line
            state, pending = None, ""
            continue
        if chapter_filter and p.chapter not in chapter_filter:
            continue
        # carry the section forward from the last heading seen in this chapter
        if p.section is None and p.chapter == cur_sec_ch:
            p.section = cur_sec
        lines = p.lines
        # left margin per column on this page (for the exercise-number test)
        col_left: dict[int, float] = {}
        for l in lines:
            if not l["brk"]:
                col_left[l["col"]] = min(col_left.get(l["col"], 1e9), l["x"])
        i = 0
        while i < len(lines):
            ln = lines[i]
            t = ln["text"]
            T = t.upper()
            i += 1

            # ---- section headings (large) ---------------------------------------
            m = rx_section.match(t)
            if m and ln["size"] >= float(L["section_heading_min_size"]):
                sec = f"{m.group(1)}.{m.group(2)}"
                p.section = sec
                cur_sec, cur_sec_ch = sec, int(m.group(1))
                if p.chapter != int(m.group(1)):
                    p.chapter = int(m.group(1))
                add(Item(kind="section", ref=sec, start_page=p.pdf_page, chapter=int(m.group(1)),
                         section=sec, title=m.group(3).strip().title(), printed_page=p.printed_page))
                state = None
                continue

            # ---- block state machine ---------------------------------------------
            if any(T == s or (T.startswith(s) and len(T) <= len(s) + 3) for s in starts):
                state = "exercises"
                pending = ""
                g = next((name for match, name in groups if match in T), None)
                group = g if g else (group or group_default)
                continue
            if T.startswith(kw_head):
                state, pending = "keywords", ""
                continue
            if T.startswith(df_head):
                state, pending = "datafiles", ""
                continue
            if state in ("keywords", "datafiles") and ln["brk"] and any(T.startswith(e) for e in ends):
                state = None
            if state == "exercises" and ln["brk"] and any(T.startswith(e) for e in ends if e not in (kw_head, df_head)):
                state = None

            # ---- examples (bold box titles; text mentions are not bold) -----------
            m = rx_example.match(t)
            if m and ln["bold"] and ln["size"] >= float(L["example_min_size"]):
                ref, rest = m.group(1), m.group(2).strip()
                # title may wrap onto following bold lines of the same size
                while not rest.endswith(")") and i < len(lines) and lines[i]["bold"] and lines[i]["size"] == ln["size"] \
                        and not rx_example.match(lines[i]["text"]):
                    rest = (rest + " " + lines[i]["text"]).strip()
                    i += 1
                mm = rx_method.search(rest)
                method = mm.group(1).strip() if mm else None
                title = rx_method.sub("", rest).strip().rstrip(":") or None
                add(Item(kind="example", ref=ref, start_page=p.pdf_page, chapter=p.chapter,
                         section=p.section, title=title, method=method, printed_page=p.printed_page))
                continue
            m = rx_table.match(t)
            if m and ln["bold"]:
                add(Item(kind="table", ref=m.group(1), start_page=p.pdf_page, chapter=p.chapter,
                         section=p.section, title=m.group(2).strip() or None, printed_page=p.printed_page))
                continue
            m = rx_figure.match(t)
            if m and ln["bold"]:
                ref = m.group(1) + (m.group(2) or "")
                add(Item(kind="figure", ref=ref, start_page=p.pdf_page, chapter=p.chapter,
                         section=p.section, title=m.group(3).strip() or None, printed_page=p.printed_page))
                continue

            # ---- exercises: number at the column margin in the exercise font -----
            if state == "exercises":
                m = rx_ex.match(t)
                if m and int(m.group(1)) == p.chapter:
                    if ex_margins:
                        at_margin = any(abs(ln["x"] - mx) <= ex_margin for mx in ex_margins)
                    else:
                        at_margin = ln["x"] <= col_left.get(ln["col"], ln["x"]) + ex_margin
                    style_ok = (ex_size is None or abs(ln["size"] - float(ex_size)) < 0.6) and \
                               (not ex_font or ex_font in ln["font"].lower()) and at_margin
                    if style_ok:
                        ref = f"{m.group(1)}.{m.group(2)}"
                        if ref not in seen_ex:
                            seen_ex.add(ref)
                            snippet = re.sub(r"\s+", " ", t[m.end():]).strip()
                            if not snippet:
                                # standalone number: the text sits on the same baseline, to the right
                                same = [l for l in lines if abs(l["y"] - ln["y"]) < 3 and l["x"] > ln["x"]]
                                snippet = same[0]["text"] if same else ""
                            add(Item(kind="exercise", ref=ref, start_page=p.pdf_page, chapter=p.chapter,
                                     section=p.section, group_name=group, printed_page=p.printed_page,
                                     snippet=snippet[:200]))
                continue

            # ---- key words / data files (bulleted, may wrap) ----------------------
            if state in ("keywords", "datafiles"):
                if ln["brk"]:
                    continue
                if bullet.match(t):
                    pending = bullet.sub("", t).strip()
                    t_full = pending
                else:
                    t_full = (pending + " " + t).strip()
                rx = rx_kw if state == "keywords" else rx_df
                m = rx.match(t_full)
                if not m:
                    # entries can wrap over 3+ lines: keep accumulating until the
                    # trailing page number arrives or the next bullet resets us
                    pending = t_full
                    continue
                pending = ""
                if state == "keywords":
                    add(Item(kind="keyword", ref=m.group(1).strip(), start_page=p.pdf_page, chapter=p.chapter,
                             title=m.group(1).strip(), printed_page=m.group(2),
                             extra={"printed_ref": m.group(2)}))
                else:
                    pages_ref = [x.strip() for x in m.group(2).split(",") if x.strip()]
                    add(Item(kind="datafile", ref=m.group(1).strip(), start_page=p.pdf_page, chapter=p.chapter,
                             title=m.group(1).strip(), extra={"printed_pages": pages_ref}))

    # ---- end pages: exercise end = next exercise start (same chapter) --------------
    by_ch: dict[int, list[Item]] = defaultdict(list)
    for it in items:
        if it.kind == "exercise":
            by_ch[it.chapter].append(it)
    for ch, exs in by_ch.items():
        exs.sort(key=lambda e: int(e.ref.split(".")[1]))
        for a, b in zip(exs, exs[1:]):
            a.end_page = b.start_page
        if exs:
            ch_pages = [pg.pdf_page for pg in pages if pg.chapter == ch]
            last_page = max(ch_pages) if ch_pages else exs[-1].start_page
            exs[-1].end_page = min(exs[-1].start_page + 1, last_page)

    # ---- data files -> exercises (via printed page numbers in the data-file list) ---
    printed_to_exs: dict[tuple[int, str], list[Item]] = defaultdict(list)
    for it in items:
        if it.kind == "exercise" and it.printed_page:
            printed_to_exs[(it.chapter, it.printed_page)].append(it)
    for df in [it for it in items if it.kind == "datafile"]:
        for pp in df.extra.get("printed_pages", []):
            for ex in printed_to_exs.get((df.chapter, pp), []):
                if df.ref not in ex.data_files:
                    ex.data_files.append(df.ref)

    # ---- known typos ----------------------------------------------------------------
    for typo in manifest.get("known_typos", []):
        for it in items:
            if it.kind == typo["kind"] and it.ref == typo["ref"]:
                it.suspect = True
                it.extra["suspect_note"] = typo["note"]
    return items


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #
def validate(items: list[Item], pages: list[Page], manifest: dict, chapters: set[int] | None) -> list[str]:
    problems: list[str] = []
    gt = manifest.get("ground_truth", {})
    by_ch: dict[int, dict[str, list[Item]]] = defaultdict(lambda: defaultdict(list))
    for it in items:
        if it.chapter is not None:
            by_ch[it.chapter][it.kind].append(it)

    for ch in sorted(by_ch):
        if chapters and ch not in chapters:
            continue
        if not any(by_ch[ch][k] for k in ("exercise", "example", "table", "figure")):
            continue  # only a heading/bookmark landed in this chapter (e.g. next chapter's opener page)
        exs = sorted(int(e.ref.split(".")[1]) for e in by_ch[ch]["exercise"])
        if exs:
            missing = sorted(set(range(1, exs[-1] + 1)) - set(exs))
            if exs[0] != 1:
                problems.append(f"ch{ch}: first exercise is {ch}.{exs[0]}, expected {ch}.1")
            if missing:
                problems.append(f"ch{ch}: exercise gaps {[f'{ch}.{m}' for m in missing]}")
        else:
            problems.append(f"ch{ch}: no exercises found")
        secs = [i for i in items if i.kind == "section" and i.chapter == ch]
        for s in secs:
            if not any(p.pdf_page == s.start_page for p in pages):
                problems.append(f"ch{ch}: section {s.ref} bookmark points outside the page set")
        g = gt.get(str(ch))
        if g:
            counts = {k: len(by_ch[ch][k]) for k in ("exercise", "example", "table", "figure")}
            for k, want in (("exercise", g.get("exercises")), ("example", g.get("examples")),
                            ("table", g.get("tables")), ("figure", g.get("figures"))):
                if want is not None and counts[k] != want:
                    problems.append(f"ch{ch}: {k}s found {counts[k]}, ground truth {want}")
            if g.get("printed_pages"):
                lo, hi = g["printed_pages"]
                have = sorted({int(p.printed_page) for p in pages if p.chapter == ch and p.printed_page and p.printed_page.isdigit()})
                if have and (have[0] != lo or have[-1] != hi):
                    problems.append(f"ch{ch}: printed pages {have[0]}-{have[-1]}, ground truth {lo}-{hi}")
    return problems


def write_report(items: list[Item], pages: list[Page], problems: list[str], tag: str) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    rp = OUT / f"report_{tag}.md"
    by_ch: dict[int, list[Item]] = defaultdict(list)
    for it in items:
        by_ch[it.chapter if it.chapter is not None else 0].append(it)
    with rp.open("w", encoding="utf-8") as f:
        f.write(f"# Ingest report {tag}\n\n")
        f.write("## Problems\n\n" + ("\n".join(f"- {p}" for p in problems) if problems else "- none") + "\n\n")
        f.write("## Page map\n\n| pdf | printed | ch | sec | header |\n|---|---|---|---|---|\n")
        for p in pages:
            f.write(f"| {p.pdf_page} | {p.printed_page or ''} | {p.chapter or ''} | {p.section or ''} | {(p.header or '')[:60]} |\n")
        for ch in sorted(by_ch):
            f.write(f"\n## Chapter {ch}\n\n")
            counts: dict[str, int] = defaultdict(int)
            for it in by_ch[ch]:
                counts[it.kind] += 1
            f.write(", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) + "\n\n")
            f.write("| kind | ref | pdf start | end | printed | group | title / method |\n|---|---|---|---|---|---|---|\n")
            for it in sorted(by_ch[ch], key=lambda i: (i.kind, i.start_page, i.ref)):
                tm = " / ".join(x for x in (it.title, it.method) if x)
                f.write(f"| {it.kind} | {it.ref} | {it.start_page} | {it.end_page or ''} | {it.printed_page or ''} | {it.group_name or ''} | {tm[:70]} |\n")
    return rp


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def render(doc: fitz.Document, p: Page, book_id: str, dpi: int, thumb_dpi: int, save_local: bool) -> tuple[bytes, bytes]:
    page = doc[p.pdf_page - 1]
    png = page.get_pixmap(dpi=dpi).tobytes("png")
    jpg = page.get_pixmap(dpi=thumb_dpi).tobytes("jpeg")
    p.image_path = f"{book_id}/pages/p{p.pdf_page:04d}.png"
    p.thumb_path = f"{book_id}/thumbs/p{p.pdf_page:04d}.jpg"
    if save_local:
        (OUT / "pages").mkdir(parents=True, exist_ok=True)
        (OUT / "pages" / f"p{p.pdf_page:04d}.png").write_bytes(png)
    return png, jpg


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def cmd_verify(book_id: str) -> None:
    sb = common.SB()
    for t in ("tb_books", "tb_pages", "tb_items"):
        print(f"{t}: {sb.count(t, ('id' if t == 'tb_books' else 'book_id') + f'=eq.{book_id}')}")
    for col in ("image_path", "thumb_path"):
        print(f"tb_pages missing {col}: {sb.count('tb_pages', f'book_id=eq.{book_id}&{col}=is.null')}")
    kinds = Counter(r["kind"] for r in sb.select_all("tb_items", f"book_id=eq.{book_id}&select=kind&order=id.asc"))
    print(dict(kinds))


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Lookup-layer book ingest: page images + numbered items from a PDF into Supabase.",
        epilog="Config: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, TEXTBOOK_BUCKET from the environment or ingest/.env. "
               "Manifest fields: see MANIFEST.md.")
    ap.add_argument("--manifest", required=True, help="path to the book's manifest.json")
    ap.add_argument("--pdf", help="override the manifest's pdf path")
    ap.add_argument("--out", help="output folder for reports and images (default: ingest/out/<book_id>)")
    ap.add_argument("--chapters", help="comma list, e.g. 1 or 1,2,3 (default: whole book)")
    ap.add_argument("--no-upload", action="store_true", help="parse + report only, nothing sent to Supabase")
    ap.add_argument("--no-images", action="store_true", help="skip rendering/uploading page images")
    ap.add_argument("--save-images", action="store_true", help="also save page PNGs to <out>/pages for inspection")
    ap.add_argument("--verify", action="store_true", help="print row counts from Supabase and exit")
    ap.add_argument("--spot-check", type=int, default=0, help="save N random exercise start pages to <out>/spot for eyeballing")
    ap.add_argument("--assume-chapter", type=int, help="PDF has no bookmarks and is a single-chapter extract: treat every page as this chapter")
    args = ap.parse_args()

    global OUT
    manifest_path, manifest = common.load_manifest(args.manifest)
    book_id = manifest["id"]
    P, layout = cfg(manifest)

    if args.verify:
        cmd_verify(book_id)
        return

    pdf_file = common.pdf_path(manifest_path, manifest, args.pdf)
    OUT = common.out_dir(manifest, args.out)
    if args.assume_chapter and not args.no_upload:
        sys.exit("--assume-chapter is for single-chapter sample PDFs: page numbers differ from the full book, so it requires --no-upload")
    doc = fitz.open(pdf_file)
    chapter_filter = {int(c) for c in args.chapters.split(",")} if args.chapters else None
    fallbacks = [re.compile(x) for x in P["folio_fallback"]]
    rx_header_ch = re.compile(P["header_chapter"])

    # ---- page map --------------------------------------------------------------
    chapters, sections, toc_items = toc_map(doc, P)
    pages: list[Page] = []
    for i in range(len(doc)):
        lines = read_lines(doc[i], layout)
        header, printed = detect_header(lines, doc[i].rect.height, layout, fallbacks)
        pages.append(Page(pdf_page=i + 1, printed_page=printed, header=header,
                          body_text="\n".join(l["text"] for l in lines), lines=lines))
    if not chapters and not args.assume_chapter:
        print("WARNING: no chapter bookmarks found in the PDF; falling back to the printed Contents pages")
        chapters, contents_items = printed_toc_map(doc, pages, manifest, P, layout)
        toc_items += contents_items
    back_start = min((t.start_page for t in toc_items if t.kind in ("appendix", "index")), default=None)
    cur_ch: int | None = args.assume_chapter
    cur_sec: str | None = None
    for p in pages:
        if p.pdf_page in chapters:
            cur_ch, cur_sec = chapters[p.pdf_page][0], None
        if p.pdf_page in sections:
            cur_sec = sections[p.pdf_page][0]
        if back_start and p.pdf_page >= back_start and not args.assume_chapter:
            cur_ch, cur_sec = None, None
        # header fallback for chapter detection when bookmarks and Contents both failed
        if cur_ch is None and p.header and not back_start:
            m = rx_header_ch.search(p.header)
            if m:
                cur_ch = int(m.group(1))
        p.chapter, p.section = cur_ch, cur_sec
    dropped = drop_inconsistent_folios(pages)
    if dropped:
        print(f"dropped {dropped} stray folio reads (refilled from neighbouring pages)")
    fill_missing_printed(pages)

    work_pages = [p for p in pages if not chapter_filter or p.chapter in chapter_filter]
    print(f"{pdf_file.name}: {len(doc)} pages, {len(chapters)} chapter starts, {len(sections)} section bookmarks; "
          f"working on {len(work_pages)} pages")

    # ---- items -----------------------------------------------------------------
    items = extract_items(pages, manifest, chapter_filter)
    have = {(t.kind, t.ref) for t in items}
    items += [t for t in toc_items if (t.kind, t.ref) not in have
              and (not chapter_filter or t.chapter in chapter_filter or t.kind in ("appendix", "index"))]
    problems = validate(items, work_pages, manifest, chapter_filter)
    tag = f"ch{args.chapters.replace(',', '_')}" if args.chapters else "full"
    rp = write_report(items, work_pages, problems, tag)
    print(f"items: {dict(Counter(it.kind for it in items))}")
    print(f"report: {rp}")
    for pr in problems:
        print("  !", pr)

    if args.spot_check:
        exs = [it for it in items if it.kind == "exercise"]
        picks = random.sample(exs, min(args.spot_check, len(exs)))
        (OUT / "spot").mkdir(parents=True, exist_ok=True)
        for it in picks:
            png = doc[it.start_page - 1].get_pixmap(dpi=110).tobytes("png")
            (OUT / "spot" / f"ex_{it.ref}_p{it.start_page:04d}.png").write_bytes(png)
        print(f"spot check: {len(picks)} pages saved to {OUT / 'spot'} -> open each and confirm the exercise number is on it")

    dpi = int(layout["render_dpi"])
    tdpi = int(layout["thumb_dpi"])

    if args.no_upload:
        if args.save_images and not args.no_images:
            for p in work_pages:
                render(doc, p, book_id, dpi, tdpi, True)
            print(f"saved {len(work_pages)} page images to {OUT / 'pages'}")
        print("--no-upload: done (nothing sent to Supabase)")
        return

    # ---- upload ----------------------------------------------------------------
    sb = common.SB()
    sb.upsert("tb_books", [common.book_row(manifest, len(doc))], "id")

    if not args.no_images:
        for n, p in enumerate(work_pages, 1):
            png, jpg = render(doc, p, book_id, dpi, tdpi, args.save_images)
            sb.upload(p.image_path, png, "image/png")
            sb.upload(p.thumb_path, jpg, "image/jpeg")
            if n % 25 == 0 or n == len(work_pages):
                print(f"  images {n}/{len(work_pages)}", flush=True)

    page_rows = [{
        "book_id": book_id, "pdf_page": p.pdf_page, "printed_page": p.printed_page, "chapter": p.chapter,
        "section": p.section, "header": p.header, "body_text": p.body_text,
        "image_path": p.image_path, "thumb_path": p.thumb_path,
    } for p in work_pages]
    if args.no_images:
        # keep image paths an earlier run stored (merge-duplicates would overwrite them with null)
        for r in page_rows:
            r.pop("image_path")
            r.pop("thumb_path")
    sb.upsert("tb_pages", page_rows, "book_id,pdf_page")

    item_rows = [{**asdict(it), "book_id": book_id} for it in items]
    sb.upsert("tb_items", item_rows, "book_id,kind,ref")

    if not chapter_filter:
        sb.patch("tb_books", f"id=eq.{book_id}", {"ingested_at": common.now_iso()})
    print(f"uploaded: {len(page_rows)} pages, {len(item_rows)} items")


if __name__ == "__main__":
    main()
