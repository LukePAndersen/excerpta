#!/usr/bin/env python3
"""
PDF ingest with a content layer, for PDF books whose text layer is clean.

lookup_ingest.py builds the lookup layer only and is driven by exercise
patterns. This script is for a PDF whose prose extracts cleanly (digits and
operators come out right). It builds

  lookup layer   tb_pages (one row per PDF page) + tb_items
  content layer  tb_chunks (passages, embedded by the tb-embed Edge Function)

It handles sections listed in a printed Contents (numbered or not), numbered
captions ("Exhibit 3.12", "Figure 2.4", "Table 1.1" ...), sideways full-page
exhibits, footnotes, superscripts/subscripts, drop caps and run-in headings.

It is heuristic. Every font name, size, position and pattern it relies on comes
from the book's manifest (see MANIFEST.md). For a new publisher's layout, run
`debug` on a few pages first and tune the manifest until the classes look right.

Usage (M = path to the book's manifest.json; the PDF sits next to it):

  python pdf_ingest.py --manifest M debug --pages 12,40   # classified rows of some pages
  python pdf_ingest.py --manifest M build --no-images     # parse only: pages/items/chunks JSON + stats
  python pdf_ingest.py --manifest M build                 # ... plus page images and thumbs
  python pdf_ingest.py --manifest M embed-local           # local gte-small vectors (dry run)
  python pdf_ingest.py --manifest M retrieval-test        # manifest retrieval_questions vs local vectors
  python pdf_ingest.py --manifest M upload                # books, pages, items, images, chunks
  python pdf_ingest.py --manifest M verify                # row counts from Supabase

Page model: pdf_page is the real PDF page. printed_page comes from the
manifest's folio offsets and is checked against the folios the pages print.

Config: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, TEXTBOOK_BUCKET, TB_EMBED_SECRET
from the environment or ingest/.env (see .env.example).
"""
from __future__ import annotations

import argparse
import io
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

try:
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    sys.exit("pip install -r requirements.txt  (PyMuPDF is missing)")

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

LIG = {"ﬁ": "fi", "ﬂ": "fl", "ﬀ": "ff", "ﬃ": "ffi", "ﬄ": "ffl"}
OPS = {"=", "+", "–", "-", "−", "×", "÷", "/", "x"}
END_PUNCT = tuple(".?!:;)”’\"")

# --------------------------------------------------------------------------- #
# manifest configuration (defaults documented in MANIFEST.md)
# --------------------------------------------------------------------------- #
DEFAULT_FONTS = {
    "body": [],            # body text font(s); REQUIRED for a useful build
    "display": [],         # heading / caption / folio display font(s); REQUIRED for a useful build
    "running_head": None,  # default: display
    "folio": None,         # default: running_head
    "footnote": None,      # default: body
    "caption": None,       # default: display
    "contents_label": None,  # default: display
    "italic": ["Italic"],
    "bold_italic": ["BoldItalic"],
    "bold": ["Bold"],
    "h3_alt": [],
}
DEFAULT_SIZES = {
    "body": [9.7, 10.3],
    "footnote_max": 9.3,
    "caption": [9.5, 10.5],
    "caption_title": [8.5, 9.3],
    "title_min": 17,
    "chapter_opener_min": 17,
    "chapter_title": [23, 25],
    "drop_cap_min": 26,
    "head_max": 11.5,
    "contents_max": 13,
    "chapter_appendix_min": 20,
    "h1": [11.6, 12.4],
    "h2": [10.6, 11.4],
    "h3": [9.6, 10.4],
    "h3_alt": [10, 11],
}
DEFAULT_GEOMETRY = {
    "head_max_y": 62,
    "folio_band": 0.10,
    "footnote_min_y": 150,
    "left_margin_x": 72,
    "para_indent": 18,
    "h1_max_x": 84,
    "h2_max_x": 80,
    "h3_max_x": 80,
    "text_max_x0": 135,
    "wide_row_x1": 395,
    "runin_min_x1": 300,
    "para_gap": 7,
}
DEFAULT_CONTENTS = {
    "chapter_label": r"Chapter (\d{1,2})",
    "intro_label": "INTRODUCTION",
    "end_labels": r"(Afterword|Bibliography|Index)",
    "level2_x": 102,
    "wrap_x": 116,
}
DEFAULT_INDEX = {"column_x": [72, 258], "column_width": 150, "continuation_indent": 16, "sub_indent": 6}
DEFAULT_BOOKMARKS = {"skip_prefixes": ["Part "], "skip_titles": ["Contents"], "skip_regex": r"^(?:Chapter\s+)?\d{1,2}\b",
                     "title_separator": " • ", "header_min_page": 5}
DEFAULT_PATTERNS = {
    "caption": r"^(EXHIBIT|Exhibit|FIGURE|Figure|TABLE|Table|APPENDIX|Appendix)\s+(\d{1,2})\.(\d{1,3})\s*(?:\(([a-z])\))?\s*(.*)$",
    "caption_kinds": {"EXHIBIT": "exhibit", "FIGURE": "figure", "TABLE": "table", "APPENDIX": "appendix"},
    "mention_labels": None,     # default: every caption label except APPENDIX
    "chapter_opener": r"\^?Chapter (\d{1,2})",
}
DEFAULT_TEXT = {"bullets": ["■", "•", "▪", "□", "●"], "keep_upper": ["I.", "II.", "III.", "IV.", "V."]}
DEFAULT_CHUNKING = {"target_words": 450, "min_words": 150, "own_chunk_min_words": 80, "carry_max_words": 60}


def as_list(v) -> list[str]:
    if v is None:
        return []
    return [v] if isinstance(v, str) else list(v)


class Cfg:
    def __init__(self, m: dict):
        L = m.get("layout", {})
        F = {**DEFAULT_FONTS, **L.get("fonts", {})}
        self.body = as_list(F["body"])
        self.display = as_list(F["display"])
        self.running_head = as_list(F["running_head"]) or self.display
        self.folio = as_list(F["folio"]) or self.running_head
        self.footnote = as_list(F["footnote"]) or self.body
        self.caption = as_list(F["caption"]) or self.display
        self.contents_label = as_list(F["contents_label"]) or self.display
        self.italic = as_list(F["italic"])
        self.bold_italic = as_list(F["bold_italic"])
        self.bold = as_list(F["bold"])
        self.h3_alt = as_list(F["h3_alt"])
        self.size = {**DEFAULT_SIZES, **L.get("sizes", {})}
        self.geo = {**DEFAULT_GEOMETRY, **L.get("geometry", {})}
        self.contents = {**DEFAULT_CONTENTS, **L.get("contents", {})}
        self.index = {**DEFAULT_INDEX, **L.get("index", {})}
        self.bookmarks = {**DEFAULT_BOOKMARKS, **L.get("bookmarks", {})}
        self.render_dpi = int(L.get("render_dpi", 200))
        self.thumb_dpi = int(L.get("thumb_dpi", 60))
        P = {**DEFAULT_PATTERNS, **m.get("patterns", {})}
        self.caption_rx = re.compile(P["caption"])
        self.caption_kinds = {k.upper(): v for k, v in P["caption_kinds"].items()}
        ml = P["mention_labels"]
        self.mention_labels = [x.upper() for x in (ml if ml is not None else [k for k in self.caption_kinds if k != "APPENDIX"])]
        self.chapter_opener = re.compile(P["chapter_opener"])
        self.contents_chapter = re.compile(self.contents["chapter_label"])
        self.contents_end = re.compile(self.contents["end_labels"])
        T = {**DEFAULT_TEXT, **m.get("text", {})}
        self.bullets = set(T["bullets"])
        self.bullet_rx = re.compile(r"^(?:[" + re.escape("".join(sorted(self.bullets))) + r"]\s*)+") if self.bullets else None
        self.keep_upper = {w.upper(): w for w in T["keep_upper"]}
        ch = {**DEFAULT_CHUNKING, **m.get("chunking", {})}
        self.chunk_target = int(ch["target_words"])
        self.chunk_min = int(ch["min_words"])
        self.own_chunk_min = int(ch["own_chunk_min_words"])
        self.carry_max = int(ch["carry_max_words"])
        lm = float(self.geo["left_margin_x"])
        self.lm = lm
        self.lm_near = lm + 4                                   # "at the left margin"
        self.indented = lm + float(self.geo["para_indent"]) - 2  # a first-line indent starts here

    @staticmethod
    def has(font: str, names: list[str]) -> bool:
        return any(n in font for n in names)

    def in_range(self, key: str, v: float) -> bool:
        lo, hi = self.size[key]
        return lo <= v <= hi

    def is_bold_italic(self, font: str) -> bool:
        return self.has(font, self.bold_italic)

    def is_italic(self, font: str) -> bool:
        return self.has(font, self.italic) and not self.is_bold_italic(font)


C: Cfg = Cfg({})          # set in main()


def clean(s: str) -> str:
    s = re.sub(r"[\x00-\x1f﻿­]", "", s)
    for k, v in LIG.items():
        s = s.replace(k, v)
    return common.ODD_SPACES.sub(" ", s)


def norm_key(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def norm_term(s: str) -> str:
    s = re.sub(r"\([^)]*\)", " ", s.lower())
    w = re.sub(r"[^a-z0-9&/]+", " ", s).split()
    if w and len(w[-1]) > 3 and w[-1].endswith("s") and not w[-1].endswith("ss"):
        w[-1] = w[-1][:-1]
    return " ".join(w)


def smart_title(s: str) -> str:
    small = {"a", "an", "and", "as", "at", "by", "for", "in", "of", "on", "or", "the", "to", "vs.", "with"}
    out = []
    for i, w in enumerate(s.split()):
        if w.upper() in C.keep_upper:
            out.append(C.keep_upper[w.upper()])
        elif i and w.lower() in small:
            out.append(w.lower())
        else:
            out.append(w[:1].upper() + w[1:].lower())
    return " ".join(out)


# --------------------------------------------------------------------------- #
# lines and rows
# --------------------------------------------------------------------------- #
class Line:
    """One PyMuPDF text line: segments with sup/sub marks, in reading coordinates."""
    __slots__ = ("segs", "x0", "y0", "x1", "y1", "font", "size", "color", "rot", "text", "bullet")

    def __init__(self, ln: dict, page_h: float, rotated_page: bool):
        B = C.bullets
        spans = [s for s in ln["spans"] if clean(s["text"]).strip()]
        self.bullet = any(clean(s["text"]).strip() in B for s in spans)
        text_spans = [s for s in spans if clean(s["text"]).strip() not in B]
        ln = {**ln, "spans": [s for s in ln["spans"] if clean(s["text"]).strip() not in B]}
        if not text_spans:                         # a bullet glyph on its own line: only its position matters
            self.segs, self.text, self.rot = [], "", tuple(round(v) for v in ln["dir"]) != (1, 0)
            self.font, self.size, self.color = spans[0]["font"], round(spans[0]["size"], 1), spans[0]["color"]
            self.x0, self.y0, self.x1, self.y1 = ln["bbox"]
            return
        spans = text_spans
        main = max(spans, key=lambda s: (round(s["size"], 1), len(s["text"])))
        msize, moy = main["size"], main["origin"][1]
        d = tuple(round(v) for v in ln["dir"])
        self.rot = d != (1, 0)
        segs = []
        for s in ln["spans"]:
            t = clean(s["text"])
            if not t:
                continue
            style = ""
            if t.strip() and s["size"] <= msize * 0.8 and not self.rot:
                oy = s["origin"][1]
                style = "sup" if oy < moy - 1 else "sub" if oy > moy + 0.8 else ""
            elif t.strip() and s["size"] <= msize * 0.8 and self.rot:
                ox, mox = s["origin"][0], main["origin"][0]      # dir (0,-1): "up" is -x
                style = "sup" if ox < mox - 1 else "sub" if ox > mox + 0.8 else ""
            segs.append((t, style, s["font"]))
        self.segs = segs
        nonsup = [s for s in spans if s["size"] > msize * 0.8]
        first = nonsup[0] if nonsup else spans[0]
        self.font, self.size, self.color = first["font"], round(first["size"], 1), first["color"]
        x0, y0, x1, y1 = ln["bbox"]
        if rotated_page and d == (0, -1):
            x0, y0, x1, y1 = page_h - y1, x0, page_h - y0, x1
        self.x0, self.y0, self.x1, self.y1 = x0, y0, x1, y1
        self.text = self.render("exhibit")

    @property
    def yc(self) -> float:
        return (self.y0 + self.y1) / 2

    def render(self, mode: str) -> str:
        out = ""
        for t, style, _ in self.segs:
            ts = t.strip()
            if style == "sup" and ts:
                if mode == "prose" and re.fullmatch(r"\d{1,3}", ts):
                    out = out.rstrip() + f"[{ts}]" + (" " if t.endswith(" ") else "")
                else:
                    out = out.rstrip() + "^" + ts + (" " if t.endswith(" ") else "")
            elif style == "sub" and ts:
                out = out.rstrip() + "_" + (ts if " " not in ts else "{" + ts + "}") + (" " if t.endswith(" ") else "")
            else:
                out += t
        return re.sub(r" {2,}", " ", out).strip()


class Row:
    __slots__ = ("cells", "page", "cls", "extra", "bullet")

    def __init__(self, cells: list[Line], page: int):
        self.bullet = any(c.bullet for c in cells)
        cells = [c for c in cells if c.segs]
        self.cells = sorted(cells, key=lambda c: c.x0)
        self.page = page
        self.cls = ""
        self.extra = {}

    @property
    def x0(self): return self.cells[0].x0
    @property
    def x1(self): return max(c.x1 for c in self.cells)
    @property
    def y0(self): return min(c.y0 for c in self.cells)
    @property
    def y1(self): return max(c.y1 for c in self.cells)
    @property
    def size(self): return max(c.size for c in self.cells)

    def body(self) -> list[Line]:
        """Cells without a leading bullet glyph."""
        return self.cells

    def text(self, mode: str = "exhibit") -> str:
        out, prev = "", None
        if self.bullet and mode == "exhibit":
            out, prev = "-", None
        for c in self.cells:
            t = c.render(mode)
            if prev is None:
                out = (out + " " + t) if out else t
            else:
                gap = c.x0 - prev.x1
                glue = " " if (gap < 8 or t in OPS or prev.text in OPS or t.startswith("=") or mode == "prose") else " | "
                out += glue + t
            prev = c
        return out


def page_rows(page: fitz.Page, pno: int) -> tuple[list[Row], bool]:
    H = page.rect.height
    raw = [ln for b in page.get_text("dict")["blocks"] if b.get("type") == 0 for ln in b["lines"]
           if any(clean(s["text"]).strip() for s in ln["spans"])]
    n_rot = sum(len("".join(s["text"] for s in ln["spans"])) for ln in raw if tuple(round(v) for v in ln["dir"]) == (0, -1))
    n_all = sum(len("".join(s["text"] for s in ln["spans"])) for ln in raw) or 1
    rotated = n_rot / n_all > 0.5
    lines = [Line(ln, H, rotated) for ln in raw]
    if rotated:
        lines = [l for l in lines if l.rot]          # the upright folio / running head are dropped
    lines.sort(key=lambda l: (l.yc, l.x0))
    seen_at: dict[str, list[Line]] = defaultdict(list)       # text set twice at the same spot (drop shadows)
    uniq = []
    for l in lines:
        if any(abs(o.x0 - l.x0) < 2.5 and abs(o.y0 - l.y0) < 2.5 for o in seen_at[l.text]):
            continue
        seen_at[l.text].append(l)
        uniq.append(l)
    lines = uniq
    rows: list[list[Line]] = []
    for l in lines:
        if rows:
            ref = rows[-1]
            yc = sum(c.yc for c in ref) / len(ref)
            tol = max(1.2, 0.4 * min(l.size, min(c.size for c in ref)))
            if abs(l.yc - yc) <= tol:
                ref.append(l)
                continue
        rows.append([l])
    out = [Row(r, pno) for r in rows]
    return [r for r in out if r.cells], rotated


def boxes(page: fitz.Page) -> list[fitz.Rect]:
    out = []
    W, H = page.rect.width, page.rect.height
    for d in page.get_drawings():
        r = d["rect"]
        if r.height > 14 and r.width > 60 and not (r.width > W * 0.9 and r.height > H * 0.8):
            out.append(r)
    return out


# --------------------------------------------------------------------------- #
# book model
# --------------------------------------------------------------------------- #
class Book:
    def __init__(self, manifest: dict, pdf_file: Path):
        self.m = manifest
        self.doc = fitz.open(pdf_file)
        self.n = len(self.doc)
        self.src = manifest.get("source", {})
        if "folio_offset" not in self.src:
            sys.exit("manifest source.folio_offset is required (pdf page minus printed page for arabic folios)")
        self.notes: list[str] = []
        self.rows: dict[int, list[Row]] = {}
        self.rotated: set[int] = set()
        self.boxes: dict[int, list[fitz.Rect]] = {}
        for i in range(self.n):
            self.rows[i + 1], rot = page_rows(self.doc[i], i + 1)
            if rot:
                self.rotated.add(i + 1)
            self.boxes[i + 1] = boxes(self.doc[i])
        self.vocab = Counter()
        for pg, rows in self.rows.items():
            for r in rows:
                toks = re.findall(r"[A-Za-z][A-Za-z\-']*", r.text())
                for t in toks[:-1] if r.text().endswith("-") else toks:
                    self.vocab[t.lower()] += 1
        self.find_chapters()
        self.parse_contents()
        self.parse_index()

    # ---- page numbers ------------------------------------------------------
    def printed(self, pdf: int) -> str | None:
        s = self.src
        first = s.get("first_arabic_pdf_page", 1)
        last = s.get("last_printed_pdf_page", self.n)
        if first <= pdf <= last:
            return str(pdf - s["folio_offset"])
        if s.get("front_matter_offset") is not None and 2 <= pdf < first and pdf - s["front_matter_offset"] >= 1:
            return common.int_to_roman(pdf - s["front_matter_offset"])
        return None

    def check_folios(self) -> dict:
        ok = bad = 0
        wrong = []
        band = float(C.geo["folio_band"])
        for pg, rows in self.rows.items():
            if pg in self.rotated:
                continue
            H = self.doc[pg - 1].rect.height
            for r in rows:
                for c in r.cells:
                    if (c.y0 < H * band or c.y0 > H * (1 - band)) and C.has(c.font, C.folio) and re.fullmatch(r"\d{1,3}|[ivxl]+", c.text):
                        if c.text == self.printed(pg):
                            ok += 1
                        else:
                            bad += 1
                            wrong.append((pg, c.text))
        return {"folios_read": ok + bad, "agree": ok, "disagree": wrong}

    # ---- chapters ----------------------------------------------------------
    def find_chapters(self) -> None:
        starts = {}
        for pg, rows in self.rows.items():
            for i, r in enumerate(rows):
                m = C.chapter_opener.fullmatch(r.text())
                if m and r.size >= float(C.size["chapter_opener_min"]):
                    title = " ".join(x.text() for x in rows[i + 1: i + 3] if C.in_range("chapter_title", x.size))
                    starts[int(m.group(1))] = (pg, title)
        toc1 = sorted(p for lvl, t, p in self.doc.get_toc() if lvl == 1)
        self.chapters: dict[int, dict] = {}
        order = sorted(starts)
        parts = self.src.get("parts", {})
        for k, ch in enumerate(order):
            pg, title = starts[ch]
            nxt = starts[order[k + 1]][0] if k + 1 < len(order) else self.n + 1
            nxt = min([nxt] + [p for p in toc1 if p > pg])
            end = nxt - 1
            while end > pg and not self.rows[end]:
                end -= 1
            self.chapters[ch] = {"start": pg, "end": end, "title": title, "part": parts.get(str(ch))}
        self.zone_of: dict[int, tuple] = {}
        for ch, c in self.chapters.items():
            for p in range(c["start"], c["end"] + 1):
                self.zone_of[p] = ("ch", ch)
        for z in self.src.get("zones", []):
            for p in range(z["pdf"][0], z["pdf"][1] + 1):
                self.zone_of[p] = ("zone", z["name"])

    def root(self, zone: tuple) -> str:
        return f"Ch {zone[1]} {self.chapters[zone[1]]['title']}" if zone[0] == "ch" else zone[1]

    # ---- printed Contents ----------------------------------------------------
    def parse_contents(self) -> None:
        self.contents = []
        rng = self.src.get("contents_pdf_pages")
        if not rng:
            self.notes.append("no source.contents_pdf_pages: sections come only from body headings (no Contents refs)")
            return
        a, b = rng
        head_y = float(C.geo["head_max_y"])
        intro = C.contents["intro_label"].upper()
        lvl2_x, wrap_x = float(C.contents["level2_x"]), float(C.contents["wrap_x"])
        entries, cur = [], None
        for pg in range(a, b + 1):
            for r in self.rows[pg]:
                if r.y0 < head_y or r.size > float(C.size["contents_max"]):
                    continue
                first = r.cells[0]
                t = r.text("prose")
                page = None
                last = r.cells[-1]
                if len(r.cells) > 1 and re.fullmatch(r"\d{1,3}|[ivxl]+", last.text):
                    page, t = last.text, " ".join(c.render("prose") for c in r.cells[:-1])
                else:
                    m = re.match(r"^(.*\S)\s+(\d{1,3})$", t)
                    if m and C.has(first.font, C.body):
                        t, page = m.group(1), m.group(2)
                if C.has(first.font, C.contents_label):
                    m = C.contents_chapter.fullmatch(first.text)
                    if m:
                        cur = int(m.group(1))
                    elif first.text.upper() == intro:
                        cur = 0
                    elif cur is not None and C.contents_end.match(first.text):
                        cur = None
                    continue
                if cur is None or not C.has(first.font, C.body):
                    continue
                x = round(first.x0)
                if entries and entries[-1]["page"] is None:                         # wrapped title
                    entries[-1]["title"] += " " + t
                    entries[-1]["page"] = page
                    continue
                if x >= wrap_x and entries:                                           # wrap after a page number
                    entries[-1]["title"] += " " + t
                    continue
                entries.append({"ch": cur, "lvl": 1 if x < lvl2_x else 2, "title": t, "page": page})
        # number them by position
        counters: dict[int, list[int]] = defaultdict(lambda: [0, 0])
        for e in entries:
            c = counters[e["ch"]]
            if e["lvl"] == 2 and c[0] == 0:
                e["lvl"] = 1                       # a sub-entry printed before any first-level entry
            if e["lvl"] == 1:
                c[0] += 1
                c[1] = 0
                e["ref"] = f"{e['ch']}.{c[0]}"
            else:
                c[1] += 1
                e["ref"] = f"{e['ch']}.{c[0]}.{c[1]}"
            e["used"] = False
        nop = [e["title"] for e in entries if e["page"] is None]
        if nop:
            self.notes.append(f"Contents entries with no page number read: {nop}")
        self.contents = entries

    # ---- Index (for the key-term filter) -------------------------------------
    def parse_index(self) -> None:
        self.index_terms: dict[str, str] = {}
        rng = self.src.get("index_pdf_pages")
        if not rng:
            self.notes.append("no source.index_pdf_pages: no keyword items (key terms are confirmed against the Index)")
            return
        a, b = rng
        head_y = float(C.geo["head_max_y"])
        cols = [float(x) for x in C.index["column_x"]]
        width = float(C.index["column_width"])
        cont, sub = float(C.index["continuation_indent"]), float(C.index["sub_indent"])
        terms: dict[str, str] = {}
        main = None
        for pg in range(a, b + 1):
            lines = [c for r in self.rows[pg] for c in r.cells if r.y0 > head_y and C.has(c.font, C.body)]
            for k, col_x in enumerate(cols):
                hi = min(col_x + width, cols[k + 1] - 4) if k + 1 < len(cols) else col_x + width
                col = sorted((c for c in lines if col_x - 4 <= c.x0 < hi), key=lambda c: c.y0)
                for c in col:
                    ind = round(c.x0 - col_x)
                    t = c.render("prose")
                    if ind >= cont or len(t) <= 1:
                        continue                                    # continuation line / letter heading
                    m = re.match(r"^(.*?)(?:,\s*\d|[.,]\s*See\b|$)", t)
                    term = m.group(1).strip(" ,.")
                    if not term or term[0].isdigit():
                        continue
                    pages = t[len(m.group(1)):].strip(" ,")
                    if ind < sub:
                        main = term
                        keys = [term]
                    else:
                        keys = [term, f"{term} {main}", f"{main} {term}"] if main else [term]
                    par = re.findall(r"\(([^)]+)\)", term)
                    for kk in keys + par:
                        nk = norm_term(kk)
                        if nk and nk not in terms:
                            terms[nk] = pages
        self.index_terms = terms


# --------------------------------------------------------------------------- #
# classify rows -> blocks
# --------------------------------------------------------------------------- #
def in_box(row: Row, bxs: list[fitz.Rect]) -> bool:
    c = row.body()[0]
    x, y = (c.x0 + min(c.x1, c.x0 + 40)) / 2, c.yc
    return any(b.x0 - 1 <= x <= b.x1 + 1 and b.y0 - 1 <= y <= b.y1 + 1 for b in bxs)


def is_folio_text(t: str) -> bool:
    return bool(re.fullmatch(r"\d{1,3}|[ivxl]+", t))


def classify_page(book: Book, pg: int) -> None:
    """Give each row a class: head, foot, caption, drop, title, h1, h2, h3, p (prose) or ex (exhibit content)."""
    rows = book.rows[pg]
    S, G = C.size, C.geo
    if pg in book.rotated:
        for r in rows:
            m = C.caption_rx.match(r.cells[0].text)
            r.cls = "caption" if m and C.has(r.cells[0].font, C.caption) else "ex"
        return
    H = book.doc[pg - 1].rect.height
    bxs = book.boxes[pg]
    foot = False
    is_body = lambda f: C.has(f, C.body)  # noqa: E731
    drop = next((r for r in rows if C.has(r.cells[0].font, C.display) and r.cells[0].size >= S["drop_cap_min"] and len(r.cells[0].text) == 1), None)
    if drop is not None:                          # the drop cap sorts after the line it starts: put it first
        k = next((i for i, r in enumerate(rows) if r is not drop and r.y0 >= drop.y0 - 2 and is_body(r.cells[0].font)), None)
        if k is not None:
            rows.remove(drop)
            rows.insert(rows.index(next(r for r in rows if r.y0 >= drop.y0 - 2 and is_body(r.cells[0].font))), drop)
    prev_cls = ""
    for r in rows:
        c0 = r.cells[0]
        b0 = r.body()[0]
        t0 = c0.text
        comp = C.has(c0.font, C.display)
        if r.y0 < G["head_max_y"] and (r.size <= S["head_max"]) and C.has(c0.font, C.running_head):
            r.cls = "head"
        elif r.y0 > H * (1 - G["folio_band"]) and C.has(c0.font, C.folio) and comp and is_folio_text(t0):
            r.cls = "head"
        elif foot and C.has(b0.font, C.footnote) and b0.size <= S["footnote_max"]:
            r.cls = "foot"
            if c0.segs[0][1] == "sup" and re.fullmatch(r"\d{1,3}", c0.segs[0][0].strip()):
                r.extra["num"] = c0.segs[0][0].strip()
        elif c0.segs[0][1] == "sup" and re.fullmatch(r"\d{1,3}", c0.segs[0][0].strip()) and is_body(c0.font) and c0.size <= S["footnote_max"] \
                and r.y0 > G["footnote_min_y"] and len(c0.segs) > 1:
            r.cls, foot = "foot", True
            r.extra["num"] = c0.segs[0][0].strip()
        elif comp and C.has(c0.font, C.caption) and C.caption_rx.match(t0) and C.in_range("caption", c0.size):
            r.cls = "caption"
        elif comp and c0.size >= S["drop_cap_min"] and len(t0) == 1:
            r.cls = "drop"
        elif comp and c0.size >= S["title_min"]:
            in_ch = book.zone_of.get(pg, ("", 0))[0] == "ch"
            r.cls = "h1" if (C.in_range("chapter_title", c0.size) and in_ch and pg != book.chapters[book.zone_of[pg][1]]["start"]) else "title"
        elif comp and C.in_range("h1", c0.size) and c0.x0 < G["h1_max_x"]:
            r.cls = "h1"
        elif comp and C.in_range("h2", c0.size) and c0.x0 < G["h2_max_x"] and not in_box(r, bxs):
            r.cls = "h2"
        elif ((comp and C.in_range("h3", c0.size)) or (C.h3_alt and C.has(c0.font, C.h3_alt) and C.in_range("h3_alt", c0.size) and len(r.cells) == 1)) \
                and c0.x0 < G["h3_max_x"] and not in_box(r, bxs):
            r.cls = "h3"                                   # may carry run-in body text in later cells
        else:
            body = r.body()
            sab = is_body(b0.font) and C.in_range("body", b0.size) and b0.color != 0xFFFFFF
            one = len(body) == 1
            margin = b0.x0 < G["text_max_x0"]
            if drop is not None and r.y0 < drop.y1 + 2 and sab:
                r.cls = "p"
                r.extra["cont"] = True
            elif sab and one and margin and not in_box(r, bxs):
                wide = r.x1 >= G["wide_row_x1"]
                ends = r.text().endswith(END_PUNCT)
                label = C.has(b0.font, C.bold) and len(r.text().split()) <= 8          # a bold side-heading on its own line
                r.cls = "p" if (wide or ends or prev_cls == "p" or r.bullet or label) else "ex"
            else:
                r.cls = "ex"
        if r.cls not in ("head",):
            prev_cls = r.cls


class Blocks:
    """Reading-order stream for one zone (a chapter, the Introduction, …)."""

    def __init__(self):
        self.items: list[dict] = []
        self.foot: dict[str, str] = {}


def join_text(book: Book, a: str, b: str) -> str:
    if not a:
        return b
    if a.endswith("-") and b:
        lw = re.findall(r"[A-Za-z][A-Za-z\-']*-$", a)
        rw = re.match(r"[A-Za-z']+", b)
        if lw and rw:
            left, right = lw[0][:-1], rw.group(0)
            solid, hyph = (left + right).lower(), (left + "-" + right).lower()
            if right[0].isupper() or book.vocab[hyph] > book.vocab[solid]:
                return a + b
            if book.vocab[solid] or not book.vocab[hyph]:
                return a[:-1] + b
        return a + b
    if a.endswith(("—", "/")):
        return a + b
    return a + " " + b


def exhibit_text(rows: list[Row]) -> tuple[str, str]:
    """(text, layout) for an exhibit's content rows."""
    if not rows:
        return "", "empty"
    lines: list[str] = []
    formula = False
    used = set()
    for i, r in enumerate(rows):
        if i in used:
            continue
        eq = [k for k, c in enumerate(r.cells) if c.text == "="]
        if eq and eq[0] == len(r.cells) - 1 and 0 < i < len(rows) - 1 and (i - 1) not in used:
            up, dn, e = rows[i - 1], rows[i + 1], r.cells[eq[0]]
            if up.x0 > e.x0 - 2 and dn.x0 > e.x0 - 2 and dn.y0 - up.y1 < 2.2 * r.size and up.page == dn.page == r.page:
                lhs = " ".join(c.text for c in r.cells[: eq[0]])
                num, den = up.text(), dn.text()
                wrap = lambda s: f"({s})" if (" " in s and not (s.startswith("(") and s.endswith(")"))) else s  # noqa: E731
                lines.pop()                                      # the numerator row was already written
                lines.append(f"{lhs} = {wrap(num)} / {wrap(den)}".strip())
                used.add(i + 1)
                formula = True
                continue
        if r.cells and all(c.text in OPS for c in r.cells) and 0 < i < len(rows) - 1 and (i - 1) not in used:
            up, dn = rows[i - 1], rows[i + 1]
            if dn.y0 - up.y1 < 2.2 * r.size and up.page == dn.page == r.page and not any(c.text in OPS for c in up.cells + dn.cells):
                toks = [((c.x0 + c.x1) / 2, c.text) for c in r.cells]
                low = list(dn.cells)
                for c in up.cells:                          # a label set on two lines around the operator row
                    mate = next((d for d in low if d.x0 < c.x1 and c.x0 < d.x1), None)
                    if mate:
                        low.remove(mate)
                    toks.append(((c.x0 + c.x1) / 2, c.text + (" " + mate.text if mate else "")))
                toks += [((d.x0 + d.x1) / 2, d.text) for d in low]
                lines.pop()
                lines.append(" ".join(t for _, t in sorted(toks)))
                used.add(i + 1)
                formula = True
                continue
        t = r.text()
        if C.bullet_rx is not None:
            t = C.bullet_rx.sub("- ", t)
        lines.append(t)
    ncell = [ln.count(" | ") + 1 for ln in lines]
    multi = sum(1 for n in ncell if n >= 2)
    if formula:
        layout = "formula"
    elif len(lines) >= 3 and len(set(ncell)) == 1 and ncell[0] >= 2:
        layout = "table"
        head = "| " + lines[0] + " |"
        lines = [head, "|" + "---|" * ncell[0]] + ["| " + ln + " |" for ln in lines[1:]]
    elif multi >= 0.5 * len(lines):
        layout = "rows"
    else:
        layout = "list"
    return "\n".join(lines), layout


def build_stream(book: Book) -> tuple[dict, list[dict], list[dict]]:
    """Returns (zone -> Blocks, exhibits, italic terms)."""
    G = C.geo
    LM, NEAR, INDENTED = C.lm, C.lm_near, C.indented
    gap_new = float(G["para_gap"])
    for pg in range(1, book.n + 1):
        classify_page(book, pg)
    streams: dict[tuple, Blocks] = defaultdict(Blocks)
    exhibits: list[dict] = []
    ex_by_ref: dict[tuple, dict] = {}
    terms: list[dict] = []
    for zone in sorted({z for z in book.zone_of.values()}, key=lambda z: min(p for p, zz in book.zone_of.items() if zz == z)):
        S = streams[zone]
        pages = sorted(p for p, z in book.zone_of.items() if z == zone)
        para = None                  # open paragraph block
        cur_ex = None                # open exhibit
        last_y1 = None
        fn_open = None
        ital = None                  # open italic run

        def close_para():
            nonlocal para, ital
            if ital and para is not None:
                terms.append({"term": ital["t"], "page": ital["page"], "block": para})
            ital = None
            para = None

        def close_ex():
            nonlocal cur_ex
            cur_ex = None

        for pg in pages:
            rows = book.rows[pg]
            imgs = [fitz.Rect(im["bbox"]) for im in book.doc[pg - 1].get_image_info() if fitz.Rect(im["bbox"]).get_area() > 10000]
            first_on_page = True
            fn_open = None
            for ri, r in enumerate(rows):
                cls = r.cls
                if cls in ("head", "title"):
                    continue
                if cls == "drop":
                    close_para(); close_ex()  # noqa: E702
                    para = {"type": "p", "text": r.cells[0].text, "page": pg, "end_page": pg, "glue": True, "x_left": LM, "x_text": LM}
                    S.items.append(para)
                    last_y1 = r.y1
                    continue
                if cls == "foot":
                    t = r.text("prose")
                    if "num" in r.extra:
                        fn_open = r.extra["num"]
                        t = re.sub(r"^\[\d+\]\s*", "", t)
                        S.foot.setdefault(fn_open, "")
                        if S.foot[fn_open]:
                            fn_open = f"{fn_open}@{pg}"          # a second note with the same number: keep both
                            S.foot[fn_open] = ""
                    if fn_open:
                        S.foot[fn_open] = join_text(book, S.foot[fn_open], t)
                    continue
                if cls == "caption":
                    close_para()
                    m = C.caption_rx.match(r.cells[0].text)
                    kind = m.group(1).upper()
                    ref = f"{m.group(2)}.{m.group(3)}{m.group(4) or ''}"
                    title = " ".join(x for x in [m.group(5)] + [c.text for c in r.cells[1:]] if x).strip()
                    key = (kind, ref)
                    if key in ex_by_ref:                          # continuation page of the same exhibit
                        cur_ex = ex_by_ref[key]
                        cur_ex["pages"].append(pg)
                    else:
                        cur_ex = {"type": "exhibit", "kind": kind, "ref": ref, "printed_ref": f"{m.group(2)}.{m.group(3)}" + (f"({m.group(4)})" if m.group(4) else ""),
                                  "title": title, "page": pg, "pages": [pg], "rows": [], "rotated": pg in book.rotated, "raster": False,
                                  "zone": zone, "cap_y": r.y1, "mixed_case": m.group(1) != m.group(1).upper()}
                        ex_by_ref[key] = cur_ex
                        exhibits.append(cur_ex)
                        S.items.append(cur_ex)
                    # raster test: an image below this caption and above the next prose/heading/caption row
                    nxt = next((x.y0 for x in rows[ri + 1:] if x.cls in ("p", "h1", "h2", "h3", "caption", "foot")), 1e9)
                    if pg not in book.rotated and any(im.y0 >= r.y0 - 5 and im.y0 < nxt for im in imgs):
                        cur_ex["raster"] = True
                    if pg in book.rotated and imgs:
                        cur_ex["raster"] = True
                    last_y1 = r.y1
                    first_on_page = False
                    continue
                if cls == "ex":
                    close_para()
                    if cur_ex is None:
                        prev = S.items[-1] if S.items else None
                        if first_on_page and prev is not None and prev["type"] == "exhibit":
                            cur_ex = prev                           # runs on from the previous page, no repeated caption
                            if pg not in cur_ex["pages"]:
                                cur_ex["pages"].append(pg)
                        else:
                            cur_ex = {"type": "anon", "rows": [], "page": pg, "pages": [pg]}
                            S.items.append(cur_ex)
                    if pg not in cur_ex["pages"]:                   # still open from the previous page: it spans this one too
                        cur_ex["pages"].append(pg)
                    # a wrapped caption title: small body type directly under the caption
                    if cur_ex["type"] == "exhibit" and not cur_ex["rows"] and len(r.cells) == 1 and C.has(r.cells[0].font, C.body) \
                            and C.in_range("caption_title", r.size) and r.y0 - cur_ex.get("cap_y", -99) < 6 and r.cells[0].segs[0][1] == "":
                        cur_ex["title"] += " " + r.text()
                        cur_ex["cap_y"] = r.y1
                    else:
                        cur_ex["rows"].append(r)
                    first_on_page = False
                    last_y1 = r.y1
                    continue
                first_on_page = False
                if cls in ("h1", "h2", "h3"):
                    close_ex()
                    t = r.cells[0].render("prose")
                    prev = S.items[-1] if S.items else None
                    runin = cls == "h3" and len(r.cells) > 1
                    if prev is not None and prev["type"] == cls and prev["page"] == pg and para is None and not prev.get("runin") and not runin \
                            and r.y0 - prev["y1"] < 6:
                        prev["text"] += " " + (r.text("prose") if not runin else t)      # wrapped heading
                        prev["y1"] = r.y1
                    else:
                        close_para()
                        S.items.append({"type": cls, "text": t if runin else r.text("prose"), "page": pg, "y1": r.y1, "runin": runin})
                    if runin:
                        body = " ".join(c.render("prose") for c in r.cells[1:])
                        para = {"type": "p", "text": body, "page": pg, "end_page": pg, "x_left": LM, "x_text": LM}
                        S.items.append(para)
                    last_y1 = r.y1
                    continue
                # ---- prose row -------------------------------------------------
                close_ex()
                body = r.body()
                bullet = r.bullet
                b0 = body[0]
                gap = (r.y0 - last_y1) if last_y1 is not None and not first_on_page else 0
                x = b0.x0
                new = para is None
                if para is not None and not r.extra.get("cont") and not para.get("glue"):
                    if bullet:
                        new = True
                    elif gap > gap_new:
                        new = True
                    elif para.get("bullet"):
                        new = x < para["x_text"] - 2            # back out at the margin: the list is over
                    elif x > para["x_left"] + 10:
                        new = True
                # a paragraph running over the page break
                if new and para is None and S.items and S.items[-1]["type"] == "p" and S.items[-1]["end_page"] == pg - 1 \
                        and ri == next((k for k, q in enumerate(rows) if q.cls != "head"), -1) and not bullet \
                        and not S.items[-1]["text"].endswith(END_PUNCT) and x < NEAR:
                    para, new = S.items[-1], False
                    para["x_left"] = x
                # run-in italic heading at a paragraph start
                h45 = None
                f0 = b0.segs[0][2] if b0.segs else ""
                if new and b0.segs and (C.is_italic(f0) or C.is_bold_italic(f0)) and len(b0.segs) > 1 and gap > gap_new and not bullet:
                    lead = ""
                    k = 0
                    while k < len(b0.segs) and b0.segs[k][2] == f0:
                        lead += b0.segs[k][0]
                        k += 1
                    rest = "".join(s[0] for s in b0.segs[k:])
                    if k < len(b0.segs) and len(lead.split()) <= 12 and (C.is_bold_italic(f0) or re.search(r"\s{2,}$|^\s{2,}", lead + "|" + rest) or lead.rstrip()[-1:] not in ",;"):
                        h45 = ("h4" if C.is_bold_italic(f0) else "h5", lead.strip())
                if new:
                    close_para()
                    para = {"type": "p", "text": "", "page": pg, "end_page": pg, "x_left": x if not bullet else LM, "bullet": bullet, "x_text": x}
                    if h45 and r.x1 > G["runin_min_x1"]:
                        para["runin_head"] = h45
                    S.items.append(para)
                    if x <= NEAR or bullet:
                        para["x_left"] = LM
                    else:
                        para["x_left"] = x - float(G["para_indent"]) if x >= INDENTED else x
                t = r.text("prose") if not bullet else " ".join(c.render("prose") for c in body)
                if para.get("glue"):
                    para["text"] += t
                    para.pop("glue")
                else:
                    para["text"] = join_text(book, para["text"], t)
                para["end_page"] = pg
                # italic runs (candidate key terms)
                for seg_t, style, font in b0.segs:
                    if style:
                        continue
                    if C.is_italic(font) and seg_t.strip():
                        if ital is None:
                            ital = {"t": seg_t.strip(), "page": pg}
                        else:
                            ital["t"] = join_text(book, ital["t"], seg_t.strip())
                    elif seg_t.strip():
                        if ital:
                            terms.append({"term": ital["t"], "page": ital["page"], "block": para})
                        ital = None
                last_y1 = r.y1
        close_para()
    return streams, exhibits, terms


# --------------------------------------------------------------------------- #
# sections, chunks, items
# --------------------------------------------------------------------------- #
def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z“\"(])", text) if s.strip()]


def zone_chapter(zone: tuple) -> int | None:
    if zone[0] == "ch":
        return zone[1]
    return 0 if str(zone[1]).upper() == C.contents["intro_label"].upper() else None


def contents_pdf_page(book: Book, e: dict) -> int | None:
    """pdf page a Contents entry points at: arabic via folio_offset, roman via front_matter_offset."""
    p = e.get("page")
    if not p:
        return None
    if p.isdigit():
        return int(p) + book.src["folio_offset"]
    if re.fullmatch(r"[ivxlc]+", p) and book.src.get("front_matter_offset") is not None:
        return common.roman_to_int(p) + book.src["front_matter_offset"]
    return None


def assign_headings(book: Book, streams: dict) -> None:
    """Match body headings to Contents entries; give each block its heading path and section ref."""
    for zone, S in streams.items():
        ch = zone_chapter(zone)
        cands = [e for e in book.contents if e["ch"] == ch] if ch is not None else []
        stack: dict[int, tuple[str, str | None, str]] = {}
        for b in S.items:
            if b["type"] in ("h1", "h2", "h3"):
                key = norm_key(b["text"])
                same = [e for e in cands if not e["used"] and norm_key(e["title"]) == key]
                near = [e for e in same if contents_pdf_page(book, e) is not None and abs(contents_pdf_page(book, e) - b["page"]) <= 2]
                hit = near[0] if near else next((e for e in same if not e["page"]), None)
                font_depth = {"h1": 1, "h2": 2, "h3": 3}[b["type"]]
                if hit:
                    hit["used"] = True
                    hit["body_page"] = b["page"]
                    depth, title, ref = hit["lvl"], hit["title"], hit["ref"]
                else:
                    depth = font_depth
                    title, ref = (smart_title(b["text"]) if b["text"].isupper() else b["text"]), None
                    # a heading below a Contents level-2 entry printed in the same font sits one level down
                    if 2 in stack and stack[2][1] and font_depth == 2 and b["type"] == "h2" and stack[2][2] == "h1":
                        depth = 3
                for d in [d for d in stack if d >= depth]:
                    del stack[d]
                stack[depth] = (title, ref, b["type"])
                b["depth"], b["title"] = depth, title
            path = [book.root(zone)] + [stack[d][0] for d in sorted(stack)]
            refs = [stack[d][1] for d in sorted(stack) if stack[d][1]]
            b["path"] = path
            b["section_ref"] = refs[-1] if refs else None


def caption_label(kind: str) -> str:
    return kind[:1].upper() + kind[1:].lower()


def caption_item_kind(kind: str) -> str:
    return C.caption_kinds.get(kind, kind.lower())


def build_chunks(book: Book, streams: dict, exhibits: list[dict]) -> list[dict]:
    # exhibit text + referring sentences
    mention: dict[tuple[str, str], list[str]] = defaultdict(list)
    for zone, S in streams.items():
        for b in S.items:
            if b["type"] != "p":
                continue
            for s in sentences(b["text"]):
                for lab in C.mention_labels:
                    if caption_label(lab) not in s:
                        continue
                    for m in re.finditer(r"(\d{1,2}\.\d{1,3})(?:\(([a-z])\))?", s):
                        mention[(lab, m.group(1) + (m.group(2) or ""))].append(s)
                        if m.group(2):
                            mention[(lab, m.group(1))].append(s)
    for e in exhibits:
        e["content"], e["layout"] = exhibit_text(e["rows"])
        e["raster"] = bool(e["raster"] and common.words(e["content"]) < 40)      # live text over a background image is not a raster exhibit
        if e["raster"] or (not e["content"] and e["rotated"]):
            e["raster"], e["layout"] = True, "raster"
        label = f"{caption_label(e['kind'])} {e['printed_ref']}"
        e["label"] = f"{label} {e['title']}".strip()
        refs = []
        if e["kind"] in C.mention_labels:
            for s in mention.get((e["kind"], e["ref"]), []):
                if s not in refs:
                    refs.append(s)
        e["refs"] = refs[:3]
        parts = [e["label"]]
        if e["raster"]:
            ik = caption_item_kind(e["kind"])
            word = "exhibit" if ik in ("exhibit", "appendix") else ik
            parts.append(f"[Image {word} — read the page image: book_get_pages \"{label.lower()}\"]")
        if e["content"]:
            parts.append(e["content"])
        e["text_core"] = "\n\n".join(parts)
        e["words"] = common.words(e["text_core"])
        e["read_image"] = e["layout"] != "table"

    chunks: list[dict] = []

    def emit(zone, path, section_ref, kind, blocks_text, p0, p1, extra=None):
        text = "\n\n".join(t for t in blocks_text if t).strip()
        if not text:
            return
        S = streams[zone]
        nums = []
        for n in re.findall(r"\[(\d{1,3})\]", text):
            if n in S.foot and n not in nums:
                nums.append(n)
        if nums:
            text += "\n\nFootnotes:\n" + "\n".join(f"[{n}] {S.foot[n]}" for n in nums)
        ch = zone[1] if zone[0] == "ch" else None
        chunks.append({"chapter": ch, "section_ref": section_ref, "heading_path": " > ".join(path), "kind": kind,
                       "start_page": p0, "end_page": p1, "printed_start": book.printed(p0), "printed_end": book.printed(p1),
                       "text": text,
                       "extra": {"words": common.words(text), "chars": len(text), "seq": len(chunks), **(extra or {})}})

    for zone, S in streams.items():
        cur: list[str] = []
        cur_meta = None           # (path, section_ref, p0)
        cur_end = None
        carry: list[str] = []
        carry_p0 = None

        def flush(new_path=None):
            nonlocal cur, cur_meta, cur_end, carry, carry_p0
            if cur and cur_meta:
                w = sum(common.words(t) for t in cur)
                if new_path is not None and w < C.carry_max and len(new_path) > len(cur_meta[0]) and new_path[: len(cur_meta[0])] == cur_meta[0]:
                    carry, carry_p0 = cur, cur_meta[2]            # short lead-in: goes into its first sub-section
                else:
                    emit(zone, cur_meta[0], cur_meta[1], "prose", cur, cur_meta[2], cur_end)
            cur, cur_meta, cur_end = [], None, None

        def add(b, text, p0, p1):
            nonlocal cur, cur_meta, cur_end, carry, carry_p0
            w = common.words(text)
            if cur and sum(common.words(t) for t in cur) + w > C.chunk_target and sum(common.words(t) for t in cur) >= C.chunk_min:
                flush()
            if cur_meta is None:
                cur_meta = (b["path"], b["section_ref"], carry_p0 if carry else p0)
                cur = carry
                carry, carry_p0 = [], None
            cur.append(text)
            cur_end = p1

        last_path = None
        for b in S.items:
            if b["type"] in ("h1", "h2", "h3"):
                flush(b["path"])
                last_path = b["path"]
                continue
            if b["type"] == "p":
                t = b["text"]
                if b.get("bullet"):
                    t = "- " + t
                path = b["path"]
                rh = b.get("runin_head")
                if rh:
                    lead = rh[1]
                    if t.startswith(lead):
                        t = f"{lead}. " + t[len(lead):].lstrip() if not lead.endswith((".", ":", "?")) else t
                    if cur and sum(common.words(x) for x in cur) >= C.chunk_min:
                        flush()
                    if cur_meta is None:
                        b = {**b, "path": path + [lead]}
                add(b, t, b["page"], b["end_page"])
            elif b["type"] == "anon":
                t, _ = exhibit_text(b["rows"])
                if t:
                    add({**b}, t, b["pages"][0], b["pages"][-1])
            elif b["type"] == "exhibit":
                if b["words"] >= C.own_chunk_min or b["raster"] or b["rotated"]:
                    text = [b["text_core"]]
                    if b["refs"]:
                        text.append("Referenced in the text: " + " ".join(b["refs"]))
                    emit(zone, b["path"] + [b["label"]], b["section_ref"], "exhibit", text, b["pages"][0], b["pages"][-1],
                         {"exhibit": b["ref"], "layout": b["layout"], "read_image": b["read_image"], "rotated": b["rotated"] or None})
                    b["own_chunk"] = True
                else:
                    add(b, b["text_core"], b["pages"][0], b["pages"][-1])
                    b["own_chunk"] = False
        flush()
        if carry:
            emit(zone, last_path or [book.root(zone)], None, "prose", carry, carry_p0, carry_p0)
    for i, c in enumerate(chunks):
        c["extra"]["seq"] = i
        c["extra"] = {k: v for k, v in c["extra"].items() if v is not None}
    return chunks


def item(kind, ref, start, book: Book, **kw) -> dict:
    d = {"kind": kind, "ref": ref, "chapter": None, "section": None, "title": None, "method": None, "group_name": None,
         "start_page": start, "end_page": None, "printed_page": book.printed(start), "snippet": None, "data_files": [], "suspect": False, "extra": {}}
    d.update(kw)
    return d


def build_items(book: Book, streams: dict, exhibits: list[dict], terms: list[dict]) -> list[dict]:
    items = []
    for ch, c in book.chapters.items():
        items.append(item("chapter", str(ch), c["start"], book, chapter=ch, title=c["title"],
                          extra={"part": c["part"], "last_pdf_page": c["end"], "last_printed_page": book.printed(c["end"])}))
    for e in book.contents:
        if e["page"] is None:
            continue
        pdf = contents_pdf_page(book, e)
        if pdf is None:
            book.notes.append(f"section {e['ref']} '{e['title']}': Contents page '{e['page']}' cannot be mapped to a pdf page "
                              "(roman page without source.front_matter_offset?): no section item")
            continue
        ok = e.get("body_page") is not None and abs(e["body_page"] - pdf) <= 1
        if e.get("body_page") and not ok:
            book.notes.append(f"section {e['ref']} '{e['title']}': Contents says p. {e['page']} (pdf {pdf}), heading found on pdf {e['body_page']}")
        if not e.get("body_page"):
            book.notes.append(f"section {e['ref']} '{e['title']}': no matching heading found in the body (Contents p. {e['page']})")
        start = e["body_page"] if e.get("body_page") else pdf
        parent = e["ref"].rsplit(".", 1)[0] if e["lvl"] == 2 else None
        items.append(item("section", e["ref"], start, book, chapter=e["ch"] or None, section=e["ref"], title=e["title"],
                          extra={"synthetic_ref": True, "level": e["lvl"], "parent": parent, "heading_confirmed": bool(e.get("body_page")),
                                 "note": "The book does not number its sections; this number is its position in the printed Contents."}))
    for e in exhibits:
        ch = e["zone"][1] if e["zone"][0] == "ch" else None
        snip = common.one_line(e["content"])[:200] or None
        x = {"layout": e["layout"], "printed_ref": e["printed_ref"]}
        if e["rotated"]:
            x["rotated"] = True
        if e["raster"]:
            x["raster"] = True
        if e["read_image"]:
            x["read_image"] = True
        pages = sorted(set(e["pages"]))
        items.append(item(caption_item_kind(e["kind"]), e["ref"], pages[0], book, chapter=ch, section=e.get("section_ref"),
                          title=e["title"] or None, end_page=pages[-1] if pages[-1] != pages[0] else None, snippet=snip, extra=x))
    BM = C.bookmarks
    sep = BM["title_separator"]
    for lvl, title, pg in book.doc.get_toc():
        t = clean(title).strip()
        if lvl != 1 or any(t.startswith(p) for p in BM["skip_prefixes"]) or t in BM["skip_titles"]:
            continue
        if BM["skip_regex"] and re.match(BM["skip_regex"], t):
            continue                                       # chapter bookmarks: chapters come from the opener lines
        ref = t.split(sep)[0] if sep else t
        if ref == "Index":
            a, b = book.src.get("index_pdf_pages") or (pg, pg)
            items.append(item("index", "Index", a, book, title="Index", end_page=b))
        else:
            items.append(item("appendix", ref, pg, book, title=t.replace(sep, ", ") if sep else t))
    for ch, c in book.chapters.items():
        for pg in range(c["start"], c["end"] + 1):
            for r in book.rows[pg]:
                if r.cls == "h1" and r.size > C.size["chapter_appendix_min"]:
                    items.append(item("appendix", r.text(), pg, book, chapter=ch, title=r.text()))
    # key terms: italic, 1-5 words, and present in the book's Index
    seen = set()
    dropped = Counter()
    for t in terms:
        term = t["term"].strip(" .,;:()“”\"")
        nk = norm_term(term)
        if not (1 <= len(term.split()) <= 5) or len(nk) < 3:
            dropped["length"] += 1
            continue
        if nk not in book.index_terms:
            dropped["not in Index"] += 1
            continue
        if nk in seen:
            dropped["repeat"] += 1
            continue
        seen.add(nk)
        b = t["block"]
        sent = next((s for s in sentences(b["text"]) if term in s), b["text"])
        zone = book.zone_of.get(t["page"])
        items.append(item("keyword", term.lower() if not term.isupper() else term, t["page"], book,
                          chapter=zone[1] if zone and zone[0] == "ch" else None, section=b.get("section_ref"), title=term,
                          snippet=common.one_line(sent)[:300], extra={"index_pages": book.index_terms[nk] or None}))
    book.kw_dropped = dict(dropped)
    # unique (kind, ref)
    seen2 = set()
    out = []
    for it in items:
        k = (it["kind"], it["ref"])
        if k in seen2:
            book.notes.append(f"duplicate item dropped: {k}")
            continue
        seen2.add(k)
        out.append(it)
    # known typos: flag, never fix
    for typo in book.m.get("known_typos", []):
        for it in out:
            if it["kind"] == typo["kind"] and it["ref"] == typo["ref"]:
                it["suspect"] = True
                it["extra"]["suspect_note"] = typo["note"]
    return out


def build_pages(book: Book, streams: dict) -> list[dict]:
    first_path: dict[int, tuple] = {}
    for zone, S in streams.items():
        for b in S.items:
            if "path" in b:
                for pg in ([b["page"]] if "pages" not in b else b["pages"]):
                    first_path.setdefault(pg, (b["path"], b.get("section_ref")))
    min_pg = int(C.bookmarks["header_min_page"])
    toc = sorted((p, clean(t)) for lvl, t, p in book.doc.get_toc() if lvl == 1 and p > min_pg)
    rows = []
    bid = book.m["id"]
    last = None
    for pg in range(1, book.n + 1):
        zone = book.zone_of.get(pg)
        fp = first_path.get(pg)
        if fp:
            last = fp
        elif zone is None:
            last = None
        if zone and (fp or last):
            path, sec = fp or last
            header = " · ".join([("Chapter " + path[0][3:]) if path[0].startswith("Ch ") else path[0]] + path[1:2])
        else:
            sec = None
            header = next((t for p, t in reversed(toc) if p <= pg), "") if book.rows[pg] else ""
        body = "\n".join(r.text("prose") for r in book.rows[pg])
        rows.append({"pdf_page": pg, "printed_page": book.printed(pg), "chapter": zone[1] if zone and zone[0] == "ch" else None,
                     "section": sec, "header": header[:200], "body_text": body,
                     "image_path": f"{bid}/pages/p{pg:04d}.png", "thumb_path": f"{bid}/thumbs/p{pg:04d}.jpg"})
    return rows


def render_images(book: Book, out: Path) -> dict:
    from PIL import Image
    dpi, tdpi = C.render_dpi, C.thumb_dpi
    (out / "pages").mkdir(parents=True, exist_ok=True)
    (out / "thumbs").mkdir(parents=True, exist_ok=True)
    doc = fitz.open(book.doc.name)
    sizes, thumbs = [], []
    for pg in range(1, book.n + 1):
        page = doc[pg - 1]
        if pg in book.rotated:
            page.set_rotation(90)                 # text direction (0,-1): a quarter turn clockwise sets it upright
        pix = page.get_pixmap(dpi=dpi, alpha=False)
        im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        q = im.quantize(colors=256, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
        buf = io.BytesIO()
        q.save(buf, "PNG", optimize=True)
        (out / "pages" / f"p{pg:04d}.png").write_bytes(buf.getvalue())
        sizes.append(len(buf.getvalue()))
        tp = page.get_pixmap(dpi=tdpi, alpha=False)
        tb = tp.tobytes("jpeg", jpg_quality=70)
        (out / "thumbs" / f"p{pg:04d}.jpg").write_bytes(tb)
        thumbs.append(len(tb))
        if pg % 100 == 0:
            print(f"  images {pg}/{book.n}", flush=True)
    return {"n": len(sizes), "dpi": dpi, "total_mb": round(sum(sizes) / 1e6, 1), "avg_kb": round(sum(sizes) / len(sizes) / 1e3),
            "max_kb": round(max(sizes) / 1e3), "thumb_total_mb": round(sum(thumbs) / 1e6, 1), "rotated_upright": len(book.rotated)}


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def warn_config() -> None:
    if not C.body or not C.display:
        print("WARNING: layout.fonts.body / layout.fonts.display are not set in the manifest; nearly every row will be "
              "classed 'ex'. Run `debug --pages ...` to read the font names, then set them (see MANIFEST.md).", flush=True)


def cmd_build(pdf_file: Path, manifest: dict, out: Path, images: bool) -> None:
    warn_config()
    book = Book(manifest, pdf_file)
    print(f"{book.n} pages, {len(book.chapters)} chapters, {len(book.rotated)} sideways pages, {len(book.contents)} Contents entries, "
          f"{len(book.index_terms)} Index terms", flush=True)
    if not book.chapters:
        print("WARNING: no chapter openers found: check patterns.chapter_opener and layout.sizes.chapter_opener_min", flush=True)
    streams, exhibits, terms = build_stream(book)
    assign_headings(book, streams)
    chunks = build_chunks(book, streams, exhibits)
    items = build_items(book, streams, exhibits, terms)
    pages = build_pages(book, streams)
    stats = {
        "pages": len(pages), "items": len(items), "chunks": len(chunks),
        "folio_check": book.check_folios(),
        "chapters": {str(k): v for k, v in book.chapters.items()},
        "rotated_pages": sorted(book.rotated),
        "items_by_kind": dict(Counter(i["kind"] for i in items)),
        "chunks_by_kind": dict(Counter(c["kind"] for c in chunks)),
        "captions_by_chapter": dict(Counter(f"{e['zone'][1]}:{caption_item_kind(e['kind'])}" for e in exhibits)),
        "caption_layouts": dict(Counter(e["layout"] for e in exhibits)),
        "captions_own_chunk": sum(1 for e in exhibits if e.get("own_chunk")),
        "headings_in_body": dict(Counter(b["type"] for S in streams.values() for b in S.items if b["type"].startswith("h"))),
        "runin_heads": sum(1 for S in streams.values() for b in S.items if b.get("runin_head")),
        "contents_unmatched": [e["ref"] + " " + e["title"] for e in book.contents if not e["used"]],
        "footnotes": {str(z[1]): len(S.foot) for z, S in streams.items()},
        "italic_runs": len(terms), "keyword_dropped": book.kw_dropped,
        "notes": book.notes,
    }
    if images:
        print("rendering page images ...", flush=True)
        stats["image_stats"] = render_images(book, out)
    for name, data in (("pages.json", pages), ("items.json", items), ("chunks.json", chunks), ("stats.json", stats)):
        (out / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    ex_dump = [{k: e.get(k) for k in ("kind", "ref", "title", "pages", "layout", "raster", "rotated", "words", "own_chunk", "refs")} for e in exhibits]
    (out / "captions.json").write_text(json.dumps(ex_dump, ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"built: {len(pages)} pages, {len(items)} items, {len(chunks)} chunks -> {out}")
    for k in ("items_by_kind", "chunks_by_kind", "captions_by_chapter", "caption_layouts", "headings_in_body", "keyword_dropped", "footnotes"):
        print(f"  {k}: {stats[k]}")
    print("  folios:", stats["folio_check"]["agree"], "agree,", len(stats["folio_check"]["disagree"]), "disagree", stats["folio_check"]["disagree"][:8])
    print("  contents entries with no heading matched:", len(stats["contents_unmatched"]))
    if not images:
        print("  --no-images: page images not rendered (upload needs a build with images)")
    for n in book.notes[:60]:
        print("  note:", n)


def cmd_debug(pdf_file: Path, manifest: dict, pages: list[int]) -> None:
    warn_config()
    book = Book(manifest, pdf_file)
    if not pages:
        sys.exit("debug needs --pages, e.g. --pages 12,40")
    for pg in pages:
        if not 1 <= pg <= book.n:
            print(f"===== pdf {pg}: out of range (1-{book.n})")
            continue
        classify_page(book, pg)
        print(f"===== pdf {pg} (printed {book.printed(pg)}) rotated={pg in book.rotated} boxes={len(book.boxes[pg])} zone={book.zone_of.get(pg)}")
        for r in book.rows[pg]:
            c = r.cells[0]
            print(f"{r.cls:8s} y{r.y0:6.1f} x{r.x0:6.1f}-{r.x1:6.1f} {c.font[:22]:22s} {c.size:4.1f} n{len(r.cells)} | {r.text('prose')[:110]}")


def main() -> None:
    global C
    ap = argparse.ArgumentParser(
        description="Book ingest for PDFs with a clean text layer: lookup layer (pages, items) + content layer (passages).",
        epilog="Config: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, TEXTBOOK_BUCKET, TB_EMBED_SECRET from the environment or ingest/.env. "
               "Manifest fields: see MANIFEST.md.")
    ap.add_argument("--manifest", required=True, help="path to the book's manifest.json")
    ap.add_argument("cmd", choices=["build", "debug", "embed-local", "retrieval-test", "upload", "verify"],
                    help="build: parse (+ images); debug: print classified rows; embed-local / retrieval-test: local dry run; "
                         "upload / verify: Supabase")
    ap.add_argument("--pdf", help="override the manifest's pdf path")
    ap.add_argument("--out", help="output folder (default: ingest/out/<book_id>)")
    ap.add_argument("--no-images", action="store_true", help="build: skip rendering page images and thumbs")
    ap.add_argument("--pages", default="", help="debug: comma list of pdf pages, e.g. 12,40")
    args = ap.parse_args()
    mp, manifest = common.load_manifest(args.manifest)
    C = Cfg(manifest)
    pdf_file = common.pdf_path(mp, manifest, args.pdf) if args.cmd in ("build", "debug") else None
    out = common.out_dir(manifest, args.out)
    if pdf_file is not None:
        if args.cmd == "build":
            cmd_build(pdf_file, manifest, out, not args.no_images)
        else:
            cmd_debug(pdf_file, manifest, [int(x) for x in args.pages.split(",") if x.strip()])
    elif args.cmd == "embed-local":
        common.cmd_embed_local(manifest, out)
    elif args.cmd == "retrieval-test":
        common.cmd_retrieval_test(manifest, out)
    elif args.cmd == "upload":
        common.cmd_upload(manifest, out)
    elif args.cmd == "verify":
        common.cmd_verify(manifest)


if __name__ == "__main__":
    main()
