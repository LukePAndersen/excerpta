"""
Shared helpers for the Excerpta book ingest scripts (lookup_ingest.py, pdf_ingest.py, mh_ingest.py).

  * configuration from environment variables or ingest/.env (the file is optional)
  * a small Supabase REST client (PostgREST, Storage, the tb-embed Edge Function)
  * the local gte-small embedder and the retrieval test (dry run only)
  * the shared upload / verify commands for books with a content layer
  * text helpers (roman numerals, whitespace, word counts)

Environment (see ingest/.env.example):
  SUPABASE_URL               https://YOUR-PROJECT-REF.supabase.co
  SUPABASE_SERVICE_ROLE_KEY  service-role (JWT) or sb_secret_... key; never share it
  TEXTBOOK_BUCKET            storage bucket for page images (default: textbooks)
  TB_EMBED_SECRET            optional; Bearer token for the tb-embed function
                             (defaults to the service-role key)
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_BUCKET = "textbooks"
EMBED_DIM = 384

# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #
_ENV_LOADED = False


def load_env(path: Path | None = None) -> None:
    """Read KEY=VALUE lines from ingest/.env into os.environ.

    A missing file is fine. Values already set in the environment win.
    """
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    p = path or (HERE / ".env")
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def env(name: str, default: str | None = None) -> str | None:
    load_env()
    v = os.environ.get(name)
    return v if v not in (None, "") else default


def bucket() -> str:
    return env("TEXTBOOK_BUCKET", DEFAULT_BUCKET) or DEFAULT_BUCKET


def looks_like_jwt(key: str) -> bool:
    """Three dot-separated base64url parts (legacy service_role keys). sb_secret_ keys are not JWTs."""
    parts = key.split(".")
    return len(parts) == 3 and all(re.fullmatch(r"[A-Za-z0-9_\-]+={0,2}", p) for p in parts)


def auth_headers(key: str) -> dict[str, str]:
    """apikey on every request; Authorization: Bearer only for JWT-looking keys."""
    h = {"apikey": key}
    if looks_like_jwt(key):
        h["Authorization"] = f"Bearer {key}"
    return h


def supabase_config() -> tuple[str, str]:
    url = (env("SUPABASE_URL") or "").rstrip("/")
    key = env("SUPABASE_SERVICE_ROLE_KEY") or ""
    if not url or not key:
        sys.exit("SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY missing (set them in the environment or in ingest/.env)")
    if not url.startswith("https://"):
        sys.exit("SUPABASE_URL must start with https://")
    host = url.split("://", 1)[1].split("/", 1)[0]
    if not host.endswith(".supabase.co"):
        print(f"warning: SUPABASE_URL host '{host}' is not a supabase.co host; continuing", file=sys.stderr)
    if len(key) < 20:
        sys.exit("SUPABASE_SERVICE_ROLE_KEY looks too short (need the service-role or sb_secret_ key)")
    return url, key


# --------------------------------------------------------------------------- #
# manifest + output folder
# --------------------------------------------------------------------------- #
def load_manifest(path: str | Path) -> tuple[Path, dict]:
    mp = Path(path).resolve()
    if not mp.is_file():
        sys.exit(f"manifest not found: {mp}")
    try:
        manifest = json.loads(mp.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        sys.exit(f"manifest is not valid JSON: {mp}: {e}")
    for k in ("id", "title"):
        if not manifest.get(k):
            sys.exit(f"manifest is missing '{k}': {mp}")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_\-]*", manifest["id"]):
        sys.exit(f"manifest id must be lowercase letters, digits, '-' or '_': {manifest['id']!r}")
    return mp, manifest


def out_dir(manifest: dict, override: str | None) -> Path:
    out = Path(override).resolve() if override else HERE / "out" / manifest["id"]
    out.mkdir(parents=True, exist_ok=True)
    return out


def pdf_path(manifest_path: Path, manifest: dict, override: str | None) -> Path:
    if override:
        p = Path(override).resolve()
    else:
        if not manifest.get("pdf"):
            sys.exit("manifest has no 'pdf' entry and no --pdf was given")
        p = (manifest_path.parent / manifest["pdf"]).resolve()
    if not p.is_file():
        sys.exit(f"PDF not found: {p}  (put the PDF next to the manifest, or pass --pdf)")
    return p


def book_row(manifest: dict, pdf_pages: int) -> dict:
    authors = manifest.get("authors")
    return {"id": manifest["id"], "course_code": manifest.get("course_code"), "title": manifest["title"],
            "authors": ", ".join(authors) if isinstance(authors, list) else authors, "edition": manifest.get("edition"),
            "isbn": manifest.get("isbn"), "aliases": manifest.get("aliases", []), "pdf_pages": pdf_pages, "manifest": manifest}


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# --------------------------------------------------------------------------- #
# text helpers
# --------------------------------------------------------------------------- #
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


def embed_input(book_title: str, c: dict) -> str:
    return f"{book_title}. {c['heading_path']}.\n{c['text']}"


# --------------------------------------------------------------------------- #
# supabase (plain REST: no SDK needed)
# --------------------------------------------------------------------------- #
class SB:
    def __init__(self):
        import httpx
        self.url, key = supabase_config()
        self.h = auth_headers(key)
        self.embed_h = {"apikey": key, "Authorization": f"Bearer {env('TB_EMBED_SECRET') or key}"}
        self.bucket = bucket()
        self.c = httpx.Client(timeout=120)

    def _do(self, method: str, path: str, **kw):
        err = ""
        for attempt in range(5):
            try:
                r = self.c.request(method, self.url + path, **kw)
                if r.status_code < 500 and r.status_code != 429:
                    return r
                err = f"{r.status_code} {r.text[:200]}"
            except Exception as e:  # network hiccup
                err = repr(e)[:200]
            time.sleep(2 * (attempt + 1))
        sys.exit(f"Supabase {method} {path.split('?')[0]} failed after retries: {err}")

    def upsert(self, table: str, rows: list[dict], on_conflict: str, chunk: int = 200) -> None:
        for i in range(0, len(rows), chunk):
            r = self._do("POST", f"/rest/v1/{table}?on_conflict={on_conflict}", json=rows[i: i + chunk],
                         headers={**self.h, "Content-Type": "application/json", "Prefer": "resolution=merge-duplicates,return=minimal"})
            if r.status_code >= 300:
                sys.exit(f"upsert {table} failed: {r.status_code} {r.text[:400]}")

    def insert(self, table: str, rows: list[dict]) -> None:
        r = self._do("POST", f"/rest/v1/{table}", json=rows, headers={**self.h, "Content-Type": "application/json", "Prefer": "return=minimal"})
        if r.status_code >= 300:
            sys.exit(f"insert {table} failed: {r.status_code} {r.text[:400]}")

    def patch(self, table: str, flt: str, values: dict) -> None:
        r = self._do("PATCH", f"/rest/v1/{table}?{flt}", json=values,
                     headers={**self.h, "Content-Type": "application/json", "Prefer": "return=minimal"})
        if r.status_code >= 300:
            sys.exit(f"update {table} failed: {r.status_code} {r.text[:300]}")

    def count(self, table: str, flt: str) -> int:
        r = self._do("GET", f"/rest/v1/{table}?{flt}&select=*", headers={**self.h, "Prefer": "count=exact", "Range": "0-0"})
        if r.status_code >= 300 and r.status_code != 416:
            sys.exit(f"count {table} failed: {r.status_code} {r.text[:300]}")
        return int(r.headers.get("content-range", "*/0").split("/")[-1])

    def select(self, table: str, qs: str) -> list[dict]:
        r = self._do("GET", f"/rest/v1/{table}?{qs}", headers=self.h)
        if r.status_code >= 300:
            sys.exit(f"select {table} failed: {r.status_code} {r.text[:300]}")
        return r.json()

    def select_all(self, table: str, qs: str, page: int = 1000) -> list[dict]:
        """PostgREST caps a select at 1000 rows: page through."""
        out, lo = [], 0
        while True:
            rows = self.select(table, f"{qs}&offset={lo}&limit={page}")
            out += rows
            if len(rows) < page:
                return out
            lo += page

    def delete(self, table: str, flt: str) -> None:
        r = self._do("DELETE", f"/rest/v1/{table}?{flt}", headers={**self.h, "Prefer": "return=minimal"})
        if r.status_code >= 300:
            sys.exit(f"delete {table} failed: {r.status_code} {r.text[:300]}")

    def list_objects(self, prefix: str) -> dict[str, int]:
        out, offset = {}, 0
        while True:
            r = self._do("POST", f"/storage/v1/object/list/{self.bucket}",
                         json={"prefix": prefix, "limit": 1000, "offset": offset, "sortBy": {"column": "name", "order": "asc"}},
                         headers={**self.h, "Content-Type": "application/json"})
            rows = r.json() if r.status_code < 300 else []
            for o in rows:
                out[o["name"]] = (o.get("metadata") or {}).get("size", -1)
            if len(rows) < 1000:
                return out
            offset += 1000

    def upload(self, path: str, data: bytes, mime: str) -> None:
        r = self._do("POST", f"/storage/v1/object/{self.bucket}/{path}", content=data,
                     headers={**self.h, "Content-Type": mime, "x-upsert": "true"})
        if r.status_code >= 300:
            sys.exit(f"upload {path} failed: {r.status_code} {r.text[:300]}")

    def remove_objects(self, paths: list[str]) -> None:
        for i in range(0, len(paths), 500):
            self._do("DELETE", f"/storage/v1/object/{self.bucket}", json={"prefixes": paths[i: i + 500]},
                     headers={**self.h, "Content-Type": "application/json"})

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Embeddings from the tb-embed Edge Function, one text per request (the worker has a CPU limit)."""
        if len(texts) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(4) as ex:
                return [v[0] for v in ex.map(lambda t: self.embed([t]), texts)]
        err = ""
        for attempt in range(6):
            try:
                r = self.c.post(self.url + "/functions/v1/tb-embed", json={"texts": texts},
                                headers={**self.embed_h, "Content-Type": "application/json"})
                if r.status_code == 200:
                    return r.json()["embeddings"]
                err = f"{r.status_code} {r.text[:200]}"
                if r.status_code in (400, 401, 403, 404):
                    break
            except Exception as e:  # network hiccup / worker limit
                err = repr(e)[:200]
            time.sleep(2 * (attempt + 1))
        sys.exit(f"tb-embed failed: {err}")


# --------------------------------------------------------------------------- #
# local embeddings + retrieval test (dry run only; the stored vectors come from tb-embed)
# --------------------------------------------------------------------------- #
class LocalGte:
    """gte-small (384-dim, mean pooled, normalised): the same model tb-embed runs."""

    def __init__(self):
        try:
            import onnxruntime as ort
            from huggingface_hub import hf_hub_download
            from tokenizers import Tokenizer
        except ImportError:
            sys.exit("embed-local / retrieval-test need numpy, onnxruntime, tokenizers and huggingface_hub (see requirements.txt)")
        repo = "Supabase/gte-small"
        self.tok = Tokenizer.from_file(hf_hub_download(repo, "tokenizer.json"))
        self.tok.enable_truncation(max_length=512)
        self.tok.enable_padding()
        self.sess = ort.InferenceSession(hf_hub_download(repo, "onnx/model.onnx"), providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.sess.get_inputs()}

    def embed(self, texts: list[str]):
        import numpy as np
        enc = self.tok.encode_batch(texts)
        ids = np.array([e.ids for e in enc], dtype=np.int64)
        mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self.inputs:
            feed["token_type_ids"] = np.zeros_like(ids)
        out = self.sess.run(None, feed)[0]
        m = mask[..., None].astype(np.float32)
        v = (out * m).sum(1) / m.sum(1)
        return v / np.linalg.norm(v, axis=1, keepdims=True)


def read_json(out: Path, name: str):
    p = out / name
    if not p.is_file():
        sys.exit(f"{p} not found: run `build` first")
    return json.loads(p.read_text(encoding="utf-8"))


def cmd_embed_local(manifest: dict, out: Path) -> None:
    import numpy as np
    chunks = read_json(out, "chunks.json")
    if not chunks:
        sys.exit("chunks.json is empty: nothing to embed")
    g = LocalGte()
    order = sorted(range(len(chunks)), key=lambda i: len(chunks[i]["text"]))
    vecs = np.zeros((len(chunks), EMBED_DIM), dtype=np.float32)
    t = time.time()
    for s in range(0, len(order), 16):
        idx = order[s: s + 16]
        vecs[idx] = g.embed([embed_input(manifest["title"], chunks[i])[:6000] for i in idx])
        if (s // 16) % 20 == 0:
            print(f"  embedded {s + len(idx)}/{len(chunks)} ({time.time() - t:.0f}s)", flush=True)
    np.save(out / "embeddings_local.npy", vecs)
    print(f"saved {vecs.shape} -> {out / 'embeddings_local.npy'}")


def retrieval_questions(manifest: dict) -> list[tuple[str, str]]:
    qs = []
    for q in manifest.get("retrieval_questions", []):
        if isinstance(q, dict):
            qs.append((q["question"], q["expect"]))
        else:
            qs.append((q[0], q[1]))
    return qs


def cmd_retrieval_test(manifest: dict, out: Path) -> None:
    """Hybrid search (local vectors + BM25 as a stand-in for Postgres full-text rank), fused like tb_search_chunks."""
    import numpy as np
    questions = retrieval_questions(manifest)
    if not questions:
        sys.exit("manifest has no retrieval_questions: add about 8 questions a student would ask, each with an 'expect' regex for the heading path")
    chunks = read_json(out, "chunks.json")
    vp = out / "embeddings_local.npy"
    if not vp.is_file():
        sys.exit(f"{vp} not found: run `embed-local` first")
    vecs = np.load(vp)
    g = LocalGte()
    stop = set("a an and are as at be by do does for from how in is it of on or that the this to what when why with you your book say says about between".split())
    toks = [[w for w in re.findall(r"[a-z0-9]+", (c["heading_path"] + " " + c["text"]).lower()) if w not in stop] for c in chunks]
    df = Counter(w for t in toks for w in set(t))
    avg = sum(len(t) for t in toks) / max(1, len(toks))
    tfs = [Counter(t) for t in toks]
    results = []
    for q, pat in questions:
        qv = g.embed([q])[0]
        sim = vecs @ qv
        qt = [w for w in re.findall(r"[a-z0-9]+", q.lower()) if w not in stop]
        bm = np.zeros(len(chunks))
        for i, tf in enumerate(tfs):
            s = 0.0
            for w in qt:
                if w in tf:
                    idf = math.log(1 + (len(chunks) - df[w] + 0.5) / (df[w] + 0.5))
                    s += idf * tf[w] * 2.2 / (tf[w] + 1.2 * (0.25 + 0.75 * len(toks[i]) / avg))
            bm[i] = s
        rv = {int(i): r for r, i in enumerate(np.argsort(-sim)[:50], 1)}
        rk = {int(i): r for r, i in enumerate([i for i in np.argsort(-bm)[:50] if bm[i] > 0], 1)}
        fused = sorted(set(rv) | set(rk), key=lambda i: -(1 / (60 + rv.get(i, 10 ** 6)) + 1 / (60 + rk.get(i, 10 ** 6))))[:5]
        top = [{"heading_path": chunks[i]["heading_path"], "kind": chunks[i]["kind"],
                "printed": f"{chunks[i]['printed_start']}-{chunks[i]['printed_end']}", "sim": round(float(sim[i]), 3),
                "first100": one_line(chunks[i]["text"])[:100], "right": bool(re.search(pat, chunks[i]["heading_path"]))} for i in fused]
        hit = sum(t["right"] for t in top[:3]) >= 1
        results.append({"question": q, "expected": pat, "hit": hit, "top": top})
        print(("HIT  " if hit else "MISS ") + q)
        for t in top:
            print(f"   {'ok ' if t['right'] else '-- '} [{t['kind']}] {t['heading_path']} (pp. {t['printed']}) sim {t['sim']}")
    (out / "retrieval_local.json").write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"{sum(r['hit'] for r in results)}/{len(results)} questions hit the right section (top 3)")


# --------------------------------------------------------------------------- #
# upload + verify (books with pages.json / items.json / chunks.json in the out folder)
# --------------------------------------------------------------------------- #
def cmd_upload(manifest: dict, out: Path) -> None:
    pages = read_json(out, "pages.json")
    items = read_json(out, "items.json")
    chunks = read_json(out, "chunks.json")
    missing = [p["pdf_page"] for p in pages if not (out / "pages" / f"p{p['pdf_page']:04d}.png").is_file()
               or not (out / "thumbs" / f"p{p['pdf_page']:04d}.jpg").is_file()]
    if missing:
        sys.exit(f"{len(missing)} page images missing in {out} (first: pdf {missing[0]}): run `build` without --no-images first")
    sb = SB()
    bid = manifest["id"]
    sb.upsert("tb_books", [book_row(manifest, len(pages))], "id")
    print("tb_books ok", flush=True)
    # images: skip objects already there with the same size
    for sub, ext, mime in (("pages", "png", "image/png"), ("thumbs", "jpg", "image/jpeg")):
        have = sb.list_objects(f"{bid}/{sub}")
        done = skipped = 0
        for p in pages:
            name = f"p{p['pdf_page']:04d}.{ext}"
            f = out / sub / name
            if have.get(name) == f.stat().st_size:
                skipped += 1
                continue
            sb.upload(f"{bid}/{sub}/{name}", f.read_bytes(), mime)
            done += 1
            if done % 100 == 0:
                print(f"  {sub}: uploaded {done} (skipped {skipped})", flush=True)
        wanted = {f"p{p['pdf_page']:04d}.{ext}" for p in pages}
        stale = [f"{bid}/{sub}/{name}" for name in have if name not in wanted]
        if stale:
            sb.remove_objects(stale)
        print(f"{sub}: uploaded {done}, already there {skipped}, stale removed {len(stale)}", flush=True)
    sb.upsert("tb_pages", [{"book_id": bid, **p} for p in pages], "book_id,pdf_page")
    if sb.count("tb_pages", f"book_id=eq.{bid}&pdf_page=gt.{len(pages)}"):
        sb.delete("tb_pages", f"book_id=eq.{bid}&pdf_page=gt.{len(pages)}")
    print(f"tb_pages ok ({len(pages)})", flush=True)
    sb.upsert("tb_items", [{"book_id": bid, **i} for i in items], "book_id,kind,ref")
    keep = {(i["kind"], i["ref"]) for i in items}
    gone = [r["id"] for r in sb.select_all("tb_items", f"book_id=eq.{bid}&select=id,kind,ref&order=id.asc")
            if (r["kind"], r["ref"]) not in keep]
    for i in range(0, len(gone), 100):      # items a rebuild no longer produces
        sb.delete("tb_items", f"book_id=eq.{bid}&id=in.({','.join(str(x) for x in gone[i:i + 100])})")
    print(f"tb_items ok ({len(items)}, stale removed {len(gone)})", flush=True)
    # chunks: identified by extra.seq; a rebuilt chunk set (different count/text) replaces the old one
    have = {}
    cols = "id,start_page,end_page,printed_start,printed_end,heading_path,extra"
    for r in sb.select_all("tb_chunks", f"book_id=eq.{bid}&select={cols}&order=id.asc"):
        have[(r.get("extra") or {}).get("seq")] = r
    if have and (len(have) > len(chunks) or any(c["extra"]["seq"] in have and have[c["extra"]["seq"]]["extra"].get("chars") != len(c["text"]) for c in chunks)):
        print("  chunk text changed since the last upload: clearing this book's chunks", flush=True)
        sb.delete("tb_chunks", f"book_id=eq.{bid}")
        have = {}
    moved = 0
    fields = ("start_page", "end_page", "printed_start", "printed_end", "heading_path")
    for c in chunks:
        old = have.get(c["extra"]["seq"])
        if old and any(old[k] != c[k] for k in fields):
            sb.patch("tb_chunks", f"id=eq.{old['id']}&book_id=eq.{bid}", {k: c[k] for k in fields + ("extra",)})
            moved += 1
    if moved:
        print(f"  chunks: page fields updated on {moved} existing rows", flush=True)
    todo = [c for c in chunks if c["extra"]["seq"] not in have]
    for s in range(0, len(todo), 8):
        batch = todo[s: s + 8]
        vecs = sb.embed([embed_input(manifest["title"], c)[:6000] for c in batch])
        sb.insert("tb_chunks", [{"book_id": bid, **c, "embedding": json.dumps(v)} for c, v in zip(batch, vecs)])
        if (s // 8) % 20 == 0:
            print(f"  chunks: {s + len(batch)}/{len(todo)} embedded + inserted", flush=True)
    print(f"tb_chunks ok ({len(todo)} new, {len(have)} already there)", flush=True)
    sb.patch("tb_books", f"id=eq.{bid}", {"ingested_at": now_iso()})
    print("upload complete")


def cmd_verify(manifest: dict, chunks: bool = True) -> None:
    sb = SB()
    bid = manifest["id"]
    print("tb_books:", sb.count("tb_books", f"id=eq.{bid}"))
    for t in ("tb_pages", "tb_items") + (("tb_chunks",) if chunks else ()):
        print(f"{t}:", sb.count(t, f"book_id=eq.{bid}"))
    print("tb_pages missing image_path:", sb.count("tb_pages", f"book_id=eq.{bid}&image_path=is.null"))
    print("tb_pages missing thumb_path:", sb.count("tb_pages", f"book_id=eq.{bid}&thumb_path=is.null"))
    if chunks:
        print("tb_chunks missing embedding:", sb.count("tb_chunks", f"book_id=eq.{bid}&embedding=is.null"))
    print(f"objects in bucket '{sb.bucket}' pages/thumbs:", len(sb.list_objects(f"{bid}/pages")), len(sb.list_objects(f"{bid}/thumbs")))
    kinds = Counter(r["kind"] for r in sb.select_all("tb_items", f"book_id=eq.{bid}&select=kind&order=id.asc"))
    print("items by kind:", dict(kinds))
