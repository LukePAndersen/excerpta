#!/usr/bin/env python3
"""
Capture a McGraw-Hill eBook (the browser reader) for Excerpta, over CDP.

Use it only on eBooks you have paid access to, for your own study. Run it on
your own computer, in a separate Chrome window you sign in to yourself (see
ingest/README.md, "E-textbooks"). Nothing it saves leaves your disk unless you
upload it to your own Supabase project.

It attaches to that Chrome window (port 9222, its own profile), finds the eBook
tab, and runs one of these commands:

  recon      dump the reader's structure so the right selectors can be chosen
  sections   reflowable EPUB reader (the usual case): save each reader section as
             .txt + .html + one full-height .png and index the printed-page
             markers in <book>/sections.json. mh_ingest.py builds from this.
  reindex    rebuild sections.json from what is already saved
  recapture  re-shoot chosen sections (wide tables, one printed page at a time)
  capture    fixed-page readers: screenshot page -> next page, resumable
  pdf        stitch the captured PNGs (in capture order) into one PDF

Usage (BOOK = a folder for this book, for example books/my-book):
  python mh_capture.py recon    --book BOOK
  python mh_capture.py sections --book BOOK --max 3      # try a few sections first
  python mh_capture.py sections --book BOOK              # whole book; safe to re-run
  python mh_capture.py pdf      --book BOOK

Per-book settings go in BOOK/config.json (optional: write it after recon if the
defaults below don't match your reader).
Outputs: BOOK/recon/, BOOK/captures/ (sNNNN.txt/.html/.png in sections mode,
pNNNN.png in capture mode), BOOK/captures/_log.jsonl, BOOK/captures/_summary.json.

Needs `pip install playwright pillow img2pdf`. No `playwright install`: it drives
the Chrome you already have.
"""
import argparse
import base64
import hashlib
import json
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
DEFAULT_PROFILE = HERE / ".mh-chrome-profile"      # git-ignored; holds your reader sign-in
DEFAULT_CDP = "http://127.0.0.1:9222"

DEFAULT_CONFIG = {
    "page_url_contains": "mheducation",   # which tab is the reader
    "frame_url_contains": None,           # None = top frame; else substring of the content iframe URL
    "page_selector": None,                # element to screenshot; None = whole viewport
    "next": {"type": "key", "key": "ArrowRight", "focus_selector": None},
    #        or {"type": "click", "selector": "button[aria-label='Next page']"}
    "label": None,
    #        or {"type": "selector", "selector": "...", "regex": "(\\d+)"}
    #        or {"type": "js", "expr": "() => document.querySelector('...').value"}
    "text_selector": None,                # save innerText of this element next to each PNG
    "busy_selector": None,                # spinner/loader to wait out
    "device_scale_factor": 2,             # sharper captures without changing layout; null = leave as-is
    "min_delay_ms": 1200,                 # floor after each page settles
    "jitter_ms": [300, 1000],             # random extra pause, spaces out requests
    "nav_timeout_ms": 15000,              # how long to wait for the page to change after "next"
    "ready_timeout_ms": 10000,            # how long to wait for fonts/images before capturing anyway
    "end_label": None,                    # stop after capturing this label
    "stop_url_patterns": ["login", "signin", "sign-in", "sso", "session-expired", "timeout"],
    # --- "sections" mode (reflowable EPUB reader) ---
    "start_url": None,                    # reader URL of section 1 (used to open the book headless)
    "viewport": [1440, 1400],             # CSS px for headless runs (set it to your visible window)
    "content_iframe_selector": "#clo-iframe",
    "indicator_selector": "reader-core-position-indicator span",   # "N of M"
    "next_selector": "#next-button",
    "chunk_css_px": 4000,                 # tall sections are clipped in chunks this tall, then stitched
    "settle_ms": 400,
    "max_part_css": 20000,                # taller sections are saved as sNNNN_partNN.png pieces
}

# --------------------------------------------------------------------------- JS

RECON_JS = r"""
() => {
  const safe = (fn, d) => { try { return fn(); } catch (e) { return d; } };
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const cssPath = el => {
    if (el.id) return '#' + CSS.escape(el.id);
    const parts = [];
    while (el && el.nodeType === 1 && parts.length < 6) {
      if (el.id) { parts.unshift('#' + CSS.escape(el.id)); break; }
      let p = el.tagName.toLowerCase();
      p += [...el.classList].slice(0, 2).map(c => '.' + CSS.escape(c)).join('');
      parts.unshift(p); el = el.parentElement;
    }
    return parts.join(' > ');
  };
  const box = el => { const r = el.getBoundingClientRect();
    return [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]; };
  const W = innerWidth, H = innerHeight;

  const containers = safe(() => [...document.querySelectorAll('img,canvas,svg,iframe,object,embed,section,article,main,div')]
    .filter(vis)
    .filter(el => { const r = el.getBoundingClientRect(); return r.width > W * 0.3 && r.height > H * 0.4; })
    .slice(0, 600)
    .map(el => ({ tag: el.tagName.toLowerCase(), sel: cssPath(el), box: box(el),
      textLen: (el.innerText || '').length, imgs: el.querySelectorAll('img').length,
      canvases: el.querySelectorAll('canvas').length, svgs: el.querySelectorAll('svg').length,
      scrollH: el.scrollHeight, clientH: el.clientHeight, overflowY: getComputedStyle(el).overflowY,
      role: el.getAttribute('role'), aria: el.getAttribute('aria-label') }))
    .sort((a, b) => (b.box[2] * b.box[3]) - (a.box[2] * a.box[3])).slice(0, 40), []);

  const btnRe = /next|previous|prev|forward|back|chevron|arrow|page/i;
  const buttons = safe(() => [...document.querySelectorAll('button,a,[role=button]')].filter(vis)
    .map(el => ({ sel: cssPath(el), text: (el.innerText || '').trim().slice(0, 60),
      aria: el.getAttribute('aria-label'), title: el.getAttribute('title'),
      cls: String(el.className || '').slice(0, 120), box: box(el),
      disabled: el.disabled || el.getAttribute('aria-disabled') }))
    .filter(b => btnRe.test([b.text, b.aria, b.title, b.cls].join(' '))).slice(0, 60), []);

  const pageRe = /\b(page|pg\.?)\s*[ivxlcdm\d]+|\b\d+\s*(of|\/)\s*\d+\b/i;
  const labels = safe(() => [...document.querySelectorAll('span,div,p,label,li,h1,h2,h3,button')]
    .filter(el => el.children.length <= 2 && vis(el))
    .map(el => ({ sel: cssPath(el), text: (el.innerText || '').trim().slice(0, 80) }))
    .filter(o => o.text && o.text.length < 60 && pageRe.test(o.text)).slice(0, 40), []);

  const inputs = safe(() => [...document.querySelectorAll('input,select')].filter(vis)
    .map(el => ({ sel: cssPath(el), type: el.type, value: el.value,
      aria: el.getAttribute('aria-label'), placeholder: el.placeholder })).slice(0, 30), []);

  const markerSel = '[role=doc-pagebreak],[data-page],[data-page-number],[id^=page],[class*=pagebreak],[class*=page-break],[class*=pageNum],[class*=page-num]';
  const pageMarkers = safe(() => [...document.querySelectorAll(markerSel)].slice(0, 30).map(el => ({
    sel: cssPath(el), id: el.id,
    text: (el.innerText || el.getAttribute('title') || el.getAttribute('aria-label') || '').slice(0, 40),
    attrs: [...el.attributes].map(a => a.name + '=' + a.value.slice(0, 40)).slice(0, 6) })), []);
  const pageMarkerCount = safe(() => document.querySelectorAll(markerSel).length, 0);

  const scrollers = safe(() => [...document.querySelectorAll('*')]
    .filter(el => el.scrollHeight > el.clientHeight + 200 && /auto|scroll/.test(getComputedStyle(el).overflowY) && vis(el))
    .map(el => ({ sel: cssPath(el), scrollH: el.scrollHeight, clientH: el.clientHeight, box: box(el) })).slice(0, 15), []);

  return { title: document.title, url: location.href, viewport: [W, H],
    docScrollH: document.documentElement.scrollHeight,
    bodyTextLen: safe(() => document.body.innerText.length, 0),
    bodyTextSample: safe(() => document.body.innerText.slice(0, 1500), ''),
    counts: { img: document.images.length, canvas: document.querySelectorAll('canvas').length,
      svg: document.querySelectorAll('svg').length, iframe: document.querySelectorAll('iframe').length },
    containers, buttons, labels, inputs, pageMarkers, pageMarkerCount, scrollers };
}
"""

READY_JS = r"""
([sel, busy]) => {
  if (busy) { const b = document.querySelector(busy);
    if (b) { const r = b.getBoundingClientRect(); if (r.width > 0 && r.height > 0) return false; } }
  if (document.fonts && document.fonts.status !== 'loaded') return false;
  const root = sel ? document.querySelector(sel) : document.body;
  if (!root) return false;
  const imgs = [...root.querySelectorAll('img')];
  return imgs.every(i => i.complete);
}
"""

# ---------------------------------------------------------------------- helpers


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def load_config(book_dir: Path) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    p = book_dir / "config.json"
    if p.exists():
        user = json.loads(p.read_text(encoding="utf-8"))
        cfg.update({k: v for k, v in user.items() if not k.startswith("_")})
    return cfg


def book_dir(args) -> Path:
    b = Path(args.book).resolve()
    b.mkdir(parents=True, exist_ok=True)
    return b


def connect(pw, cdp_url):
    try:
        return pw.chromium.connect_over_cdp(cdp_url)
    except Exception as e:
        sys.exit(f"Could not reach Chrome at {cdp_url}. Is the capture Chrome window open (see ingest/README.md, E-textbooks)?\n{e}")


def find_reader_page(browser, hint):
    pages = [pg for ctx in browser.contexts for pg in ctx.pages]
    hits = []
    for pg in pages:
        urls = [pg.url] + [f.url for f in pg.frames]
        if any(hint in (u or "") for u in urls):
            hits.append(pg)
    if not hits:
        log("No tab matched '%s'. Open tabs:" % hint)
        for pg in pages:
            log(f"  {pg.url}")
        sys.exit(2)
    if len(hits) > 1:
        log(f"{len(hits)} tabs match '{hint}', using the last one: {hits[-1].url}")
    return hits[-1]


def pick_frame(page, frame_hint):
    if not frame_hint:
        return page.main_frame
    for f in page.frames:
        if frame_hint in (f.url or ""):
            return f
    return None


def label_to_stem(label, idx):
    if label is None or str(label).strip() == "":
        return f"s{idx:04d}"
    s = str(label).strip()
    if s.isdigit():
        return f"p{int(s):04d}"
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_")[:40]
    return f"p_{s}" if s else f"s{idx:04d}"


def read_label(frame, cfg):
    lab = cfg.get("label")
    if not lab or frame is None:
        return None
    try:
        if lab.get("type") == "selector":
            loc = frame.locator(lab["selector"]).first
            txt = loc.input_value(timeout=2000) if lab.get("input") else loc.inner_text(timeout=2000)
        elif lab.get("type") == "js":
            txt = frame.evaluate(lab["expr"])
        else:
            return None
        txt = (str(txt) if txt is not None else "").strip()
        if lab.get("regex"):
            m = re.search(lab["regex"], txt)
            txt = m.group(1) if m else ""
        return txt or None
    except Exception:
        return None


def wait_ready(frame, cfg):
    try:
        frame.wait_for_function(READY_JS, arg=[cfg.get("page_selector"), cfg.get("busy_selector")],
                                timeout=cfg["ready_timeout_ms"], polling=250)
        return True
    except Exception:
        return False


def shoot(page, frame, cfg, cdp=None):
    """Screenshot the page element. With a CDP session (scale override active) we call
    Page.captureScreenshot directly, because Playwright's own screenshot ignores the
    override when attached over CDP and would come back at 1x."""
    sel = cfg.get("page_selector")
    if cdp is not None:
        clip = None
        if sel and frame is not None:
            bb = frame.locator(sel).first.bounding_box(timeout=20000)
            if bb:
                sx, sy = page.evaluate("[scrollX, scrollY]")
                clip = {"x": bb["x"] + sx, "y": bb["y"] + sy, "width": bb["width"], "height": bb["height"], "scale": 1}
        params = {"format": "png", "captureBeyondViewport": bool(clip)}
        if clip:
            params["clip"] = clip
        return base64.b64decode(cdp.send("Page.captureScreenshot", params)["data"])
    if sel and frame is not None:
        return frame.locator(sel).first.screenshot(animations="disabled", scale="device", timeout=20000)
    return page.screenshot(animations="disabled", scale="device", timeout=20000)


def go_next(page, frame, cfg):
    nxt = cfg["next"]
    if nxt.get("type") == "click":
        frame.locator(nxt["selector"]).first.click(timeout=5000)
    else:
        if nxt.get("focus_selector"):
            try:
                frame.locator(nxt["focus_selector"]).first.focus(timeout=2000)
            except Exception:
                pass
        page.keyboard.press(nxt.get("key", "ArrowRight"))


def session_lost(page, cfg):
    url = (page.url or "").lower()
    if any(p in url for p in cfg.get("stop_url_patterns", [])):
        return True
    # the reader shows its "401 - Your session has timed out" page in place, same URL
    try:
        return bool(page.evaluate("() => /session has timed out|reading session has ended/i"
                                  ".test(document.body ? document.body.innerText.slice(0, 3000) : '')"))
    except Exception:
        return False


def request_pause(cfg):
    lo, hi = cfg.get("jitter_ms", [0, 0])
    time.sleep((cfg["min_delay_ms"] + random.randint(lo, hi)) / 1000)


# ---------------------------------------------------------------------- recon


def cmd_recon(args):
    book = book_dir(args)
    out = book / "recon"
    out.mkdir(parents=True, exist_ok=True)
    cfg = load_config(book)
    with sync_playwright() as pw:
        browser = connect(pw, args.cdp)
        page = find_reader_page(browser, cfg["page_url_contains"])
        page.bring_to_front()
        page.screenshot(path=str(out / "viewport.png"))
        frames = []
        for i, f in enumerate(page.frames):
            parent = page.frames.index(f.parent_frame) if f.parent_frame in page.frames else None
            info = {"index": i, "parent": parent, "name": f.name, "url": f.url}
            try:
                info["dom"] = f.evaluate(RECON_JS)
            except Exception as e:
                info["error"] = str(e)[:300]
            try:
                (out / f"frame_{i}.html").write_text(f.content()[:400_000], encoding="utf-8")
            except Exception:
                pass
            frames.append(info)
        result = {"captured_at": datetime.now().isoformat(timespec="seconds"),
                  "tab_url": page.url, "frame_count": len(frames), "frames": frames}
        (out / "recon.json").write_text(json.dumps(result, indent=2), encoding="utf-8")

        # quick human-readable digest
        lines = [f"Tab: {page.url}", f"Frames: {len(frames)}"]
        for fr in frames:
            d = fr.get("dom") or {}
            c = d.get("counts", {})
            lines.append(f"- frame {fr['index']} (parent {fr['parent']}): {fr['url'][:120]}")
            lines.append(f"    text chars {d.get('bodyTextLen')}, img {c.get('img')}, canvas {c.get('canvas')}, "
                         f"svg {c.get('svg')}, iframe {c.get('iframe')}, page markers {d.get('pageMarkerCount')}, "
                         f"scrollers {len(d.get('scrollers', []))}")
            for b in d.get("buttons", [])[:8]:
                lines.append(f"    button: {b.get('aria') or b.get('title') or b.get('text')!r} -> {b['sel']}")
            for l in d.get("labels", [])[:6]:
                lines.append(f"    label: {l['text']!r} -> {l['sel']}")
        (out / "recon_digest.txt").write_text("\n".join(lines), encoding="utf-8")
        print("\n".join(lines))
        log(f"Recon written to {out}")


# -------------------------------------------------------------------- capture


def cmd_capture(args):
    book = book_dir(args)
    cap = book / "captures"
    cap.mkdir(parents=True, exist_ok=True)
    cfg = load_config(book)
    logf = open(cap / "_log.jsonl", "a", encoding="utf-8")
    captured, skipped, warnings = 0, 0, []
    stop_reason = "max reached"
    labels_seen = []
    t0 = time.time()

    with sync_playwright() as pw:
        browser = connect(pw, args.cdp)
        page = find_reader_page(browser, cfg["page_url_contains"])
        page.bring_to_front()
        cdp = None
        if cfg.get("device_scale_factor"):
            try:
                vw, vh = page.evaluate("[innerWidth, innerHeight]")
                cdp = page.context.new_cdp_session(page)
                cdp.send("Emulation.setDeviceMetricsOverride", {
                    "width": vw, "height": vh, "deviceScaleFactor": cfg["device_scale_factor"], "mobile": False})
                log(f"Rendering at {cfg['device_scale_factor']}x ({vw}x{vh} CSS px)")
                time.sleep(1.5)
            except Exception as e:
                warnings.append(f"scale override failed: {e}")
                cdp = None

        prev_label, prev_hash, same_count, idx = None, None, 0, 0
        try:
            while True:
                if args.max and captured + skipped >= args.max:
                    break
                if session_lost(page, cfg):
                    stop_reason = f"session lost (url {page.url})"
                    break
                frame = pick_frame(page, cfg.get("frame_url_contains"))
                if frame is None:
                    time.sleep(2)
                    frame = pick_frame(page, cfg.get("frame_url_contains"))
                    if frame is None:
                        stop_reason = "content frame not found"
                        break
                if not wait_ready(frame, cfg):
                    warnings.append(f"ready timeout at item {idx}")
                request_pause(cfg)

                label = read_label(frame, cfg)
                png = shoot(page, frame, cfg, cdp)
                h = hashlib.sha1(png).hexdigest()

                if h == prev_hash:
                    same_count += 1
                    if same_count >= 2:
                        stop_reason = "page stopped changing (end of book or navigation failed)"
                        break
                else:
                    same_count = 0

                stem = label_to_stem(label, idx)
                if label is not None and label == prev_label and h != prev_hash:
                    # same page label, different content (spread/reflow) -> suffix
                    n = 2
                    while (cap / f"{stem}_{n}.png").exists() and not args.overwrite:
                        n += 1
                    stem = f"{stem}_{n}"
                target = cap / f"{stem}.png"

                if h != prev_hash:
                    if target.exists() and not args.overwrite:
                        skipped += 1
                        status = "exists"
                    else:
                        target.write_bytes(png)
                        captured += 1
                        status = "saved"
                        if cfg.get("text_selector"):
                            try:
                                txt = frame.locator(cfg["text_selector"]).first.inner_text(timeout=5000)
                                (cap / f"{stem}.txt").write_text(txt, encoding="utf-8")
                            except Exception as e:
                                warnings.append(f"text grab failed at {stem}: {e}")
                    labels_seen.append(label)
                    logf.write(json.dumps({"i": idx, "label": label, "file": target.name, "sha1": h,
                                           "status": status, "url": page.url,
                                           "t": datetime.now().isoformat(timespec="seconds")}) + "\n")
                    logf.flush()
                    if idx % 10 == 0 or args.max:
                        rate = (captured + skipped) / max(time.time() - t0, 1) * 60
                        log(f"{status} {target.name} (label {label!r}) - {captured} saved, {skipped} existed, {rate:.0f}/min")
                idx += 1

                if cfg.get("end_label") and label is not None and str(label) == str(cfg["end_label"]):
                    stop_reason = f"reached end_label {label}"
                    break
                if args.until and label is not None and str(label) == str(args.until):
                    stop_reason = f"reached --until {label}"
                    break

                prev_label, prev_hash = label, h
                # navigate and wait for the page to actually change
                changed = False
                for attempt in range(2):
                    try:
                        go_next(page, frame, cfg)
                    except Exception as e:
                        warnings.append(f"next failed at {stem}: {str(e)[:200]}")
                    deadline = time.time() + cfg["nav_timeout_ms"] / 1000
                    while time.time() < deadline:
                        time.sleep(0.35)
                        if session_lost(page, cfg):
                            break
                        fr = pick_frame(page, cfg.get("frame_url_contains"))
                        if fr is None:
                            continue
                        if cfg.get("label"):
                            lab = read_label(fr, cfg)
                            if lab is not None and lab != prev_label:
                                changed = True
                                break
                        else:
                            try:
                                if hashlib.sha1(shoot(page, fr, cfg, cdp)).hexdigest() != prev_hash:
                                    changed = True
                                    break
                            except Exception:
                                pass
                    if changed or session_lost(page, cfg):
                        break
                if not changed and not session_lost(page, cfg):
                    # label can legitimately repeat (reflowed pages) - only stop if the pixels didn't change either
                    try:
                        fr = pick_frame(page, cfg.get("frame_url_contains"))
                        still_same = fr is not None and hashlib.sha1(shoot(page, fr, cfg, cdp)).hexdigest() == prev_hash
                    except Exception:
                        still_same = False
                    if still_same:
                        stop_reason = f"page stopped changing after {stem} (end of book, or next-page failed)"
                        break
                    warnings.append(f"label did not change after {stem}, but content did")
        except KeyboardInterrupt:
            stop_reason = "stopped by user (Ctrl+C)"
        finally:
            if cdp is not None:
                try:
                    cdp.send("Emulation.clearDeviceMetricsOverride")
                except Exception:
                    pass
            logf.close()

    nums = sorted({int(l) for l in labels_seen if l is not None and str(l).isdigit()})
    gaps = [n for n in range(nums[0], nums[-1] + 1) if n not in set(nums)] if nums else []
    summary = {
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "stop_reason": stop_reason, "saved": captured, "already_existed": skipped,
        "first_label": labels_seen[0] if labels_seen else None,
        "last_label": labels_seen[-1] if labels_seen else None,
        "numeric_range": [nums[0], nums[-1]] if nums else None,
        "numeric_gaps": gaps[:500], "minutes": round((time.time() - t0) / 60, 1),
        "warnings": warnings[-200:],
    }
    (cap / "_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    log(f"Done: {stop_reason}. Saved {captured}, existed {skipped}. Gaps: {len(gaps)}. Summary in {cap / '_summary.json'}")


# ------------------------------------------------------------ sections (EPUB)
#
# The McGraw-Hill "reader-ui" is a reflowable EPUB viewer: the toolbar's "N of M"
# counts EPUB sections (one XHTML file each), not printed pages. Each section is
# rendered into a srcdoc iframe (#clo-iframe) that scrolls. So this mode saves, per
# section: full text (.txt), the section HTML (.html) and ONE full-height screenshot
# (.png, captured by growing the emulated viewport until the iframe no longer scrolls,
# then clipping the iframe in chunks and stitching them). Printed page numbers come
# from the EPUB pagebreak markers and are indexed in <book>/sections.json.

SECTION_READY_JS = r"""
([prevBase, needImages]) => {
  if (document.readyState !== 'complete' || !document.body) return false;
  const base = document.querySelector('base');
  if (prevBase && base && base.href === prevBase) return false;
  if (document.fonts && document.fonts.status !== 'loaded') return false;
  if (needImages && ![...document.images].every(i => i.complete)) return false;
  const MJ = window.MathJax;
  if (MJ && MJ.Hub && MJ.Hub.queue && (MJ.Hub.queue.pending || MJ.Hub.queue.running)) return false;
  const msg = document.getElementById('MathJax_Message');
  if (msg && getComputedStyle(msg).display !== 'none' && msg.innerText.trim()) return false;
  return true;
}
"""

SECTION_INFO_JS = r"""
() => {
  const de = document.documentElement, b = document.body;
  const base = document.querySelector('base');
  const h = document.querySelector('h1, h2, h3, h4');
  const isMarker = e => e.getAttribute('role') === 'doc-pagebreak'
    || /pagebreak/.test(e.getAttribute('epub:type') || '')
    || /^page[_+\-]?([ivxlcdm]+|\d+)$/i.test(e.id || '');
  const markers = [...document.querySelectorAll('[role=doc-pagebreak], [id]')].filter(isMarker)
    .filter((e, i, a) => a.indexOf(e) === i)
    .map(e => {
      const raw = (e.getAttribute('aria-label') || e.getAttribute('title') || e.innerText || e.id || '').trim();
      const m = raw.match(/([ivxlcdm]+|\d+)\s*$/i) || (e.id || '').match(/([ivxlcdm]+|\d+)$/i);
      return { id: e.id || null, text: raw.slice(0, 40), page: m ? m[1] : null,
               y: Math.round(e.getBoundingClientRect().top + scrollY) };
    });
  return { base: base ? base.href : null, title: document.title,
           heading: h ? h.innerText.trim().replace(/\s+/g, ' ').slice(0, 200) : null,
           scrollH: Math.max(de.scrollHeight, b ? b.scrollHeight : 0), clientH: de.clientHeight,
           textLen: b ? b.innerText.length : 0, imgs: document.images.length, markers };
}
"""

# overlays drawn on top of the content (read-aloud / AI buttons, alert banners)
HIDE_OVERLAYS_CSS = ("reader-core-epub-controls, .epub-alerts, reader-core-concept-navigator,"
                     " mat-tooltip-component, .mat-mdc-tooltip, .mdc-tooltip"
                     " { display: none !important; }")


def read_indicator(page, cfg):
    try:
        txt = page.locator(cfg["indicator_selector"]).first.inner_text(timeout=2000)
        m = re.search(r"(\d+)\s*of\s*(\d+)", txt)
        return (int(m.group(1)), int(m.group(2))) if m else (None, None)
    except Exception:
        return None, None


def content_frame(page, cfg):
    try:
        el = page.query_selector(cfg["content_iframe_selector"])
        return el.content_frame() if el else None
    except Exception:
        return None


def frame_base(frame):
    try:
        return frame.evaluate("() => (document.querySelector('base') || {}).href || location.href")
    except Exception:
        return None


def set_metrics(cdp, w, h, dsf):
    cdp.send("Emulation.setDeviceMetricsOverride",
             {"width": int(w), "height": int(h), "deviceScaleFactor": dsf, "mobile": False})


def hide_overlays(page):
    page.evaluate("""css => { let s = document.getElementById('mhcap-hide');
        if (!s) { s = document.createElement('style'); s.id = 'mhcap-hide'; document.head.appendChild(s); }
        s.textContent = css; }""", HIDE_OVERLAYS_CSS)


def wait_section_ready(page, cfg, prev_base, need_images):
    """Wait for the content iframe to hold a new, fully rendered section. Returns the frame."""
    deadline = time.time() + cfg["ready_timeout_ms"] / 1000
    fr = None
    while time.time() < deadline:
        fr = content_frame(page, cfg)
        if fr is not None:
            try:
                if fr.evaluate(SECTION_READY_JS, [prev_base, need_images]):
                    return fr, True
            except Exception:
                pass
        time.sleep(0.3)
    return fr, False


DIMS_JS = ("() => [document.documentElement.clientHeight,"
           " Math.max(document.documentElement.scrollHeight, document.body.scrollHeight)]")


def grab_box(cdp, box, chunk):
    """Capture a CSS-px box of the page in chunk-high clips and stitch them into one image."""
    from io import BytesIO
    from PIL import Image
    x, y, w, h = box
    parts, off = [], 0
    while off < h:
        chh = min(chunk, h - off)
        data = cdp.send("Page.captureScreenshot", {
            "format": "png", "fromSurface": True, "captureBeyondViewport": False,
            "clip": {"x": x, "y": y + off, "width": w, "height": chh, "scale": 1}})["data"]
        parts.append(Image.open(BytesIO(base64.b64decode(data))).convert("RGB"))
        off += chh
    if len(parts) == 1:
        return parts[0]
    img = Image.new("RGB", (max(p.width for p in parts), sum(p.height for p in parts)), "white")
    yy = 0
    for p in parts:
        img.paste(p, (0, yy))
        yy += p.height
    return img


def shoot_tall_section(page, cdp, cfg, base_w, dsf, chrome_h, warns):
    """Sections too tall for one image (the Index is ~90,000 CSS px): use a viewport
    max_part_css tall, scroll the iframe one viewport at a time, save each as a part.
    The last scroll is clamped by the browser, so its already-seen top is cropped off."""
    sel = cfg["content_iframe_selector"]
    part_h = int(cfg.get("max_part_css", 20000))
    set_metrics(cdp, base_w, int(chrome_h + part_h), dsf)
    time.sleep(0.8)
    fr = content_frame(page, cfg)
    ch, sh = fr.evaluate(DIMS_JS)
    ib = page.locator(sel).first.bounding_box()
    box = (round(ib["x"]), round(ib["y"]), round(ib["width"]), round(ib["height"]))
    imgs, starts, off = [], [], 0
    while off < sh:
        fr.evaluate("y => window.scrollTo(0, y)", off)
        time.sleep(0.6)
        _, ok = wait_section_ready(page, cfg, None, True)
        if not ok:
            warns.append(f"images/math not settled for part starting at {off}")
        time.sleep(cfg.get("settle_ms", 400) / 1000)
        real = fr.evaluate("() => Math.round(scrollY)")
        img = grab_box(cdp, box, int(cfg.get("chunk_css_px", 4000)))
        skip = off - real
        if skip > 0:
            img = img.crop((0, round(skip * dsf), img.width, img.height))
        imgs.append(img)
        starts.append(off)
        off += ch
    fr.evaluate("() => window.scrollTo(0, 0)")
    time.sleep(0.3)
    info = fr.evaluate(SECTION_INFO_JS)
    info["capture_method"] = "parts"
    info["part_starts_css"] = starts
    info["css_box"] = list(box[:3]) + [sh]
    info["png_size"] = [imgs[0].width, sum(i.height for i in imgs)]
    return imgs, info


def shoot_section(page, cdp, cfg, base_w, base_h, dsf):
    """Grow the viewport until the content iframe shows the whole section, capture the
    iframe in chunks, stitch. Returns ([PIL images], info dict, warnings) - one image,
    or several parts for sections taller than max_part_css."""
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    warns = []
    sel = cfg["content_iframe_selector"]
    fr = content_frame(page, cfg)
    fr.evaluate("() => window.scrollTo(0, 0)")
    page.evaluate("() => window.scrollTo(0, 0)")
    info = fr.evaluate(SECTION_INFO_JS)
    content_h = info["scrollH"]
    ib = page.locator(sel).first.bounding_box()
    chrome_h = base_h - ib["height"]              # toolbar etc. above/below the iframe
    if content_h > int(cfg.get("max_part_css", 20000)):
        imgs, info = shoot_tall_section(page, cdp, cfg, base_w, dsf, chrome_h, warns)
        set_metrics(cdp, base_w, base_h, dsf)
        return imgs, info, warns
    target = max(base_h, int(chrome_h + content_h + 2))
    dims_js = DIMS_JS
    grown = False
    for _ in range(4):
        set_metrics(cdp, base_w, target, dsf)
        time.sleep(0.5)
        fr = content_frame(page, cfg)
        ch, sh = fr.evaluate(dims_js)
        if sh <= ch + 1:
            grown = True
            break
        target += sh - ch + 2                     # content grew with the viewport (vh units etc.)
    # lazy images below the old fold start loading now
    fr2, ok = wait_section_ready(page, cfg, None, True)
    if not ok:
        warns.append("images/math not settled before capture")
    time.sleep(cfg.get("settle_ms", 400) / 1000)
    fr = content_frame(page, cfg)
    ch, sh = fr.evaluate(dims_js)
    if sh > ch + 1:
        grown = False
    fr.evaluate("() => window.scrollTo(0, 0)")
    info = fr.evaluate(SECTION_INFO_JS)           # marker positions at the final layout
    ib = page.locator(sel).first.bounding_box()
    x, y, w, h = round(ib["x"]), round(ib["y"]), round(ib["width"]), round(ib["height"])

    def grab(cy, chh):
        return grab_box(cdp, (x, cy, w, chh), chh)

    parts = []
    if grown:
        info["capture_method"] = "grown"
        parts.append(grab_box(cdp, (x, y, w, h), int(cfg.get("chunk_css_px", 4000))))
    else:
        # fallback: scroll the iframe a viewport at a time and stitch; the last slice is
        # taken at max scroll and only its unseen bottom part is kept (no repeated seam)
        info["capture_method"] = "scroll-stitch"
        warns.append(f"iframe still scrolls after growing ({sh} > {ch}); used scroll-and-stitch")
        off = 0
        while off < sh:
            fr.evaluate("y => window.scrollTo(0, y)", off)
            time.sleep(0.35)
            real = fr.evaluate("() => Math.round(scrollY)")
            img = grab(y, h)
            skip = off - real                     # >0 when the browser clamped the last scroll
            if skip > 0:
                img = img.crop((0, round(skip * dsf), img.width, img.height))
            parts.append(img)
            off += h
        fr.evaluate("() => window.scrollTo(0, 0)")
    if len(parts) == 1:
        img = parts[0]
    else:
        img = Image.new("RGB", (max(p.width for p in parts), sum(p.height for p in parts)), "white")
        yy = 0
        for p in parts:
            img.paste(p, (0, yy))
            yy += p.height
    info["css_box"] = [x, y, w, h]
    info["png_size"] = [img.width, img.height]
    set_metrics(cdp, base_w, base_h, dsf)
    return [img], info, warns


ROMAN = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}


def roman_to_int(r):
    total, prev = 0, 0
    for ch in reversed(r.lower()):
        v = ROMAN[ch]
        total = total - v if v < prev else total + v
        prev = max(prev, v)
    return total


def normalize_markers(markers):
    """Page labels from the marker text/aria-label. Ranges ('356 through 357', 'Page 361 -
    Page 362') become page=first + page_end=last. Markers are sorted by position. Returns
    (markers, pages) where pages lists every printed page the section covers, in order."""
    pages = []
    for m in markers:
        nums = re.findall(r"\b([ivxlcdm]+|\d+)\b", m.get("text") or "", re.I)
        if not nums:
            nums = re.findall(r"([ivxlcdm]+|\d+)(?=$|-)", m.get("id") or "", re.I)
        m.pop("page_end", None)
        m["page"] = nums[0] if nums else None
        if len(nums) > 1 and nums[-1] != nums[0]:
            m["page_end"] = nums[-1]
    markers.sort(key=lambda m: (m.get("png_part", 1), m["y"]))
    for m in markers:
        first, last = m.get("page"), m.get("page_end") or m.get("page")
        if not first:
            continue
        if first.isdigit() and last.isdigit() and 0 <= int(last) - int(first) < 20:
            span = [str(x) for x in range(int(first), int(last) + 1)]
        elif not first.isdigit() and not last.isdigit():
            lo, hi = roman_to_int(first), roman_to_int(last)
            span = [first] if hi <= lo else [first, last]
        else:
            span = [first, last] if last != first else [first]
        for pg in span:
            if pg not in pages:
                pages.append(pg)
    return markers, pages


def to_ranges(nums):
    out, start, prev = [], None, None
    for x in nums:
        if start is None:
            start = prev = x
        elif x == prev + 1:
            prev = x
        else:
            out.append(f"{start}-{prev}" if prev != start else str(start))
            start = prev = x
    if start is not None:
        out.append(f"{start}-{prev}" if prev != start else str(start))
    return out


def load_sections_index(book):
    p = book / "sections.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"book": book.name, "total": None, "device_scale_factor": None, "sections": {}}


def save_sections_index(book, idx):
    p = book / "sections.json"
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(idx, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def open_reader(pw, args, cfg, book):
    """Returns (context_or_browser, page)."""
    if args.headless:
        prof = Path(args.profile).resolve()
        vw, vh = cfg["viewport"]
        try:
            ctx = pw.chromium.launch_persistent_context(
                str(prof), channel="chrome", headless=True, viewport={"width": vw, "height": vh},
                args=["--disable-background-timer-throttling", "--disable-renderer-backgrounding"])
        except Exception as e:
            sys.exit("Could not start headless Chrome on the capture profile. If the visible capture "
                     f"window is still open, close it first (the profile is locked).\n{str(e)[:400]}")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        return ctx, page
    browser = connect(pw, args.cdp)
    page = find_reader_page(browser, cfg["page_url_contains"])
    page.bring_to_front()
    return browser, page


def goto_section_url(page, cfg, url, cap):
    log(f"Opening {url}")
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    deadline = time.time() + 60
    while time.time() < deadline:
        if session_lost(page, cfg):
            break
        n, total = read_indicator(page, cfg)
        if n:
            return n, total
        time.sleep(1)
    try:
        page.screenshot(path=str(cap / "_login_check.png"))
    except Exception:
        pass
    sys.exit(f"Reader did not load (url now {page.url}). The session is probably not logged in; "
             f"see {cap / '_login_check.png'}.")


def cmd_sections(args):
    book = book_dir(args)
    cap = book / "captures"
    cap.mkdir(parents=True, exist_ok=True)
    cfg = load_config(book)
    idx = load_sections_index(book)
    dsf = cfg.get("device_scale_factor") or 1
    idx["device_scale_factor"] = dsf
    logf = open(cap / "_log.jsonl", "a", encoding="utf-8")
    saved, skipped, warnings = 0, 0, []
    stop_reason = "reached --to"
    first_n = last_n = None
    t0 = time.time()

    with sync_playwright() as pw:
        handle, page = open_reader(pw, args, cfg, book)
        cdp = page.context.new_cdp_session(page)
        try:
            # get to the start section: open the nearest known section URL at or before --from
            known = {int(k): v.get("url") for k, v in idx["sections"].items() if v.get("url")}
            n, total = read_indicator(page, cfg)
            if args.headless:
                cands = [k for k in known if k <= args.start]
                url = known[max(cands)] if cands else cfg["start_url"]
                n, total = goto_section_url(page, cfg, url, cap)
            # visible window: never reload by URL (the reader session may not survive it);
            # the loop just clicks Next until it reaches --from
            if n is None:
                sys.exit("Could not read the 'N of M' indicator. Is the eBook open in the capture window?")
            if n > args.start:
                sys.exit(f"Reader is at section {n}, past --from {args.start}. Go back to section "
                         f"{args.start} or earlier in the reader, or use --from {n}.")
            log(f"Reader at section {n} of {total}; capturing {args.start}..{args.to or total}")
            idx["total"] = total
            if args.headless:
                vw, vh = cfg["viewport"]
            else:
                vw, vh = page.evaluate("[innerWidth, innerHeight]")
            set_metrics(cdp, vw, vh, dsf)
            end = min(args.to or total, total)
            prev_base = None
            while True:
                if session_lost(page, cfg):
                    stop_reason = f"session lost (url {page.url})"
                    break
                hide_overlays(page)
                fr, ok = wait_section_ready(page, cfg, None, False)
                if fr is None:
                    stop_reason = "content iframe not found"
                    break
                if not ok:
                    warnings.append(f"ready timeout at section {n}")
                base = frame_base(fr)
                if n >= args.start:
                    stem = f"s{n:04d}"
                    files = [cap / f"{stem}.{e}" for e in ("png", "txt", "html")]
                    png_there = files[0].exists() or (cap / f"{stem}_part01.png").exists()
                    if (png_there or args.text_only) and all(f.exists() for f in files[1:])                             and not args.overwrite and str(n) in idx["sections"]:
                        skipped += 1
                        status = "exists"
                    else:
                        request_pause(cfg)
                        if args.text_only:
                            imgs, w = [], []
                            info = content_frame(page, cfg).evaluate(SECTION_INFO_JS)
                            info["capture_method"] = "text-only"
                            info["css_box"], info["png_size"] = [0, 0, 0, info["scrollH"]], None
                        else:
                            imgs, info, w = shoot_section(page, cdp, cfg, vw, vh, dsf)
                        fr = content_frame(page, cfg)
                        text = fr.evaluate("() => document.body.innerText")
                        html = fr.content()
                        # guard: the section must not have changed under us
                        n_after, _ = read_indicator(page, cfg)
                        if n_after != n or frame_base(fr) != base or info["base"] != base:
                            warnings.append(f"{stem}: section changed during capture "
                                            f"(indicator {n}->{n_after}); nothing saved")
                            stop_reason = (f"section changed during capture of {stem} - is someone "
                                           f"using the reader window?")
                            break
                        warnings += [f"{stem}: {x}" for x in w]
                        if not imgs:
                            png_files = []
                        elif len(imgs) == 1:
                            png_files = [files[0].name]
                        else:
                            png_files = [f"{stem}_part{k + 1:02d}.png" for k in range(len(imgs))]
                        for im, fn in zip(imgs, png_files):
                            im.save(cap / fn, optimize=False, compress_level=6)
                        del imgs
                        files[1].write_text(text, encoding="utf-8")
                        files[2].write_text(html, encoding="utf-8")
                        starts = info.get("part_starts_css") or [0]
                        for mk in info["markers"]:
                            k = max(i for i, st in enumerate(starts) if st <= max(mk["y"], 0))
                            if png_files:
                                mk["png_y"] = round((mk["y"] - starts[k]) * dsf)
                            if len(starts) > 1:
                                mk["png_part"] = k + 1
                        info["markers"], pages = normalize_markers(info["markers"])
                        idx["sections"][str(n)] = {
                            "file": stem, "url": page.url, "xhtml": (info["base"] or "").split("/OPS/")[-1],
                            "title": info["title"], "heading": info["heading"], "pages": pages,
                            "markers": info["markers"], "text_chars": len(text), "images": info["imgs"],
                            "css_height": info["css_box"][3], "png_size": info["png_size"],
                            "png_files": png_files, "capture_method": info.get("capture_method"),
                            "captured_at": datetime.now().isoformat(timespec="seconds")}
                        save_sections_index(book, idx)
                        saved += 1
                        status = "saved"
                        base = frame_base(content_frame(page, cfg))
                    first_n = first_n or n
                    last_n = n
                    logf.write(json.dumps({"section": n, "file": f"{stem}.png", "status": status, "url": page.url,
                                           "t": datetime.now().isoformat(timespec="seconds")}) + "\n")
                    logf.flush()
                    if status == "saved" or n % 10 == 0:
                        e = idx["sections"].get(str(n), {})
                        rate = (saved + skipped) / max(time.time() - t0, 1) * 60
                        log(f"{status} {stem} {e.get('png_size')} pages {e.get('pages')} "
                            f"'{(e.get('heading') or e.get('title') or '')[:50]}' - {saved} saved, {rate:.1f}/min")
                if n >= end:
                    stop_reason = "end of book" if n >= total else f"reached section {end}"
                    break
                if args.max and saved + skipped >= args.max:
                    stop_reason = f"--max {args.max} reached"
                    break
                # next section
                if n < args.start:
                    request_pause(cfg)
                new_n = None
                for attempt in range(2):
                    try:
                        if args.text_only:
                            # no rendering needed: a DOM click works even when Chrome isn't painting
                            page.locator(cfg["next_selector"]).first.evaluate("el => el.click()", timeout=5000)
                        else:
                            page.locator(cfg["next_selector"]).first.click(timeout=5000)
                            # park the pointer away from the toolbar so no hover tooltip is drawn
                            page.mouse.move(random.randint(5, 60), vh - random.randint(5, 40))
                    except Exception as e:
                        warnings.append(f"next click failed at section {n}: {str(e)[:150]}")
                    deadline = time.time() + cfg["nav_timeout_ms"] / 1000
                    while time.time() < deadline and not session_lost(page, cfg):
                        time.sleep(0.3)
                        m, _ = read_indicator(page, cfg)
                        if m and m != n:
                            fr = content_frame(page, cfg)
                            if fr is not None and frame_base(fr) != base:
                                new_n = m
                                break
                    if new_n or session_lost(page, cfg):
                        break
                if not new_n:
                    stop_reason = stop_reason if session_lost(page, cfg) else f"next did not advance after section {n}"
                    if session_lost(page, cfg):
                        stop_reason = f"session lost (url {page.url})"
                    break
                if new_n != n + 1:
                    warnings.append(f"jumped from section {n} to {new_n}")
                n = new_n
        except KeyboardInterrupt:
            stop_reason = "stopped by user (Ctrl+C)"
        finally:
            try:
                cdp.send("Emulation.clearDeviceMetricsOverride")
            except Exception:
                pass
            logf.close()
            if args.headless:
                handle.close()

    secs = idx["sections"]
    have = sorted(int(k) for k in secs)
    missing = [k for k in range(1, (idx.get("total") or 0) + 1) if k not in set(have)]
    nums = sorted({int(p) for s in secs.values() for p in s.get("pages", []) if p.isdigit()})
    gaps = [p for p in range(nums[0], nums[-1] + 1) if p not in set(nums)] if nums else []
    summary = {
        "finished_at": datetime.now().isoformat(timespec="seconds"), "mode": "sections",
        "headless": bool(args.headless), "range": [args.start, args.to], "stop_reason": stop_reason,
        "saved": saved, "already_existed": skipped, "first_section": first_n, "last_section": last_n,
        "sections_indexed": len(have), "sections_total": idx.get("total"),
        "sections_missing": to_ranges(missing),
        "printed_page_range": [nums[0], nums[-1]] if nums else None,
        "numeric_gaps": gaps[:500], "minutes": round((time.time() - t0) / 60, 1),
        "warnings": warnings[-200:],
    }
    (cap / "_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    with open(cap / "_runs.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(summary) + "\n")
    log(f"Done: {stop_reason}. Saved {saved}, existed {skipped}. Summary in {cap / '_summary.json'}")


def cmd_reindex(args):
    """Re-derive printed page labels in sections.json from the stored marker labels."""
    book = book_dir(args)
    idx = load_sections_index(book)
    changed = 0
    for k, s in idx["sections"].items():
        before = list(s.get("pages", []))
        s["markers"], s["pages"] = normalize_markers(s.get("markers", []))
        changed += s["pages"] != before
    save_sections_index(book, idx)
    nums = sorted({int(p) for s in idx["sections"].values() for p in s["pages"] if p.isdigit()})
    gaps = [p for p in range(nums[0], nums[-1] + 1) if p not in set(nums)] if nums else []
    log(f"Reindexed {len(idx['sections'])} sections ({changed} changed). Printed pages "
        f"{nums[0] if nums else None}-{nums[-1] if nums else None}, gaps: {to_ranges(gaps)}")


# ------------------------------------------------------------------ recapture
#
# Targeted re-shoots of sections already captured:
#   wide  - tables in div.scrobile_container scroll sideways and lose columns at the
#           reader's 1200px width. Pin the body to its current width (text layout is
#           unchanged), let the containers overflow visibly, widen the iframe and its
#           ancestors plus the viewport until nothing scrolls sideways, then shoot.
#   paged - one image per printed page (cut at the pagebreak markers), each chunk under
#           max_chunk_css, for sections too tall to shoot whole (the Index).
# Navigation only clicks Previous/Next in the live reader (never reloads by URL).

TABLE_EXTENT_JS = r"""
() => {
  const de = document.documentElement;
  let right = 0, clipped = 0;
  for (const c of document.querySelectorAll('.scrobile_container')) {
    const r = c.getBoundingClientRect();
    right = Math.max(right, r.left + scrollX + c.scrollWidth);
    for (const t of c.querySelectorAll('table, img, figure')) {
      right = Math.max(right, t.getBoundingClientRect().right + scrollX);
    }
    if (getComputedStyle(c).overflowX !== 'visible' && c.scrollWidth > c.clientWidth + 1) clipped++;
  }
  return { clientW: de.clientWidth, scrollW: de.scrollWidth, right: Math.ceil(right), clipped,
           containers: document.querySelectorAll('.scrobile_container').length };
}
"""


def walk_to(page, cfg, target, warnings):
    """Click Previous/Next, with a pause between clicks, until the reader shows section `target`."""
    n, _ = read_indicator(page, cfg)
    while n != target:
        if session_lost(page, cfg):
            raise RuntimeError(f"session lost at section {n} (url {page.url})")
        sel = cfg.get("prev_selector", "#previous-button") if n > target else cfg["next_selector"]
        base = frame_base(content_frame(page, cfg))
        request_pause(cfg)
        page.locator(sel).first.click(timeout=5000)
        page.mouse.move(random.randint(5, 60), page.viewport_size["height"] - 20 if page.viewport_size else 600)
        deadline = time.time() + cfg["nav_timeout_ms"] / 1000
        new = None
        while time.time() < deadline:
            time.sleep(0.3)
            m, _ = read_indicator(page, cfg)
            if m and m != n:
                fr = content_frame(page, cfg)
                if fr is not None and frame_base(fr) != base:
                    new = m
                    break
        if new is None:
            raise RuntimeError(f"navigation stuck at section {n}")
        n = new
        if n % 25 == 0:
            log(f"  walking... at section {n}, target {target}")
    return n


def widen_for_tables(page, cdp, cfg, base_w, base_h, dsf):
    """Returns (new viewport width, details) with every scrobile_container fully visible,
    or (None, details) when nothing overflows at the normal width."""
    fr = content_frame(page, cfg)
    before = fr.evaluate(TABLE_EXTENT_JS)
    body_w = fr.evaluate("() => Math.round(document.body.getBoundingClientRect().width)")
    margin = fr.evaluate("() => Math.round(document.body.getBoundingClientRect().left)")
    fr.evaluate("""([bw]) => { let s = document.getElementById('mhcap-wide');
        if (!s) { s = document.createElement('style'); s.id = 'mhcap-wide'; document.head.appendChild(s); }
        s.textContent = `body { width: ${bw}px !important; max-width: ${bw}px !important; }
          .scrobile_container { overflow: visible !important; }`; }""", [body_w])
    time.sleep(0.4)
    ext = fr.evaluate(TABLE_EXTENT_JS)
    need = max(ext["right"], ext["scrollW"]) + margin
    det = {"before": before, "body_w": body_w, "need_w": need}
    if need <= ext["clientW"] + 1 and not before["clipped"]:
        return None, det
    ib = page.locator(cfg["content_iframe_selector"]).first.bounding_box()
    vw = int(max(base_w, need + 2 * ib["x"] + 20))
    page.evaluate("""([w]) => { let s = document.getElementById('mhcap-wide-top');
        if (!s) { s = document.createElement('style'); s.id = 'mhcap-wide-top'; document.head.appendChild(s); }
        s.textContent = `div.rdrx-content-container, div.epub-viewer-container, div.spliter-container,
          #main-iframe, #clo-iframe { width: ${w}px !important; max-width: none !important; }`; }""", [need])
    set_metrics(cdp, vw, base_h, dsf)
    time.sleep(0.8)
    fr = content_frame(page, cfg)
    after = fr.evaluate(TABLE_EXTENT_JS)
    det.update({"viewport_w": vw, "after": after,
                "iframe_w": round(page.locator(cfg["content_iframe_selector"]).first.bounding_box()["width"])})
    return vw, det


def unwiden(page, cdp, base_w, base_h, dsf):
    page.evaluate("() => { const s = document.getElementById('mhcap-wide-top'); if (s) s.remove(); }")
    set_metrics(cdp, base_w, base_h, dsf)
    time.sleep(0.5)


def shoot_by_pages(page, cdp, cfg, base_w, base_h, dsf, max_chunk_css, warns):
    """One image per printed page, cut at the pagebreak markers (content above the first
    marker joins the first page); pages taller than max_chunk_css are split further.
    Returns (list of (label, image, css_start, css_end), info)."""
    sel = cfg["content_iframe_selector"]
    fr = content_frame(page, cfg)
    fr.evaluate("() => window.scrollTo(0, 0)")
    info = fr.evaluate(SECTION_INFO_JS)
    markers, _ = normalize_markers(info["markers"])
    H = info["scrollH"]
    starts = [0] + [m["y"] for m in markers[1:]]
    ends = starts[1:] + [H]
    segs = []
    for m, a, b in zip(markers, starts, ends):
        label = m["page"] + (f"-{m['page_end']}" if m.get("page_end") else "")
        n_chunks = max(1, -(-(b - a) // max_chunk_css))
        step = -(-(b - a) // n_chunks)
        for c in range(n_chunks):
            segs.append((label if n_chunks == 1 else f"{label}_{c + 1}", a + c * step, min(b, a + (c + 1) * step)))
    tallest = max(e - s for _, s, e in segs)
    ib = page.locator(sel).first.bounding_box()
    chrome_h = base_h - ib["height"]
    set_metrics(cdp, base_w, int(chrome_h + tallest + 2), dsf)
    time.sleep(0.8)
    fr = content_frame(page, cfg)
    ib = page.locator(sel).first.bounding_box()
    x, y, w = round(ib["x"]), round(ib["y"]), round(ib["width"])
    out = []
    for label, s, e in segs:
        fr.evaluate("v => window.scrollTo(0, v)", s)
        time.sleep(0.5)
        _, ok = wait_section_ready(page, cfg, None, True)
        if not ok:
            warns.append(f"images/math not settled for page {label}")
        time.sleep(cfg.get("settle_ms", 400) / 1000)
        real = fr.evaluate("() => Math.round(scrollY)")
        off = s - real                           # >0 when the browser clamps the last scroll
        img = grab_box(cdp, (x, y + off, w, e - s), int(cfg.get("chunk_css_px", 4000)))
        out.append((label, img, s, e))
    fr.evaluate("() => window.scrollTo(0, 0)")
    info["markers"] = markers
    return out, info


def cmd_recapture(args):
    book = book_dir(args)
    cap = book / "captures"
    old = cap / "_replaced"
    old.mkdir(exist_ok=True)
    cfg = load_config(book)
    idx = load_sections_index(book)
    dsf = cfg.get("device_scale_factor") or 1
    wide = [int(x) for x in args.wide.split(",") if x] if args.wide else []
    paged = [int(x) for x in args.paged.split(",") if x] if args.paged else []
    todo = sorted(set(wide) | set(paged), reverse=True)
    results, warnings = [], []
    t0 = time.time()
    with sync_playwright() as pw:
        browser = connect(pw, args.cdp)
        page = find_reader_page(browser, cfg["page_url_contains"])
        page.bring_to_front()
        cdp = page.context.new_cdp_session(page)
        vw, vh = page.evaluate("[innerWidth, innerHeight]")
        set_metrics(cdp, vw, vh, dsf)
        n, total = read_indicator(page, cfg)
        # walk in whichever direction reaches the targets with the fewest clicks
        if todo and n is not None and abs(n - min(todo)) < abs(n - max(todo)):
            todo.reverse()
        log(f"Reader at {n} of {total}; re-capturing {todo}")
        try:
            for k in todo:
                walk_to(page, cfg, k, warnings)
                hide_overlays(page)
                fr, ok = wait_section_ready(page, cfg, None, False)
                base = frame_base(fr)
                stem = f"s{k:04d}"
                entry = idx["sections"][str(k)]
                w_log = []
                request_pause(cfg)
                if k in paged:
                    shots, info = shoot_by_pages(page, cdp, cfg, vw, vh, dsf, args.max_chunk_css, w_log)
                    set_metrics(cdp, vw, vh, dsf)
                    method, det = "paged", {"chunks": len(shots)}
                else:
                    new_vw, det = widen_for_tables(page, cdp, cfg, vw, vh, dsf)
                    if new_vw is None:
                        results.append({"section": k, "status": "no overflow at 1200px - kept original PNG", **det})
                        log(f"{stem}: tables already fit ({det['need_w']}px) - original kept")
                        continue
                    imgs, info, w_log = shoot_section(page, cdp, cfg, new_vw, vh, dsf)
                    check = content_frame(page, cfg).evaluate(TABLE_EXTENT_JS)
                    unwiden(page, cdp, vw, vh, dsf)
                    shots = [("", imgs[0], 0, info["css_box"][3])]
                    method = "wide"
                    det["check_at_capture_scale"] = check
                    if check["right"] > check["clientW"] + 1 or check["scrollW"] > check["clientW"] + 1:
                        w_log.append(f"table still wider than iframe ({check['right']} > {check['clientW']})")
                n_after, _ = read_indicator(page, cfg)
                if n_after != k or frame_base(content_frame(page, cfg)) != base:
                    raise RuntimeError(f"section changed during re-capture of {stem}")
                # keep the old images, write the new ones
                prev_files = entry.get("png_files") or ([f"{stem}.png"] if (cap / f"{stem}.png").exists() else [])
                for fn in prev_files:
                    if (cap / fn).exists():
                        (cap / fn).replace(old / fn)
                if method == "paged":
                    names = [f"{stem}_p{lab}.png" for lab, *_ in shots]
                else:
                    names = [f"{stem}.png"]
                for (lab, im, s, e), fn in zip(shots, names):
                    im.save(cap / fn, compress_level=6)
                starts = [s for _, _, s, _ in shots]
                for mk in info["markers"]:
                    p = max(i for i, st in enumerate(starts) if st <= max(mk["y"], 0))
                    mk["png_y"] = round((mk["y"] - starts[p]) * dsf)
                    if len(names) > 1:
                        mk["png_part"] = p + 1
                    else:
                        mk.pop("png_part", None)
                info["markers"], pages = normalize_markers(info["markers"])
                entry.update({"markers": info["markers"], "pages": pages, "png_files": names,
                              "png_size": [shots[0][1].width, sum(im.height for _, im, _, _ in shots)],
                              "capture_method": method, "css_height": info["scrollH"],
                              "recaptured_at": datetime.now().isoformat(timespec="seconds")})
                if method == "paged":
                    entry["png_pages"] = {fn: lab for (lab, *_), fn in zip(shots, names)}
                else:
                    entry["recapture_widths"] = {"iframe_css_w": det.get("iframe_w"), "need_w": det.get("need_w")}
                save_sections_index(book, idx)
                warnings += [f"{stem}: {x}" for x in w_log]
                sizes = [f"{im.width}x{im.height}" for _, im, _, _ in shots]
                results.append({"section": k, "status": f"re-captured ({method})", "files": names,
                                "sizes": sizes, "warnings": w_log, **det})
                log(f"{stem}: {method} -> {len(names)} file(s) {sizes[:3]}{'...' if len(sizes) > 3 else ''} {w_log}")
        except Exception as e:
            results.append({"error": str(e)[:300]})
            log(f"STOPPED: {e}")
        finally:
            try:
                page.evaluate("() => { const s = document.getElementById('mhcap-wide-top'); if (s) s.remove(); }")
                cdp.send("Emulation.clearDeviceMetricsOverride")
            except Exception:
                pass
    out = {"finished_at": datetime.now().isoformat(timespec="seconds"),
           "minutes": round((time.time() - t0) / 60, 1), "results": results, "warnings": warnings}
    (cap / "_recapture.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    log(f"Done in {out['minutes']} min. Results in {cap / '_recapture.json'}")


# ------------------------------------------------------------------------ pdf


def cmd_pdf(args):
    import img2pdf
    book = book_dir(args)
    cap = book / "captures"
    if (book / "sections.json").exists() and list(cap.glob("s[0-9][0-9][0-9][0-9].png")):
        return pdf_from_sections(args, book, cap, img2pdf)
    order, seen = [], set()
    logp = cap / "_log.jsonl"
    if logp.exists():
        for line in logp.read_text(encoding="utf-8").splitlines():
            try:
                f = json.loads(line)["file"]
            except Exception:
                continue
            if f not in seen and (cap / f).exists():
                seen.add(f)
                order.append(cap / f)
    if not order:
        order = sorted(cap.glob("*.png"))
    out = book / f"{book.name}.pdf"
    with open(out, "wb") as fh:
        fh.write(img2pdf.convert([str(p) for p in order]))
    log(f"Wrote {out} ({len(order)} pages)")


def pdf_from_sections(args, book, cap, img2pdf):
    """One PDF page per printed page where possible: each tall section PNG is cut at its
    pagebreak markers, and any piece still taller than max_aspect x width is split again."""
    from io import BytesIO
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    idx = load_sections_index(book)
    max_aspect = 2.0
    pages, used = [], 0
    for k in sorted(int(k) for k in idx["sections"]):
        if args.last_section and k > args.last_section:
            continue                      # e.g. Index / text-alternative sections: text-only by rule
        s = idx["sections"][str(k)]
        files = s.get("png_files") or [f"{s['file']}.png"]
        used += any((cap / fn).exists() for fn in files)
        for part, fn in enumerate(files, 1):
            png = cap / fn
            if not png.exists():
                continue
            img = Image.open(png).convert("RGB")
            mks = [m for m in s.get("markers", []) if len(files) == 1 or m.get("png_part") == part]
            cuts = []
            for c in sorted({m["png_y"] for m in mks if 40 < m["png_y"] < img.height - 40}):
                if c - (cuts[-1] if cuts else 0) >= 400:      # stacked markers (Index header) -> no slivers
                    cuts.append(c)
            bounds = [0] + cuts + [img.height]
            for a, b in zip(bounds, bounds[1:]):
                step = int(img.width * max_aspect)
                for y0 in range(a, b, step):
                    piece = img.crop((0, y0, img.width, min(b, y0 + step)))
                    if piece.height < 20:
                        continue
                    buf = BytesIO()
                    piece.save(buf, format="JPEG", quality=88)
                    pages.append(buf.getvalue())
    out = book / f"{book.name}.pdf"
    layout = img2pdf.get_layout_fun((img2pdf.in_to_pt(8.5), None))
    with open(out, "wb") as fh:
        fh.write(img2pdf.convert(pages, layout_fun=layout))
    log(f"Wrote {out} ({len(pages)} PDF pages from {used} sections)")


# ----------------------------------------------------------------------- main


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("recon", "capture", "sections", "reindex", "recapture", "pdf"):
        p = sub.add_parser(name)
        p.add_argument("--book", required=True, help="folder for this book (created if missing)")
        p.add_argument("--cdp", default=DEFAULT_CDP)
        if name == "capture":
            p.add_argument("--max", type=int, default=0, help="stop after N pages (0 = no limit)")
            p.add_argument("--until", default=None, help="stop after this page label")
            p.add_argument("--overwrite", action="store_true")
        if name == "sections":
            p.add_argument("--from", dest="start", type=int, default=1, help="first section to capture")
            p.add_argument("--to", type=int, default=0, help="last section to capture (0 = end of book)")
            p.add_argument("--max", type=int, default=0, help="stop after N sections (0 = no limit)")
            p.add_argument("--headless", action="store_true",
                           help="launch Chrome headless on --profile instead of attaching on 9222")
            p.add_argument("--profile", default=str(DEFAULT_PROFILE),
                           help="Chrome profile folder for --headless (default ingest/.mh-chrome-profile)")
            p.add_argument("--overwrite", action="store_true")
        if name == "recapture":
            p.add_argument("--wide", default="", help="comma list of sections with wide tables")
            p.add_argument("--paged", default="", help="comma list of sections to shoot one printed page at a time")
            p.add_argument("--max-chunk-css", type=int, default=7000,
                           help="max CSS px per paged image (x device scale = image px)")
        if name == "pdf":
            p.add_argument("--last-section", type=int, default=0,
                           help="only sections up to this number (0 = all that have PNGs)")
        if name == "sections":
            p.add_argument("--text-only", action="store_true",
                           help="save .txt/.html and the sections.json entry, no screenshot")
    args = ap.parse_args()
    {"recon": cmd_recon, "capture": cmd_capture, "sections": cmd_sections,
     "reindex": cmd_reindex, "recapture": cmd_recapture, "pdf": cmd_pdf}[args.cmd](args)


if __name__ == "__main__":
    main()
