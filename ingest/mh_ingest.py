#!/usr/bin/env python3
"""
Ingest a captured McGraw-Hill eBook into Excerpta.

The source is NOT a PDF. It is a capture of McGraw-Hill's reflowable EPUB reader
made by mh_capture.py (`sections` mode): one .html/.txt/.png per reader
*section*, plus sections.json (page markers with their y position in each PNG)
and a figures .jsonl with the publisher's Text Alternatives. This script turns
that into the same rows the PDF ingesters build:

  lookup layer   tb_pages (one row per page *image tile*) + tb_items
  content layer  tb_chunks (passages of clean text with embeddings)

Usage (M = path to the book's manifest.json, which sits in the book folder next
to captures/ and sections.json):

  python mh_ingest.py --manifest M figures             # write the Text Alternatives file (figures_jsonl)
  python mh_ingest.py --manifest M build --no-images   # parse + plan: check the summary first
  python mh_ingest.py --manifest M build               # parse + cut page images + items + chunks -> out/<book>/
  python mh_ingest.py --manifest M embed-local         # gte-small on this machine (dry-run retrieval test only)
  python mh_ingest.py --manifest M retrieval-test      # manifest retrieval_questions vs local vectors
  python mh_ingest.py --manifest M upload              # books, pages, items, images, chunks (+ embeddings via tb-embed)
  python mh_ingest.py --manifest M verify              # row counts from Supabase

Page model (differs from the PDF books):
  * pdf_page is one sequential integer in reading order. Each row is one image
    tile cut from a section screenshot at the publisher's page markers. A printed
    page that renders taller than MAX_TILE_CSS is split at white space into
    several tiles, so several rows can share one printed_page. There is no
    constant folio offset; build writes the full printed -> pdf map into the
    manifest (page_model).
  * Some sections stack all their page markers at the top (Problems, Index).
    Their tiles get evenly spread printed-page labels, listed as approximate.

The section, box and item rules below were tuned on one McGraw-Hill title. Other
McGraw-Hill titles share the reader markup, but expect a dry run and some tuning.

Config: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, TEXTBOOK_BUCKET from the
environment or ingest/.env (see .env.example). Margin OCR for Problems sections
uses the `tesseract` command if it is installed (optional).
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from bs4 import BeautifulSoup, NavigableString, Tag

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

MAX_TILE_CSS = 2200          # tallest page image, in CSS px (section layout is ~1200 CSS px wide)
STACK_GAP_CSS = 150          # markers closer than this are a stacked group
OUT_SCALE = 2 / 3            # captured at device scale 2 -> stored at 1600 px for a 1200 CSS px column
THUMB_W = 300
CHUNK_TARGET = 450           # words; a chunk is flushed before it would pass this
CHUNK_MIN = 150
OWN_CHUNK_MIN = 80           # a box smaller than this stays inside the surrounding prose

ROMAN_VALS = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100}


def roman_to_int(s: str) -> int:
    tot = 0
    for a, b in zip(s, s[1:] + " "):
        v = ROMAN_VALS[a]
        tot += -v if b in ROMAN_VALS and ROMAN_VALS[b] > v else v
    return tot


def int_to_roman(n: int) -> str:
    out = ""
    for v, r in ((100, "c"), (90, "xc"), (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while n >= v:
            out += r
            n -= v
    return out


ODD_SPACES = re.compile("[" + "".join(chr(c) for c in [0xA0, 0x202F, 0x3000, 0xFFFD] + list(range(0x2000, 0x200C))) + "]")


def norm_ws(s: str) -> str:
    return re.sub(r"[ \t]+", " ", re.sub(r"\s*\n\s*", "\n", ODD_SPACES.sub(" ", s))).strip()


def one_line(s: str) -> str:
    return re.sub(r"\s+", " ", ODD_SPACES.sub(" ", s)).strip()


def words(s: str) -> int:
    return len(s.split())


# --------------------------------------------------------------------------- #
# HTML -> blocks
# --------------------------------------------------------------------------- #
def mathml_text(el) -> str:
    """Readable one-line text for a <math> element (fractions as (a) / (b), powers as a^b)."""
    def kids(e):
        return [c for c in e.children if isinstance(c, Tag)]

    def wrap(s: str) -> str:
        return s if re.fullmatch(r"[\w.$%,]+", s) else f"({s})"

    def go(e) -> str:
        if isinstance(e, NavigableString):
            return str(e)
        name = e.name.split(":")[-1]
        k = kids(e)
        if name == "mfrac" and len(k) == 2:
            return f"{wrap(go(k[0]).strip())} / {wrap(go(k[1]).strip())}"
        if name == "msup" and len(k) == 2:
            return f"{go(k[0]).strip()}^{wrap(go(k[1]).strip())}"
        if name == "msub" and len(k) == 2:
            return f"{go(k[0]).strip()}_{wrap(go(k[1]).strip())}"
        if name == "msubsup" and len(k) == 3:
            return f"{go(k[0]).strip()}_{wrap(go(k[1]).strip())}^{wrap(go(k[2]).strip())}"
        if name == "msqrt":
            return f"sqrt({' '.join(go(c).strip() for c in k)})"
        if name == "mroot" and len(k) == 2:
            return f"root[{go(k[1]).strip()}]({go(k[0]).strip()})"
        if name == "mfenced":
            op, cl = e.get("open", "("), e.get("close", ")")
            return f"{op}{', '.join(go(c).strip() for c in k)}{cl}"
        if name in ("munderover", "munder", "mover") and k:
            base = go(k[0]).strip()
            rest = [go(c).strip() for c in k[1:] if go(c).strip()]
            return base + ("[" + "; ".join(rest) + "]" if rest else "")
        if name == "mtable":
            return " ; ".join(x for x in (go(c).strip() for c in k) if x)
        if not k:
            return e.get_text()
        return " ".join(x for x in (go(c).strip() for c in e.children) if x)

    return one_line(go(el)).replace("( ", "(").replace(" )", ")")


ICON_CLASSES = {"icon", "small-icon", "medium-icon", "longdesc-icon", "inline"}
BLOCKY = ["p", "h1", "h2", "h3", "h4", "h5", "h6", "table", "li", "figure", "section", "aside", "ol", "ul", "div", "header", "figcaption"]
TEXT_TAGS = {"p", "h1", "h2", "h3", "h4", "h5", "h6"}
CTX_CLASSES = [  # (css class, ctx type) -- first match wins
    ("example", "example"), ("time-out", "time_out"), ("finance", "finance_at_work"), ("math-coach", "math_coach"),
    ("calculator", "calculator"), ("spreadsheettip", "spreadsheet_tip"), ("want-konw", "want_to_know"),
    ("viewpoints", "viewpoints"), ("learning-goals", "learning_goals"), ("bgorg", "box_other"),
]


class Block:
    __slots__ = ("text", "tag", "level", "hidden", "weight", "off", "ctx", "is_table", "el")

    def __init__(self, text, tag, ctx, hidden=False, weight=None, level=0, is_table=False, el=None):
        self.text, self.tag, self.ctx, self.hidden, self.level, self.is_table, self.el = text, tag, tuple(ctx), hidden, level, is_table, el
        self.weight = 0 if hidden else (weight if weight is not None else len(text) + 40)
        self.off = 0


class Section:
    def __init__(self, n: int, meta: dict):
        self.n, self.meta = n, meta
        self.blocks: list[Block] = []
        self.markers: list[dict] = []       # {id, bi (block index it precedes), hidden}
        self.ranges: dict[int, list[int]] = {}   # id(el) -> [first block, last block]
        self.soup = None


def table_md(tb: Tag) -> tuple[str, int]:
    rows = []
    for tr in tb.find_all("tr"):
        if tr.find_parent("table") is not tb:
            continue
        cells = []
        for c in tr.find_all(["td", "th"], recursive=False):
            t = one_line(c.get_text(" ")).replace("|", "/")
            cells.append(t)
            for _ in range(int(c.get("colspan", 1) or 1) - 1):
                cells.append("")
        if any(cells):
            rows.append(cells)
    if not rows:
        return "", 0
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    # drop columns that are empty in every row (spacer columns)
    keep = [j for j in range(width) if any(r[j] for r in rows)]
    rows = [[r[j] for j in keep] for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * len(rows[0])]
    out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(out), len(rows)


def parse_section(n: int, meta: dict, cap: Path, fig_alt: dict[str, dict]) -> Section:
    sec = Section(n, meta)
    soup = BeautifulSoup((cap / f"s{n:04d}.html").read_text(encoding="utf-8"), "lxml")
    sec.soup = soup
    body = soup.body
    has_toggle = bool(body.select_one(".cssshdiv"))
    for el in body.select("script, style, svg, .MathJax_Preview, input, label.cssshbutton, .hiddentext, noscript"):
        el.decompose()
    if has_toggle:
        for el in body.select("section.print"):      # print-only duplicate of the toggled answer
            el.decompose()
    # equations: MathJax leaves the source <math> inside an assistive span
    for mj in body.select(".MathJax_SVG_Display, .MathJax_SVG"):
        if mj.parent is None:
            continue
        m = mj.find("math")
        mj.replace_with(NavigableString(" " + (mathml_text(m) if m else "") + " "))
    for m in body.find_all("math"):
        m.replace_with(NavigableString(" " + mathml_text(m) + " "))
    for br in body.find_all("br"):
        br.replace_with(NavigableString("\n"))
    for s in body.find_all("sup"):
        t = s.get_text().strip()
        if t and len(t) <= 12 and not s.find("a"):
            s.replace_with(NavigableString("^" + (t if re.fullmatch(r"[\w.]+", t) else f"({t})")))
    for im in body.find_all("img"):
        m = re.search(r"/(\d+)_icon\.", im.get("src", ""))
        host = im.find_parent("p")
        if m and host is not None:
            host["data-st-num"] = m.group(1)
    for rn in body.select(".round-number"):
        host = rn.find_parent("p")
        if host is not None and one_line(rn.get_text()).isdigit():
            host["data-st-num"] = one_line(rn.get_text())
    for im in body.find_all("img"):
        alt = one_line(im.get("alt") or "").replace(" large image navigator opens in a modal", "").replace("large image navigator opens in a modal", "")
        if not alt or (set(im.get("class", [])) & ICON_CLASSES):
            im.decompose()
        else:
            im.replace_with(NavigableString(f" [Image: {alt}] "))

    blocks, ranges = sec.blocks, sec.ranges

    def is_marker(t) -> bool:
        return isinstance(t, Tag) and t.name == "span" and "page-number" in t.get("class", [])

    def pull_markers(el: Tag, hidden: bool) -> None:
        for mk in ([el] if is_marker(el) else el.find_all(is_marker)):
            sec.markers.append({"id": mk.get("id", ""), "bi": len(blocks), "hidden": hidden, "label": one_line(mk.get_text())})
            mk.extract() if mk is not el else None

    def emit(text: str, tag: str, ctx, hidden, el=None, **kw) -> None:
        text = norm_ws(text) if tag == "equation" else one_line(text)
        if not text or text.startswith("For interactive versions of this example"):
            return
        blocks.append(Block(text, tag, ctx, hidden=hidden, el=el, **kw))

    def list_prefix(li: Tag) -> str:
        par = li.parent
        if par is None or par.name not in ("ol", "ul"):
            return ""
        cls = set(par.get("class", []))
        if par.name == "ul":
            return "" if cls & {"list-style-none", "list-no-style"} else "- "
        if cls & {"list-step", "list-style-none", "list-no-style"}:
            return ""
        idx = sum(1 for s in li.previous_siblings if isinstance(s, Tag) and s.name == "li") + 1 + int(par.get("start", 1) or 1) - 1
        if "lower-alpha-list" in cls:
            return f"{chr(96 + idx)}. " if idx <= 26 else f"{idx}. "
        if "decimal-paranthesis" in cls:
            return f"({idx}) "
        return f"{idx}. "

    def walk(el: Tag, ctx: tuple, hidden: bool, prefix: str = "") -> None:
        first = len(blocks)
        buf: list[str] = []

        def flush():
            nonlocal prefix
            if buf:
                t = "".join(buf)
                buf.clear()
                if t.strip():
                    emit(prefix + t, "text", ctx, hidden)
                    prefix = ""

        for ch in list(el.children):
            if isinstance(ch, NavigableString):
                buf.append(str(ch))
                continue
            if not isinstance(ch, Tag):
                continue
            if is_marker(ch):
                flush()
                pull_markers(ch, hidden)
                ch.extract()
                continue
            cls = set(ch.get("class", []))
            hid = hidden or "cssshdiv" in cls
            if ch.name == "table":
                flush()
                pull_markers(ch, hid)
                b0 = len(blocks)
                cap_el = ch.find("caption")
                cap_t = one_line(cap_el.get_text(" ")) if cap_el else ""
                if cls & {"equation-table", "equation-table1", "mhhe--layout_table_non_data"}:
                    lines = [one_line(tr.get_text(" ")) for tr in ch.find_all("tr")]
                    emit((prefix + "\n".join(l for l in lines if l)), "equation", ctx, hid, el=ch)
                else:
                    md, nrows = table_md(ch)
                    if cap_t:
                        emit(prefix + cap_t, "caption", ctx, hid, el=ch)
                    if md:
                        blocks.append(Block(md, "table", ctx, hidden=hid, weight=len(md) // 2 + 45 * nrows + 80, is_table=True, el=ch))
                prefix = ""
                if len(blocks) > b0:
                    ranges[id(ch)] = [b0, len(blocks) - 1]
                continue
            blocky_inside = ch.find(BLOCKY) is not None
            if ch.name in BLOCKY and (blocky_inside or ch.name in ("ol", "ul", "section", "aside", "figure")):
                flush()
                c2 = ctx
                ctype = None
                if ch.name in ("section", "aside"):
                    ctype = next((t for c, t in CTX_CLASSES if c in cls), None)
                elif ch.name == "figure" and not any(t == "figure" for t, _ in ctx):
                    ctype = "figure"
                elif ch.name in ("ol", "ul") and not any(t == "list" for t, _ in ctx):
                    ctype = "list"
                elif ch.name == "li" and ctx and ctx[-1][0] == "list":
                    ctype = "li"
                if ctype:
                    c2 = ctx + ((ctype, id(ch)),)
                pfx = list_prefix(ch) if ch.name == "li" else ""
                walk(ch, c2, hid, prefix=pfx)
                alt = fig_alt.get(ch.get("id", ""))
                if alt and ch.name == "figure":
                    emit(f"[Text alternative, {alt['figure_ref']}: {alt['description']}]", "alt", c2, hid, weight=0)
                    if id(ch) in ranges:
                        ranges[id(ch)][1] = len(blocks) - 1
                    else:
                        ranges[id(ch)] = [len(blocks) - 1, len(blocks) - 1]
                continue
            if ch.name in BLOCKY or ch.name in ("caption", "blockquote", "dd", "dt"):
                flush()
                pull_markers(ch, hid)
                t = ch.get_text()
                b0 = len(blocks)
                pfx = list_prefix(ch) if ch.name == "li" else ""
                lvl = int(ch.name[1]) if re.fullmatch(r"h[1-6]", ch.name) else 0
                if "[Image:" in t and not hid and len(t) < 400:
                    emit(prefix + pfx + t, "image", ctx, hid, el=ch, weight=900)
                else:
                    emit(prefix + pfx + t, ch.name if (lvl or ch.name == "li") else "text", ctx, hid, el=ch, level=lvl)
                if len(blocks) > b0:
                    prefix = ""
                    ranges[id(ch)] = [b0, len(blocks) - 1]
                alt = fig_alt.get(ch.get("id", ""))
                if alt:
                    emit(f"[Text alternative, {alt['figure_ref']}: {alt['description']}]", "alt", ctx, hid, weight=0)
                continue
            # inline element
            pull_markers(ch, hidden)
            buf.append(ch.get_text())
        flush()
        if len(blocks) > first:
            ranges[id(el)] = [first, len(blocks) - 1]

    walk(body, (), False)
    off = 0
    for b in blocks:
        b.off = off
        off += b.weight
    sec.total = off
    return sec


# --------------------------------------------------------------------------- #
# book structure
# --------------------------------------------------------------------------- #
def classify_title(title: str) -> str:
    t = title.lower()
    if re.match(r"^\d+\.\d+", t):
        return "content"
    for pat, k in (("introduction", "intro"), ("viewpoints revisited", "viewpoints_revisited"), ("summary of learning", "summary"),
                   ("chapter equation", "equations"), ("chapter spreadsheet", "spreadsheet_functions"), ("key term", "key_terms"),
                   ("self-test", "self_test"), ("questions", "questions"), ("problems", "problems"), ("technology in fina", "technology"),
                   ("integrated mini", "mini_case"), ("answers to time out", "timeout_answers"), ("appendix", "appendix"), ("index", "index")):
        if pat in t:
            return k
    return "other"


SEC_LABEL = {"viewpoints_revisited": "Viewpoints Revisited", "summary": "Summary of Learning Goals", "equations": "Chapter Equations",
             "spreadsheet_functions": "Chapter Spreadsheet Functions", "key_terms": "Key Terms", "self_test": "Self-Test Problems with Solutions",
             "questions": "Questions", "problems": "Problems", "technology": "Technology in Finance", "mini_case": "Integrated Mini-Case",
             "timeout_answers": "Answers to Time Out", "intro": "Introduction"}
SEC_CHUNK_KIND = {"summary": "summary", "equations": "summary", "spreadsheet_functions": "summary", "key_terms": "key_terms",
                  "self_test": "problem", "questions": "question", "problems": "problem", "mini_case": "problem",
                  "technology": "box", "viewpoints_revisited": "box", "timeout_answers": "box"}


def clean_title(t: str) -> str:
    return one_line(t)


class Book:
    """Everything parsed from the capture, before any image work."""

    def __init__(self, manifest: dict, book_dir: Path):
        self.m = manifest
        self.dir = book_dir
        self.cap = book_dir / "captures"
        src = manifest["source"]
        self.first, self.last, self.index_sec = src["first_section"], src["last_page_section"], src.get("index_section")
        self.meta = json.loads((book_dir / "sections.json").read_text(encoding="utf-8"))["sections"]
        self.figs = [json.loads(l) for l in (book_dir / src["figures_jsonl"]).read_text(encoding="utf-8").splitlines() if l.strip()]
        self.fig_alt = {f["source_anchor"]: f for f in self.figs if f.get("source_anchor")}
        self.secs: dict[int, Section] = {}
        self.info: dict[int, dict] = {}      # per section: chapter, sec_kind, section_ref, title, ch_title
        self.chapters: dict[int, dict] = {}

    def parse(self) -> None:
        ch = None
        part = None
        for n in range(self.first, self.last + 1):
            meta = self.meta[str(n)]
            sec = parse_section(n, meta, self.cap, self.fig_alt)
            self.secs[n] = sec
            title = clean_title(meta.get("title") or "")
            tm = re.match(r"^(\d+\.\d+)\s*" + chr(0x2022) + r"?\s*(.*)$", title)     # "2.2 (bullet) Income Statement"
            if tm:
                title = f"{tm.group(1)} {tm.group(2)}"
            body = sec.soup.body
            xh = meta.get("xhtml", "")
            unit = body.select_one(".unit_number, section.unit_info h1")
            if unit:
                part = one_line(unit.get_text(" "))
            num = body.select_one(".mhhe-chapter_opener-chapter_number")
            if num and one_line(num.get_text()).isdigit():
                ch = int(one_line(num.get_text()))
                ct = body.select_one(".mhhe-chapter_opener-chapter_title")
                self.chapters[ch] = {"title": one_line(ct.get_text(" ")) if ct else title, "first_section": n, "part": part}
            if "/fm/" in xh or n < self.m["source"]["first_chapter_section"]:
                kind, chap = "front", None
            elif "appendix_a" in xh:
                kind, chap, ch = "appendix", None, None
            elif "/index/" in xh:
                kind, chap, ch = "index", None, None
            else:
                kind, chap = classify_title(title), ch
            if chap != getattr(self, "_app_ch", None):
                self._app, self._app_ch, self._app_title = None, chap, None
            if kind == "appendix" and chap is not None:
                h1 = body.select_one("h1")
                am = re.search(r"appendix\s+(\d+[A-Z])\s*(.*)", one_line(h1.get_text(" ")) if h1 else title, re.I)
                self._app = am.group(1).upper() if am else f"{chap}A"
                self._app_title = one_line(am.group(2)) if am else title
            m = re.match(r"^(\d+\.\d+)\s*(.*)$", title)
            self.info[n] = {"appendix_ref": self._app if chap is not None else None, "appendix_title": self._app_title if chap is not None else None,
                            "chapter": chap, "sec_kind": kind, "section_ref": m.group(1) if (m and kind == "content") else None,
                            "title": (m.group(2) if (m and kind == "content") else title), "raw_title": title}
            if "combined chapter" in title.lower():
                self.info[n]["sec_kind"] = "combined_problems"


# --------------------------------------------------------------------------- #
# page markers -> tiles
# --------------------------------------------------------------------------- #
def marker_page(label: str):
    """'Page xiv' / '51' / '356 through 357' -> ('xiv'|51, end|None)."""
    t = label.lower().replace("page", " ").replace("-", " through ")
    parts = [p for p in re.split(r"\s+through\s+|\s+", t.strip()) if p]
    def conv(p):
        if p.isdigit():
            return int(p)
        if re.fullmatch(r"[ivxlc]+", p):
            return p
        return None
    vals = [conv(p) for p in parts if conv(p) is not None]
    if not vals:
        return None, None
    return vals[0], (vals[-1] if len(vals) > 1 else None)


def build_marker_table(book: Book) -> dict[int, list[dict]]:
    """Visible, in-sequence page markers per section, in y order. Hidden / stray ones are reported, not used."""
    allm = []
    book.marker_notes = []
    for n in range(book.first, book.last + 1):
        meta = book.meta[str(n)]
        H = meta["css_height"]
        dom = book.secs[n].markers
        used = set()
        for jm in sorted(meta.get("markers", []), key=lambda m: m["y"]):
            hidden = False
            for i, dm in enumerate(dom):          # same id, first unused, to carry the DOM position / hidden flag
                if i not in used and dm["id"] == jm["id"]:
                    used.add(i)
                    hidden = dm["hidden"]
                    jm = {**jm, "bi": dm["bi"]}
                    break
            p, pe = marker_page(jm.get("text") or jm.get("page") or "")
            if p is None:
                continue
            y = jm["y"]
            if n == book.index_sec:
                continue
            if hidden or y > H or y <= 0:
                book.marker_notes.append(f"s{n:04d}: marker '{jm['text']}' is not rendered (hidden answer) - ignored")
                continue
            allm.append({"n": n, "y": y, "page": p, "end": pe, "bi": jm.get("bi", 0), "text": jm["text"]})
    # sequence filter: roman first, then arabic; accept p only if it advances and no later marker is lower
    def key(p):
        return roman_to_int(p) - 1000 if isinstance(p, str) else p
    suffix_min = [0] * (len(allm) + 1)
    suffix_min[len(allm)] = 10 ** 9
    for i in range(len(allm) - 1, -1, -1):
        suffix_min[i] = min(suffix_min[i + 1], key(allm[i]["page"]))
    cur = -10 ** 9
    per: dict[int, list[dict]] = defaultdict(list)
    for i, mk in enumerate(allm):
        k = key(mk["page"])
        if k == cur:
            if mk["end"] and per[mk["n"]] and per[mk["n"]][-1]["page"] == mk["page"]:
                per[mk["n"]][-1]["end"] = mk["end"]
            elif not mk["end"]:
                book.marker_notes.append(f"s{mk['n']:04d}: second marker for page {mk['page']} (publisher duplicate; the next page has no marker of its own)")
            continue
        if k < cur or k > suffix_min[i + 1]:
            book.marker_notes.append(f"s{mk['n']:04d}: stray marker '{mk['text']}' out of sequence (ignored)")
            continue
        cur = k
        per[mk["n"]].append(mk)
    return per


def plan_regions(book: Book, per: dict[int, list[dict]]) -> list[dict]:
    """Regions = stretches of one section between marker cuts, each with the printed pages it holds."""
    regions = []
    cur_page = None
    for n in range(book.first, book.last + 1):
        if n == book.index_sec:
            continue
        ms = per.get(n, [])
        groups: list[list[dict]] = []
        for mk in ms:
            if groups and mk["y"] - groups[-1][-1]["y"] < STACK_GAP_CSS:
                groups[-1].append(mk)
            else:
                groups.append([mk])
        cuts = []
        for gi, g in enumerate(groups):
            y = g[0]["y"]
            if gi == 0 and (y < 400 or (book.info[n]["sec_kind"] == "intro" and y < 1200)):
                y = 0          # the marker sits just under the section heading / chapter banner: keep it with its page
            pages = [x["page"] for x in g]
            last_end = g[-1].get("end")
            if last_end and isinstance(last_end, int) and isinstance(pages[-1], int):
                pages += list(range(pages[-1] + 1, last_end + 1))
            pages = list(dict.fromkeys(pages))
            cuts.append({"y": y, "pages": pages, "bi": g[0]["bi"], "marker_y": g[0]["y"]})
        if not cuts or cuts[0]["y"] > 0:
            regions.append({"n": n, "y0": 0, "pages": [cur_page], "carry": True})
        for c in cuts:
            regions.append({"n": n, "y0": c["y"], "pages": c["pages"], "carry": False, "bi": c["bi"], "marker_y": c["marker_y"]})
            cur_page = c["pages"][-1]
    # region ends
    for a, b in zip(regions, regions[1:] + [None]):
        a["y1"] = b["y0"] if (b and b["n"] == a["n"]) else None
    return regions


class Imager:
    """Lazy access to a section screenshot: quiet rows, content bottom, crops."""

    def __init__(self, path: Path):
        from PIL import Image
        import numpy as np
        Image.MAX_IMAGE_PIXELS = None
        self.im = Image.open(path).convert("RGB")
        g = np.asarray(self.im.convert("L"))
        g = g[:, : g.shape[1] - 48]              # ignore the scrollbar arrow at the far right
        self.row_min = g.min(axis=1)
        self.h = self.im.height
        ink = np.nonzero(self.row_min < 200)[0]
        self.bottom_px = int(ink[-1]) + 1 if len(ink) else 0

    def quiet_cut(self, y_px: int, window: int, lo: int, hi: int) -> int:
        """Nearest row to y_px (within +-window, inside (lo, hi)) that lies in a blank band; white preferred."""
        import numpy as np
        a, b = max(lo + 20, y_px - window), min(hi - 20, y_px + window)
        if b <= a:
            return y_px
        for thresh in (250, 236):
            q = self.row_min[a:b] >= thresh
            if not q.any():
                continue
            # centres of quiet bands at least 6 px tall
            idx = np.nonzero(q)[0]
            bands = np.split(idx, np.nonzero(np.diff(idx) > 1)[0] + 1)
            centres = [int(bd[len(bd) // 2]) + a for bd in bands if len(bd) >= 6]
            if centres:
                return min(centres, key=lambda c: abs(c - y_px))
        return y_px


def cut_tiles(book: Book, regions: list[dict], out: Path, write_images: bool) -> list[dict]:
    """Split regions into tiles, write PNG + thumb, return tile records in reading order."""
    from PIL import Image
    tiles: list[dict] = []
    pages_dir, thumbs_dir = out / "pages", out / "thumbs"
    pages_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    by_sec: dict[int, list[dict]] = defaultdict(list)
    for r in regions:
        by_sec[r["n"]].append(r)
    book.sec_bottom = {}
    src_bytes = 0
    for n in range(book.first, book.last + 1):
        if n == book.index_sec:
            continue
        png = book.cap / f"s{n:04d}.png"
        src_bytes += png.stat().st_size
        img = Imager(png)
        bottom_css = img.bottom_px / 2
        book.sec_bottom[n] = bottom_css
        for r in by_sec[n]:
            y0 = r["y0"]
            y1 = r["y1"] if r["y1"] is not None else bottom_css + 12
            y1 = min(y1, bottom_css + 12)
            if y1 - y0 < 24 or not (img.row_min[int(y0 * 2): int(y1 * 2)] < 200).any():
                r["tiles"] = []
                continue           # nothing printed in this stretch
            # snap the top cut (a page marker) into the blank band just above it
            top_px = 0 if y0 == 0 else img.quiet_cut(int(y0 * 2) - 6, 60, 0, img.h)
            end_px = int(y1 * 2)
            h_css = (end_px - top_px) / 2
            npages = len(r["pages"])
            k = max(1, math.ceil(h_css / MAX_TILE_CSS))
            if npages > 1:
                k = max(k, min(npages, max(1, round(h_css / 1300))))
            cuts_px = [top_px]
            for j in range(1, k):
                ideal = top_px + round(j * (end_px - top_px) / k)
                cuts_px.append(img.quiet_cut(ideal, 700, cuts_px[-1] + 400, end_px - 300))
            cuts_px.append(end_px)
            r["tiles"] = []
            for j in range(k):
                a, b = cuts_px[j], cuts_px[j + 1]
                if b - a < 40:
                    continue
                lo = min(npages - 1, j * npages // k)
                hi = npages if j == k - 1 else max(lo + 1, (j + 1) * npages // k)
                page = r["pages"][lo]
                t = {"pdf_page": len(tiles) + 1, "n": n, "y0": a / 2, "y1": b / 2,
                     "printed": (str(page) if page is not None else None),
                     "pages": [str(x) for x in r["pages"][lo:hi] if x is not None],
                     "approx": npages > 1, "carry": r["carry"], "split": k > 1}
                tiles.append(t)
                r["tiles"].append(t["pdf_page"])
                p = pages_dir / f"p{t['pdf_page']:04d}.png"
                if write_images:
                    crop = img.im.crop((0, a, img.im.width, min(b + 8, img.h)))
                    w = round(crop.width * OUT_SCALE)
                    hh = max(1, round(crop.height * OUT_SCALE))
                    small = crop.resize((w, hh), Image.LANCZOS)
                    small.quantize(colors=256, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE).save(p, optimize=True)
                    th = small.resize((THUMB_W, max(1, round(hh * THUMB_W / w))), Image.BILINEAR)
                    th.save(thumbs_dir / f"p{t['pdf_page']:04d}.jpg", quality=70)
        if n % 40 == 0:
            print(f"  tiles: section {n}/{book.last}, {len(tiles)} so far", flush=True)
    book.src_png_bytes = src_bytes
    return tiles


def index_tiles(book: Book, tiles: list[dict], out: Path, write_images: bool) -> None:
    """The Index has every page marker stacked at its top, so it is cut by height and labelled by estimate."""
    from PIL import Image
    n = book.index_sec
    if not n:
        return
    meta = book.meta[str(n)]
    pages = sorted({p for p in (marker_page(m["text"])[0] for m in meta["markers"]) if isinstance(p, int)})
    files = meta.get("png_files") or []
    plan = []          # (file, a_px, b_px, is_header)
    for fi, f in enumerate(files):
        img = Imager(book.cap / f)
        book.src_png_bytes += (book.cap / f).stat().st_size
        end = min(img.h, img.bottom_px + 24)
        k = max(1, math.ceil((end / 2) / (MAX_TILE_CSS - 300)))
        cuts = [0]
        for j in range(1, k):
            cuts.append(img.quiet_cut(round(j * end / k), 500, cuts[-1] + 400, end - 300))
        cuts.append(end)
        for j in range(k):
            plan.append((f, cuts[j], cuts[j + 1], fi == 0, img))
    body = [p for p in plan if not p[3]]
    total = sum(p[2] - p[1] for p in body)
    lines = [l for l in (book.cap / f"s{n:04d}.txt").read_text(encoding="utf-8").splitlines() if l.strip()]
    lines = [l for l in lines if not re.fullmatch(r"(Page\s+)?\d+(\s*(through|-)\s*(Page\s+)?\d+)?", l.strip())]
    acc = 0
    book.index_text = {}
    for f, a, b, is_head, img in plan:
        if is_head:
            page, frac0, frac1 = pages[0], 0, 0
        else:
            frac0, frac1 = acc / total, (acc + b - a) / total
            page = pages[min(len(pages) - 1, int((frac0 + frac1) / 2 * len(pages)))]
            acc += b - a
        t = {"pdf_page": len(tiles) + 1, "n": n, "y0": a / 2, "y1": b / 2, "printed": str(page), "approx": True,
             "carry": False, "split": True, "file": f,
             "pages": [str(pages[0])] if is_head else [str(x) for x in pages[min(len(pages) - 1, int(frac0 * len(pages))): max(int(frac0 * len(pages)) + 1, math.ceil(frac1 * len(pages)))]]}
        tiles.append(t)
        book.index_text[t["pdf_page"]] = "Index" if is_head else "\n".join(lines[int(frac0 * len(lines)): int(frac1 * len(lines))])
        if write_images:
            crop = img.im.crop((0, a, img.im.width, b))
            w, hh = round(crop.width * OUT_SCALE), max(1, round(crop.height * OUT_SCALE))
            small = crop.resize((w, hh), Image.LANCZOS)
            small.quantize(colors=256, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE).save(out / "pages" / f"p{t['pdf_page']:04d}.png", optimize=True)
            small.resize((THUMB_W, max(1, round(hh * THUMB_W / w))), Image.BILINEAR).save(out / "thumbs" / f"p{t['pdf_page']:04d}.jpg", quality=70)


# --------------------------------------------------------------------------- #
# positions: block offset -> y -> tile
# --------------------------------------------------------------------------- #
def ocr_margin_labels(png: Path, strip_px: int = 330) -> dict[str, float]:
    """Problem numbers ('2-15') printed in the left margin -> y in CSS px. Tesseract, sparse-text mode."""
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    im = Image.open(png)
    found: dict[str, float] = {}
    step = 6000
    with tempfile.TemporaryDirectory() as td:
        for y0 in range(0, im.height, step):
            sp = Path(td) / "strip.png"
            strip = im.crop((0, y0, strip_px, min(im.height, y0 + step + 80))).convert("L")
            for scale in (2, 1):          # the 2x pass reads labels that sit next to the spreadsheet icon
                (strip.resize((strip.width * 2, strip.height * 2)) if scale == 2 else strip).save(sp)
                try:
                    out = subprocess.run(["tesseract", str(sp), "stdout", "--psm", "11", "tsv"], capture_output=True, text=True, timeout=180).stdout
                except (OSError, subprocess.TimeoutExpired):
                    return found
                for line in out.splitlines()[1:]:
                    f = line.split("\t")
                    if len(f) >= 12 and re.fullmatch(r"\d{1,2}[A-Z]?-\d{1,3}", f[11].strip()):
                        found.setdefault(f[11].strip(), (y0 + int(f[7]) / scale) / 2)
    return found


class Locator:
    """Per section: estimated y for any block offset, from page markers, OCR'd labels and the section ends."""

    def __init__(self, book: Book, per: dict[int, list[dict]], tiles: list[dict]):
        self.book = book
        self.anchors: dict[int, list[tuple[float, float, str]]] = {}
        self.tiles: dict[int, list[dict]] = defaultdict(list)
        for t in tiles:
            self.tiles[t["n"]].append(t)
        for n, sec in book.secs.items():
            if n == book.index_sec:
                continue
            a = [(0.0, 0.0, "top")]
            prev_y = -1e9
            for mk in per.get(n, []):
                if mk["y"] - prev_y < STACK_GAP_CSS:
                    continue
                prev_y = mk["y"]
                bi = mk.get("bi", 0)
                off = sec.blocks[bi].off if bi < len(sec.blocks) else sec.total
                a.append((float(off), float(mk["y"]), "marker"))
            a.append((float(sec.total), float(book.sec_bottom.get(n, book.meta[str(n)]["css_height"])), "end"))
            self.anchors[n] = a
        self.ocr_refs: dict[int, set[str]] = defaultdict(set)

    def add(self, n: int, off: float, y: float, src: str) -> None:
        self.anchors[n].append((float(off), float(y), src))

    def finish(self) -> None:
        for n, a in self.anchors.items():
            a.sort(key=lambda x: (x[0], x[1]))
            out = []
            for off, y, src in a:           # keep it monotonic in y; markers and ends win over OCR hits
                if out and y < out[-1][1]:
                    if src == "ocr":
                        continue
                    while out and out[-1][2] == "ocr" and y < out[-1][1]:
                        out.pop()
                    if out and y < out[-1][1]:
                        y = out[-1][1]
                out.append((off, y, src))
            self.anchors[n] = out

    def y(self, n: int, off: float) -> float:
        a = self.anchors[n]
        i = bisect.bisect_right([x[0] for x in a], off) - 1
        i = max(0, min(i, len(a) - 2))
        (o0, y0, _), (o1, y1, _) = a[i], a[i + 1]
        if o1 <= o0:
            return y0
        return y0 + (y1 - y0) * (off - o0) / (o1 - o0)

    def tile(self, n: int, y: float) -> dict | None:
        ts = self.tiles.get(n)
        if not ts:
            return None
        for t in ts:
            if y < t["y1"]:
                return t
        return ts[-1]

    def span(self, n: int, b0: int, b1: int) -> tuple[dict | None, dict | None]:
        sec = self.book.secs[n]
        if not sec.blocks:
            ts = self.tiles.get(n)
            return (ts[0], ts[0]) if ts else (None, None)
        b0, b1 = max(0, min(b0, len(sec.blocks) - 1)), max(0, min(b1, len(sec.blocks) - 1))
        ya = self.y(n, sec.blocks[b0].off + 1)
        yb = self.y(n, max(sec.blocks[b0].off + 1, sec.blocks[b1].off + sec.blocks[b1].weight - 1))
        return self.tile(n, ya), self.tile(n, yb)


# --------------------------------------------------------------------------- #
# items
# --------------------------------------------------------------------------- #
def extract_items(book: Book, loc: Locator) -> list[dict]:
    items: list[dict] = []
    seen: set[tuple[str, str]] = set()
    notes = book.item_notes = []

    def add(kind, ref, n, b0, b1, anchored=None, **kw):
        ref = one_line(ref)
        if not ref:
            return None
        if (kind, ref) in seen:
            notes.append(f"duplicate {kind} {ref} in s{n:04d} (kept the first)")
            return None
        seen.add((kind, ref))
        t0, t1 = loc.span(n, b0, b1)
        if t0 is None:
            notes.append(f"{kind} {ref}: section s{n:04d} has no page image")
            return None
        info = book.info[n]
        extra = kw.pop("extra", {}) or {}
        m = re.fullmatch(r"(?:LG)?(\d{1,2})[-.](\d{1,3})([a-z]?)", ref)
        if m:
            extra["norm"] = f"{m.group(1)}.{m.group(2)}{m.group(3)}"
        extra["source_section"] = f"s{n:04d}"
        if t0["approx"] or (t0["split"] and not anchored):
            extra["page_approx"] = True
        extra["placed_by"] = "ocr" if anchored else ("marker" if not t0["split"] else "interp")
        it = {"kind": kind, "ref": ref, "chapter": info["chapter"], "section": info["section_ref"], "title": None, "method": None,
              "group_name": None, "start_page": t0["pdf_page"], "end_page": max(t0["pdf_page"], min(t1["pdf_page"], t0["pdf_page"] + 5)),
              "printed_page": t0["printed"], "snippet": None, "data_files": [], "suspect": False, "extra": extra}
        it.update(kw)
        if it.get("snippet"):
            it["snippet"] = one_line(it["snippet"])[:300]
        if it.get("title"):
            it["title"] = one_line(it["title"])[:200]
        items.append(it)
        return it

    def rng(sec: Section, el) -> tuple[int, int] | None:
        r = sec.ranges.get(id(el))
        return (r[0], r[1]) if r else None

    def lgs_in(el) -> list[str]:
        return sorted(set(re.findall(r"LG\s?\d{1,2}-\d{1,2}", el.get_text(" "))))

    box_counts: Counter = Counter()
    for n in range(book.first, book.last + 1):
        if n == book.index_sec:
            continue
        sec, info = book.secs[n], book.info[n]
        body, ch, sk = sec.soup.body, info["chapter"], info["sec_kind"]
        last = max(0, len(sec.blocks) - 1)
        if sk == "front":
            continue

        tag = info.get("appendix_ref") or ch

        def box(btype: str, title: str | None, b0: int, b1: int, numbered=True, **kw):
            box_counts[(btype, tag)] += 1
            k = box_counts[(btype, tag)]
            ref = f"{btype} {tag}-{k}" if numbered else f"{btype} {tag}"
            return add("box", ref, n, b0, b1, title=title, group_name=btype, **kw)

        # chapter opener
        if ch in book.chapters and book.chapters[ch]["first_section"] == n:
            c = book.chapters[ch]
            add("chapter", str(ch), n, 0, 0, title=c["title"], extra={"part": c.get("part")})
            lg = body.select_one("section.learning-goals")
            if lg:
                for li in lg.select("li"):
                    st = li.select_one(".step-title")
                    if not st:
                        continue
                    ref = one_line(st.get_text()).replace(" ", "")
                    text = one_line(li.get_text(" ")).replace(one_line(st.get_text()), "", 1).strip()
                    r = rng(sec, li) or rng(sec, lg) or (0, last)
                    add("learning_goal", ref, n, r[0], r[1], title=text, snippet=text)
        if sk == "content" and info["section_ref"]:
            add("section", info["section_ref"], n, 0, 0, title=info["title"], extra={"lg": lgs_in(body.select_one("header") or body)[:4]})
        if sk == "appendix":
            if ch is not None:
                add("appendix", info["appendix_ref"], n, 0, last, title=info.get("appendix_title") or info["raw_title"])
            else:
                add("appendix", "Appendix Tables", n, 0, last, title=info["raw_title"])
        if sk == "combined_problems":
            box("Combined Problems", info["raw_title"], 0, last, numbered=False)
        if sk in SEC_LABEL and sk != "intro":
            title = info["raw_title"]
            title = re.sub(r"^(technology in finan\w*|integrated mini-case)\s*:?\s*", "", title, flags=re.I) if sk in ("technology", "mini_case") else None
            box(SEC_LABEL[sk], title, 0, last, numbered=False)

        # examples
        for ex in body.select("section.example"):
            h = ex.select_one(".sidenote-title")
            m = re.search(r"EXAMPLE\s+(\d+-\d+)", one_line(h.get_text(" ")) if h else "", re.I)
            r = rng(sec, ex)
            if not (m and r):
                continue
            h5 = ex.select_one("h5")
            ps = [one_line(p.get_text(" ")) for p in ex.select("p")]
            snip = next((p for p in ps if len(p) > 60 and "interactive version" not in p), "")
            add("example", m.group(1), n, r[0], r[1], title=one_line(h5.get_text(" ")) if h5 else None, snippet=snip, extra={"lg": lgs_in(h) if h else []})
        # numbered figures / tables (captions carry span.number / .number1)
        for cap in body.select("figcaption, caption"):
            num = cap.select_one(".number, .number1")
            if not num:
                continue
            label = one_line(num.get_text(" "))
            m = re.match(r"^(appendix table|figure|table)\s+([0-9]+[A-Z]?\.[0-9]+[a-z]?|[a-z]-\d+)", label, re.I)
            if not m:
                continue
            kind = "figure" if m.group(1).lower() == "figure" else "table"
            ref = m.group(2).upper() if m.group(1).lower() == "appendix table" else m.group(2)
            lab = cap.select_one(".label")
            host = cap.find_parent("figure") if cap.name == "figcaption" else cap.find_parent("table")
            r = None
            for cand in ([host] if host is not None else []) + list(cap.parents):
                r = rng(sec, cand)
                if r:
                    break
            if not r:
                continue
            extra = {}
            sub = cap.select_one(".figcaption-non-bold")
            if sub:
                extra["caption"] = one_line(sub.get_text(" "))[:400]
            fig = book.fig_alt.get(host.get("id", "")) if host is not None else None
            if fig is None and host is not None:
                for inner in host.find_all("figure"):
                    fig = book.fig_alt.get(inner.get("id", ""))
                    if fig:
                        break
            if fig:
                extra["description"] = fig["description"]
            it = add(kind, ref, n, r[0], r[1], title=one_line(lab.get_text(" ")) if lab else None,
                     snippet=extra.get("description") or extra.get("caption"), extra=extra)
            for typo in book.m.get("known_typos", []):
                if it and typo["kind"] == kind and typo["ref"] == ref:
                    it["suspect"] = True
                    it["extra"]["note"] = typo["note"]
                    it["extra"]["suspect_note"] = typo["note"]
        # equations numbered in the text: "... (2-6)"
        for b_i, b in enumerate(sec.blocks):
            if b.tag == "equation" and sk not in ("equations",):
                m = re.search(r"\((\d{1,2}[A-Z]?-\d{1,2}[a-z]?)\)\s*$", b.text)
                if m:
                    add("equation", m.group(1), n, b_i, b_i, title=one_line(b.text[: m.start()])[:200], snippet=one_line(b.text))
        if sk == "equations":
            for li in body.select("ol.list-step > li"):
                st = li.select_one(".step-title")
                r = rng(sec, li)
                if st and r and re.fullmatch(r"\d{1,2}[A-Z]?-\d{1,2}[a-z]?", one_line(st.get_text())):
                    ref = one_line(st.get_text())
                    if ("equation", ref) not in seen:
                        text = one_line(" ".join(sec.blocks[i].text for i in range(r[0], r[1] + 1)))
                        add("equation", ref, n, r[0], r[1], title=text.replace(ref, "", 1).strip()[:200], snippet=text, extra={"from": "chapter equations list"})
        # time outs
        for to in body.select("section.time-out"):
            for st in to.select(".step-title"):
                ref = one_line(st.get_text())
                li = st.find_parent(["li", "p"])
                if li is not None and re.fullmatch(r"\d{1,2}[A-Z]?-\d{1,2}", ref) and ("time_out", ref) not in seen:
                    info_el = li.select_one(".step-info")
                    r = rng(sec, li) or rng(sec, to)
                    if r:
                        q = one_line(info_el.get_text(" ")) if info_el else ""
                        add("time_out", ref, n, r[0], r[1], title=q, snippet=q)
        # boxes
        for el in body.select("aside.finance"):
            r = rng(sec, el)
            h4, h5 = el.select_one("h4"), el.select_one("h5")
            cat = one_line(h4.get_text(" ")).lower().replace("finance at work", "").strip() if h4 else ""
            if r:
                box("Finance at Work", one_line(h5.get_text(" ")) if h5 else None, r[0], r[1], method=cat or None)
        for el in body.select(".math-coach"):
            r = rng(sec, el)
            t = el.select_one(".coach-title")
            if r:
                box("Math Coach", one_line(t.get_text(" ")) if t else None, r[0], r[1])
        for el in body.select("section.viewpoints"):
            r = rng(sec, el)
            if r:
                box("Viewpoints", "Business Application / Personal Application", r[0], r[1], numbered=False,
                    snippet=" ".join(sec.blocks[i].text for i in range(r[0], min(r[1], r[0] + 3) + 1)))
        # end-of-chapter lists
        if sk == "key_terms":
            for li in (body.select("li") or [p for p in body.find_all("p") if p.find("strong")]):
                st = li.find("strong")
                r = rng(sec, li)
                if not (st and r):
                    continue
                term = one_line(st.get_text(" "))
                if not one_line(li.get_text(" ")).startswith(term):
                    continue
                full = one_line(li.get_text(" "))
                pm = re.search(r"p\.\s*(\d+)\s*$", full)
                definition = re.sub(r"\s*p\.\s*\d+\s*$", "", full[len(term):]).strip()
                ref = term if ("keyword", term) not in seen else f"{term} (ch {ch})"
                add("keyword", ref, n, r[0], r[1], title=term, snippet=definition,
                    extra={"definition": definition, "defined_on_printed_page": pm.group(1) if pm else None})
        if sk == "summary":
            pass
        if sk == "questions":
            ol = body.select_one("ol.numbered-list") or body.select_one("ol")
            if ol:
                for i, li in enumerate([c for c in ol.children if isinstance(c, Tag) and c.name == "li"], 1):
                    r = rng(sec, li)
                    if r:
                        text = one_line(li.get_text(" "))
                        add("question", f"{tag}-{i}", n, r[0], r[1], snippet=text, extra={"printed_label": str(i), "lg": lgs_in(li)})
        if sk in ("problems", "self_test", "mini_case", "combined_problems"):
            png = book.cap / f"s{n:04d}.png"
            lis = []
            for li in body.select("ol.list-step > li"):
                st = li.select_one(".step-title")
                ref = one_line(st.get_text()) if st else ""
                if re.fullmatch(r"\d{1,2}[A-Z]?-\d{1,3}", ref) and rng(sec, li):
                    lis.append((ref, li))
            ocr = {}
            if lis and sk != "self_test" and len(loc.tiles.get(n, [])) > 1 and png.exists():
                ocr = ocr_margin_labels(png)
                for ref, li in lis:
                    if ref in ocr:
                        loc.add(n, sec.blocks[rng(sec, li)[0]].off, max(0.0, ocr[ref] - 4), "ocr")
                loc.finish()
                book.ocr_stats.append((n, len(lis), sum(1 for ref, _ in lis if ref in ocr)))
            for ref, li in lis:
                r = rng(sec, li)
                tier = None
                for h in li.find_all_previous("h2"):
                    tier = one_line(h.get_text(" "))
                    break
                tier = re.sub(r"\s*problems?$", "", tier or "", flags=re.I).strip().title() or None
                info_el = li.select_one(".step-info") or li
                st = info_el.find("strong")
                text = one_line(info_el.get_text(" "))
                topic = one_line(st.get_text(" ")) if st and text.startswith(one_line(st.get_text(" "))) else None
                ex = {"lg": lgs_in(li)}
                ref2, anchored = ref, ref in ocr
                if ("problem", ref) in seen:      # the publisher printed the same number twice
                    k = 2
                    while ("problem", f"{ref} (#{k})") in seen:
                        k += 1
                    ref2, anchored = f"{ref} (#{k})", False
                    ex["note"] = f"Printed in the book as {ref}, a number already used earlier in the same problem set (publisher numbering error)."
                    ex["printed_label"] = ref
                add("problem", ref2, n, r[0], r[1], anchored=anchored, title=topic, group_name=tier, snippet=text, extra=ex)
            if sk == "self_test":
                hosts = [h for h in body.find_all(attrs={"data-st-num": True}) if rng(sec, h) and not h.find_parent(class_="cssshdiv")]
                if not hosts:
                    hosts = [p for p in body.select("section.mhhe-blk-header > p") if p.find("strong") and rng(sec, p)][:1]
                for hi, host in enumerate(hosts):
                    num = host.get("data-st-num") or str(hi + 1)
                    r = rng(sec, host)
                    b1 = (rng(sec, hosts[hi + 1])[0] - 1) if hi + 1 < len(hosts) else last
                    text = re.sub(r"^\d+\s+", "", one_line(host.get_text(" ")))
                    st = host.find("strong")
                    add("self_test", f"{tag}-{num}", n, r[0], max(r[1], b1), title=one_line(st.get_text(" ")) if st else None, snippet=text,
                        extra={"printed_label": num, "solution": "hidden behind an Answer toggle in the page image; its text is in the passage chunks (textbook_ask)"})
    if book.index_sec:
        its = [t for t in loc.tiles.get(book.index_sec, [])]
        if its:
            items.append({"kind": "index", "ref": "Index", "chapter": None, "section": None, "title": "Index", "method": None, "group_name": None,
                          "start_page": its[0]["pdf_page"], "end_page": its[-1]["pdf_page"], "printed_page": its[0]["printed"], "snippet": None,
                          "data_files": [], "suspect": False, "extra": {"page_approx": True, "placed_by": "estimate"}})
    return items


# --------------------------------------------------------------------------- #
# chunks
# --------------------------------------------------------------------------- #
BOX_NAMES = {"time_out": "Time Out", "finance_at_work": "Finance at Work", "math_coach": "Math Coach", "calculator": "Calculator Hints",
             "spreadsheet_tip": "Spreadsheet Tip", "want_to_know": "Want to Know More?", "viewpoints": "Viewpoints", "box_other": "Box"}


def btext(blocks: list, i: int, j: int) -> str:
    """Blocks i..j as chunk text; the first block of a hidden answer gets an 'Answer:' label."""
    out = []
    for k in range(i, j + 1):
        b = blocks[k]
        t = b.text
        if b.hidden and (k == 0 or not blocks[k - 1].hidden) and not re.match(r"(solution|answer)", t, re.I):
            t = "Answer: " + t
        out.append(t)
    return "\n\n".join(out)


def build_chunks(book: Book, loc: Locator) -> list[dict]:
    chunks: list[dict] = []
    for n in range(book.first, book.last + 1):
        info, sec = book.info[n], book.secs[n]
        sk, ch = info["sec_kind"], info["chapter"]
        if sk in ("front", "index") or not sec.blocks or not loc.tiles.get(n):
            continue
        if ch:
            base = [f"Ch {ch} {book.chapters[ch]['title']}"]
        else:
            base = ["Appendix"]
        if sk == "content":
            base.append(f"{info['section_ref']} {info['title']}")
        elif sk == "intro":
            base.append("Introduction")
        else:
            if info.get("appendix_ref") and sk != "appendix":
                base.append(f"Appendix {info['appendix_ref']} {info.get('appendix_title') or ''}".strip())
            base.append(info["raw_title"])
        default = SEC_CHUNK_KIND.get("problems" if sk == "combined_problems" else sk, "prose")
        blocks = sec.blocks

        # ---- units -------------------------------------------------------------
        units = []      # {kind, b0, b1, words, label, heading(level,text)|None, atomic}
        list_words: dict[int, int] = defaultdict(int)
        for b in blocks:
            for t, uid in b.ctx:
                if t == "list":
                    list_words[uid] += words(b.text)
                    break
        i = 0
        while i < len(blocks):
            b = blocks[i]
            top = next(((t, uid) for t, uid in b.ctx if t in BOX_NAMES or t in ("example", "learning_goals", "figure")), None)
            lst = next(((t, uid) for t, uid in b.ctx if t == "list"), None)
            key = None
            if top:
                key = top
            elif lst and list_words[lst[1]] <= CHUNK_TARGET:
                key = lst
            elif lst:
                li = next(((t, uid) for t, uid in b.ctx if t == "li"), None)
                key = li
            j = i
            if key:
                while j + 1 < len(blocks) and key in blocks[j + 1].ctx:
                    j += 1
            text = btext(blocks, i, j)
            kind, label = default, None
            if top:
                t = top[0]
                first_line = one_line(blocks[i].text)[:120]
                if t == "example":
                    kind = "example"
                    m = re.search(r"EXAMPLE\s+\d+-\d+", text, re.I)
                    ttl = next((x.text for x in blocks[i: j + 1] if x.tag == "h5"), "")
                    label = one_line(f"{m.group(0).title() if m else 'Example'} {ttl}")
                elif t == "learning_goals":
                    kind, label = "learning_goals", "Learning Goals"
                elif t == "figure":
                    m = re.match(r"^(figure|table)\s+[\dA-Z]+[.-]\d+[a-z]?", first_line, re.I)
                    if m:
                        kind = m.group(1).lower()
                        label = first_line[:100]
                        text = text[0].upper() + text[1:]
                    elif any(x.is_table for x in blocks[i: j + 1]) and words(text) > 120 and default == "prose":
                        kind = "table"
                    else:
                        kind = None        # an unnumbered picture: stays with the surrounding text
                else:
                    kind = "box"
                    ttl = next((x.text for x in blocks[i: j + 1] if x.tag in ("h5",) or (x.tag == "text" and x is not blocks[i] and len(x.text) < 90)), "")
                    label = BOX_NAMES[t] + (f": {one_line(ttl)[:80]}" if t in ("finance_at_work", "math_coach") and ttl else "")
            elif b.is_table and words(text) > 150 and default == "prose":
                kind = "table"
            head = (b.level, one_line(b.text)) if (b.level and not top and i == j) else None
            units.append({"kind": kind, "b0": i, "b1": j, "words": words(text), "text": text, "label": label, "head": head,
                          "own": bool(top) and kind is not None})
            i = j + 1

        # ---- assemble ----------------------------------------------------------
        path = list(base)
        sec_chunks: list[dict] = []
        cur = None

        def new(kind, p):
            return {"kind": kind, "path": " > ".join(p), "parts": [], "b0": None, "b1": None, "words": 0}

        def push(c, u):
            c["parts"].append(u["text"])
            c["b0"] = u["b0"] if c["b0"] is None else min(c["b0"], u["b0"])
            c["b1"] = u["b1"] if c["b1"] is None else max(c["b1"], u["b1"])
            c["words"] += u["words"]

        def flush():
            nonlocal cur
            if cur and cur["parts"]:
                sec_chunks.append(cur)
            cur = None

        for u in units:
            if u["head"]:
                lvl, txt = u["head"]
                if lvl == 1:
                    path = list(base)
                    if cur is None:
                        cur = new(default, path)
                    push(cur, u)
                    continue
                if lvl in (2, 3):
                    if cur and cur["words"] >= 120:
                        flush()
                    path = base + ([path[len(base)]] if (lvl == 3 and len(path) > len(base)) else []) + [txt.title() if txt.isupper() or txt.islower() else txt]
                    if cur is not None and not cur["words"] > 0:
                        cur["path"] = " > ".join(path)
                    elif cur is not None and cur["words"] < 120:
                        pass
                    if cur is None:
                        cur = new(default, path)
                    push(cur, u)
                    continue
            own_kind = u["own"] and (u["kind"] in ("example", "figure", "table", "learning_goals") or u["words"] >= OWN_CHUNK_MIN)
            if own_kind or (u["kind"] == "table" and not u["own"]):
                p = path + ([u["label"]] if u["label"] else [])
                if u["words"] > 650 and u["b1"] > u["b0"]:
                    # long example / box: split at block boundaries
                    part = new(u["kind"], p)
                    k = 1
                    for bi in range(u["b0"], u["b1"] + 1):
                        w = words(blocks[bi].text)
                        if part["words"] + w > CHUNK_TARGET and part["words"] >= CHUNK_MIN:
                            sec_chunks.append(part)
                            k += 1
                            part = new(u["kind"], p + [f"part {k}"])
                        push(part, {"text": btext(blocks, bi, bi), "b0": bi, "b1": bi, "words": w})
                    if part["parts"]:
                        sec_chunks.append(part)
                else:
                    c = new(u["kind"], p)
                    push(c, u)
                    sec_chunks.append(c)
                continue
            if cur is None:
                cur = new(default, path)
            elif cur["words"] + u["words"] > CHUNK_TARGET and cur["words"] >= CHUNK_MIN:
                flush()
                cur = new(default, path)
            push(cur, u)
        flush()
        # a short tail joins the previous chunk of the same kind
        merged: list[dict] = []
        for c in sec_chunks:
            prev = next((m for m in reversed(merged) if m["kind"] == c["kind"] and m["kind"] not in ("example", "figure", "table", "learning_goals")), None)
            if c["words"] < 60 and prev and c["kind"] not in ("example", "figure", "table", "learning_goals") and prev["words"] + c["words"] <= 650:
                prev["parts"] += c["parts"]
                prev["b1"] = max(prev["b1"], c["b1"])
                prev["words"] += c["words"]
            else:
                merged.append(c)
        sec_chunks = sorted(merged, key=lambda c: c["b0"])
        for c in sec_chunks:
            t0, t1 = loc.span(n, c["b0"], c["b1"])
            text = "\n\n".join(c["parts"]).strip()
            if not text or c["words"] < 8:
                continue
            chunks.append({
                "chapter": ch, "section_ref": info["section_ref"], "heading_path": c["path"], "kind": c["kind"],
                "start_page": t0["pdf_page"], "end_page": t1["pdf_page"], "printed_start": t0["printed"], "printed_end": t1["printed"],
                "text": text,
                "extra": {"source_section": f"s{n:04d}", "words": c["words"], "chars": len(text), "seq": len(chunks),
                          **({"page_approx": True} if (t0["approx"] or t1["approx"]) else {})},
            })
    return chunks


def embed_input(book_title: str, c: dict) -> str:
    return f"{book_title}. {c['heading_path']}.\n{c['text']}"


# --------------------------------------------------------------------------- #
# pages (rows) from tiles
# --------------------------------------------------------------------------- #
def build_pages(book: Book, loc: Locator, tiles: list[dict]) -> list[dict]:
    texts: dict[int, list[str]] = defaultdict(list)
    for n, sec in book.secs.items():
        if n == book.index_sec:
            continue
        last_tile = None
        for b in sec.blocks:
            t = loc.tile(n, loc.y(n, b.off + 1)) if not b.hidden or last_tile is None else last_tile
            if t is None:
                continue
            last_tile = t
            texts[t["pdf_page"]].append(("[Answer, hidden in the page image] " if b.hidden else "") + b.text)
    rows = []
    for t in tiles:
        info = book.info.get(t["n"], {})
        ch = info.get("chapter")
        if t["n"] == book.index_sec:
            header, body = "Index", book.index_text.get(t["pdf_page"], "")
        else:
            bits = []
            if ch:
                bits.append(f"Chapter {ch} {book.chapters[ch]['title']}")
            bits.append((f"{info['section_ref']} " if info.get("section_ref") else "") + (info.get("title") or info.get("raw_title") or ""))
            header = " · ".join(x for x in bits if x.strip())
            body = "\n".join(texts.get(t["pdf_page"], []))
        rows.append({"pdf_page": t["pdf_page"], "printed_page": t["printed"], "chapter": ch, "section": info.get("section_ref"),
                     "header": header[:200], "body_text": body,
                     "image_path": f"{book.m['id']}/pages/p{t['pdf_page']:04d}.png", "thumb_path": f"{book.m['id']}/thumbs/p{t['pdf_page']:04d}.jpg"})
    return rows


# --------------------------------------------------------------------------- #
# build
# --------------------------------------------------------------------------- #
def cmd_build(manifest_path: Path, manifest: dict, out: Path, write_images: bool) -> None:
    book = Book(manifest, manifest_path.parent)
    book.ocr_stats = []
    print("parsing sections ...", flush=True)
    book.parse()
    per = build_marker_table(book)
    regions = plan_regions(book, per)
    print(f"cutting page images ({'writing' if write_images else 'planning only'}) ...", flush=True)
    tiles = cut_tiles(book, regions, out, write_images)
    index_tiles(book, tiles, out, write_images)
    loc = Locator(book, per, tiles)
    loc.finish()
    print("items (with margin OCR for Problems sections) ...", flush=True)
    items = extract_items(book, loc)
    print("chunks ...", flush=True)
    chunks = build_chunks(book, loc)
    pages = build_pages(book, loc, tiles)

    # printed -> pdf map
    pmap: dict[str, list[int]] = defaultdict(list)
    approx = set()
    for t in tiles:
        for pg in t.get("pages") or ([t["printed"]] if t["printed"] is not None else []):
            pmap[pg].append(t["pdf_page"])
            if t["approx"]:
                approx.add(pg)
    src = manifest["source"]
    expected = [int_to_roman(i) for i in range(1, roman_to_int(src["front_matter_last"]) + 1)] + [str(i) for i in range(1, src["last_printed_page"] + 1)]
    missing = [p for p in expected if p not in pmap]
    last = None
    filled = {}
    for p in expected:
        if p in pmap:
            last = pmap[p]
        elif last:
            filled[p] = [last[-1]]
    stats = {
        "pages": len(pages), "items": len(items), "chunks": len(chunks),
        "printed_expected": len(expected), "printed_with_own_tile": len(expected) - len(missing), "printed_without_marker": missing,
        "printed_approx": sorted(approx, key=lambda x: (not x.isdigit(), int(x) if x.isdigit() else 0)),
        "marker_notes": book.marker_notes, "item_notes": book.item_notes, "ocr_stats": book.ocr_stats,
        "src_png_bytes": book.src_png_bytes,
        "chapters": {str(k): v for k, v in book.chapters.items()},
        "tiles": [{k: t.get(k) for k in ("pdf_page", "n", "y0", "y1", "printed", "pages", "approx", "split")} for t in tiles],
    }
    if all((out / "pages" / f"p{t['pdf_page']:04d}.png").exists() for t in tiles):
        sizes = [(out / "pages" / f"p{t['pdf_page']:04d}.png").stat().st_size for t in tiles]
        thumbs = [(out / "thumbs" / f"p{t['pdf_page']:04d}.jpg").stat().st_size for t in tiles]
        stats["image_stats"] = {"n": len(sizes), "total_mb": round(sum(sizes) / 1e6, 1), "avg_kb": round(sum(sizes) / len(sizes) / 1e3),
                                "max_kb": round(max(sizes) / 1e3), "thumb_total_mb": round(sum(thumbs) / 1e6, 1)}
    manifest["text_quality"] = "clean"
    manifest["page_model"] = {
        "note": "pdf_page is a sequential image-tile number in reading order, not a PDF page. A printed page taller than "
                f"{MAX_TILE_CSS} CSS px is split into several tiles that share its printed_page. No constant folio offset.",
        "pdf_pages": len(pages),
        "printed_to_pdf": {**{k: v for k, v in pmap.items()}, **filled},
        "approx_printed_pages": stats["printed_approx"],
        "no_marker_printed_pages": missing,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    for name, data in (("pages.json", pages), ("items.json", items), ("chunks.json", chunks), ("stats.json", stats)):
        (out / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    print(f"built: {len(pages)} pages, {len(items)} items, {len(chunks)} chunks -> {out}")
    print("items by kind:", dict(Counter(i["kind"] for i in items)))
    print("chunks by kind:", dict(Counter(c["kind"] for c in chunks)))
    if missing:
        print("printed pages with no marker of their own:", missing)


# --------------------------------------------------------------------------- #
# figures: build the Text Alternatives file from the captured sections
# --------------------------------------------------------------------------- #
TEXT_ALT_TITLE = re.compile(r"^(.*?)\s+Text Alternative\s*\((.*?)\)(?:\s+Copy(?:\s+\d+)?)?\s*$")


def cmd_figures(manifest_path: Path, manifest: dict, dest: Path | None = None) -> Path:
    """One JSON line per "Text Alternative" section: the figure it describes (source_anchor) and its description."""
    book_dir = manifest_path.parent
    meta = json.loads((book_dir / "sections.json").read_text(encoding="utf-8"))["sections"]
    by_xhtml = {}
    for k, m in meta.items():
        x = (m.get("xhtml") or "").split("/", 1)[-1]
        by_xhtml.setdefault(x, []).append(int(k))
    rows = []
    for k in sorted(meta, key=int):
        m = meta[k]
        tm = TEXT_ALT_TITLE.match(one_line(m.get("title") or ""))
        html = book_dir / "captures" / f"{m['file']}.html"
        if not tm or not html.is_file():
            continue
        body = BeautifulSoup(html.read_text(encoding="utf-8"), "html.parser").body
        href = None
        for a in body.find_all("a", attrs={"data-href": True}):
            if one_line(a.get_text()).lower().startswith("return to"):
                href = a["data-href"]
                break
        desc = []
        for p in body.find_all("p"):
            if p.find("a", attrs={"data-href": True}) is not None:
                continue
            t = re.sub(r"\s*\n\s*", "\n", p.get_text()).strip().strip('"').strip()
            if t:
                desc.append(t)
        if not href or "#" not in href:
            continue
        path, anchor = href.split("#", 1)
        src_x = re.sub(r"^(\.\./)+", "", path)
        src_sec, printed = None, None
        for sn in by_xhtml.get(src_x, []):
            sh = book_dir / "captures" / f"{meta[str(sn)]['file']}.html"
            if not sh.is_file():
                continue
            soup = BeautifulSoup(sh.read_text(encoding="utf-8"), "html.parser")
            target = soup.find(id=anchor)
            if target is None:
                continue
            src_sec = sn
            marks = {mk["id"]: mk.get("page") for mk in meta[str(sn)].get("markers", [])}
            for el in target.find_all_previous(id=True):
                if el["id"] in marks:
                    printed = marks[el["id"]]
                    break
            if printed is None:
                printed = (meta[str(sn)].get("pages") or [None])[0]
            break
        ref = tm.group(1)
        rows.append({"section": int(k), "file": m["file"], "figure_ref": ref,
                     "kind": re.sub(r"[\s-]*\d+(?:\.\d+)*[a-z]?$", "", ref) or ref, "chapter": tm.group(2),
                     "description": "\n\n".join(desc), "source_section": src_sec, "source_xhtml": src_x,
                     "source_anchor": anchor, "printed_page": printed})
    dest = dest or book_dir / (manifest["source"].get("figures_jsonl") or f"{manifest['id']}_figures.jsonl")
    dest.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    print(f"figures: {len(rows)} text alternatives -> {dest}")
    return dest


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("cmd", choices=["figures", "build", "embed-local", "retrieval-test", "upload", "verify"])
    ap.add_argument("--no-images", action="store_true", help="build: plan the tiles but do not write PNGs/thumbs")
    ap.add_argument("--out", help="output folder (default: ingest/out/<book_id>)")
    args = ap.parse_args()
    mp, manifest = common.load_manifest(args.manifest)
    out = common.out_dir(manifest, args.out)
    if args.cmd == "figures":
        cmd_figures(mp, manifest)
    elif args.cmd == "build":
        cmd_build(mp, manifest, out, not args.no_images)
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
