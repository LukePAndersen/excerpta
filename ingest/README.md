# Book ingest

These scripts turn a PDF book you have the right to use (a textbook, manual or reference) into rows in your own Supabase project, so the Excerpta server's `book_*` tools can look things up in it. Run them on your own computer. Nothing here ships book content: you supply the PDF, and the PDF, page images and build output stay on your disk (`ingest/out/` is git-ignored).

Set up the database first (`supabase/README.md`): the `tb_*` tables, the private storage bucket and the `tb-embed` Edge Function.

## The two layers

**Lookup layer (pages and items).** Every page is stored as an image, and an index records where each numbered thing is: exercises, examples, tables, figures, exhibits, sections, key terms. Asking for "exercise 3.12" or "page 198" returns the page image, so the reader sees it exactly as printed. Tools: `book_find`, `book_get_pages`, `book_outline`, `book_search`.

**Content layer (passages).** The text is cut into passages of a few paragraphs, each stored with a keyword index and a 384-dimension embedding. Asking "what does the book say about X" returns the most relevant passages with printed page numbers to cite. Tool: `book_ask`.

The content layer needs a clean text layer. Many math-heavy PDFs extract symbols badly (`<` as `6`, minus signs lost, fractions flattened). Test before choosing: extract 20 paragraphs that contain numbers or symbols and compare them with the page images.

| Script | Builds | Use for |
|---|---|---|
| `lookup_ingest.py` | lookup layer | PDFs whose text is good enough to find numbered things but not to quote |
| `pdf_ingest.py` | lookup + content layer | PDFs whose text extracts cleanly |
| `common.py` | (shared) | config, Supabase client, local embedder, retrieval test, upload, verify |

**Both ingesters are heuristic.** They were tuned on particular layouts. Every font name, size, position and pattern they depend on lives in the book's manifest (`MANIFEST.md`), and a new publisher's layout will need a dry run (`--no-upload` or `debug`) and some manifest tuning before the output is clean. Expect to iterate.

## Setup

```
cd ingest
python -m pip install -r requirements.txt
cp .env.example .env        # then fill in SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY
```

Python 3.10 or newer. `numpy`, `onnxruntime`, `tokenizers` and `huggingface_hub` are only needed for `embed-local` and `retrieval-test`; the first run downloads the `Supabase/gte-small` model (about 70 MB).

Configuration comes from environment variables or `ingest/.env` (the file is optional; environment variables win):

| Variable | Meaning |
|---|---|
| `SUPABASE_URL` | `https://YOUR-PROJECT-REF.supabase.co` |
| `SUPABASE_SERVICE_ROLE_KEY` | Service-role key (legacy JWT or `sb_secret_...`). It bypasses row-level security: never share it, paste it into a chat or commit it. |
| `TEXTBOOK_BUCKET` | Storage bucket for page images (default `textbooks`). Must match the bucket the migration created and the Excerpta server's `TEXTBOOK_BUCKET`. |
| `TB_EMBED_SECRET` | Optional Bearer token for `tb-embed` if you set one on the function; defaults to the service-role key. |

The scripts send `apikey` on every request and an `Authorization: Bearer` header only when the key is a JWT.

## Add a book: lookup layer (`lookup_ingest.py`)

1. Make a folder with the PDF and a `manifest.json`. Start from `manifests/example-lookup-book.json` and change the id, title, authors, aliases and `pdf`.
2. Look at the PDF: page count, bookmarks (`doc.get_toc()` in PyMuPDF), whether it has a text layer, and the fonts, sizes and positions of folios, section headings, exercise numbers and example titles on a page from an early and a late chapter. Put what you find in the manifest's `layout` and `patterns` blocks.
3. Hand-count one chapter (exercises, examples, tables, figures, printed page range) and put it in `ground_truth`.
4. Dry run on that chapter:
   ```
   python lookup_ingest.py --manifest "<book>/manifest.json" --chapters 1 --no-upload --save-images --spot-check 5
   ```
   Work the report's Problems list (`out/<id>/report_ch1.md`) to zero and open the spot-check images.
5. Dry run on the whole book with `--no-upload --spot-check 10`. Every chapter should start at N.1 with no gaps.
6. Upload (the same command without `--no-upload`), then `--verify`.

A single-chapter sample PDF without bookmarks can be tested with `--pdf sample.pdf --assume-chapter 1 --no-upload`.

## Add a book: both layers (`pdf_ingest.py`)

1. Inspect first: page count and sizes, bookmarks, folio offset, heading fonts by level, how numbered things are captioned, which pages have sideways text. Don't trust bookmarks; take chapter starts from the chapter opener line and sections from the printed Contents.
2. Manifest: start from `manifests/example-content-book.json`. Set `source.folio_offset` (pdf page minus printed page), `front_matter_offset` for roman pages, the Contents and Index page ranges, and `zones` for prose outside the chapters (Foreword, Introduction).
3. Look at how the script reads a few pages: a chapter opener, a page with a captioned exhibit or table, a page with footnotes, a sideways page.
   ```
   python pdf_ingest.py --manifest "<book>/manifest.json" debug --pages 12,40,41
   ```
   Each row prints with its class (`p` prose, `h1`–`h3` headings, `caption`, `ex` exhibit content, `foot` footnote, `head` running head), font name and size. Adjust `layout.fonts`, `layout.sizes` and `layout.geometry` until the classes are right.
4. `build --no-images` until the summary is clean, then `build`, `embed-local`, `retrieval-test` (write `retrieval_questions` first), `upload`, `verify`.
5. What to check in the build summary and `out/<id>/stats.json`:
   - folios read from the pages agree with the manifest's offset
   - every Contents entry matched a heading in the body (`contents entries with no heading matched: 0`)
   - numbered captions per chapter run from N.1 with no gaps (`captions.json`)
   - every formula exhibit, read against its page image (stacked fractions are reassembled; the list is short)
   - at least 6 of 8 retrieval questions hit the right section in the top 3

Things that commonly need attention on a new layout:

- **Bullet glyphs** may sit in their own tiny font and read as superscripts or separate lines; list them in `text.bullets`. Some PDFs extract bullets as a middle dot.
- **Drop caps** sort after the line they start; the script moves them back if `sizes.drop_cap_min` is right.
- **Drop shadows**: text set twice at the same spot is dropped automatically.
- **Sideways pages** (text direction 0, -1) are read in rotated coordinates and their stored image is turned upright.
- **A background image under live text** is not an image exhibit; only a caption with almost no text of its own is.
- **Superscripts and subscripts** are marked from span size and baseline (`^0.5`, `_n`, footnote `[3]`).
- **Unnumbered sections** get refs by position in the Contents (`3.4`, `3.4.1`) with `extra.synthetic_ref`; a bare number then belongs to the numbered caption, not the section.
- **A new caption word** ("Box", "Case") needs an allowed item kind (`MANIFEST.md`); a kind the database doesn't have needs a migration and a matching change in the Excerpta server (`src/books.ts`).

## Storage size

`pdf_ingest.py` stores 256-colour PNGs; on a text-heavy book at 200 dpi (worth it for small-type tables) they averaged about 120 KB a page. `lookup_ingest.py` stores full-colour PNGs, which are larger. Either way, page images for a long book at 150–200 dpi can approach the Supabase free-tier storage limit (1 GB at the time of writing) on their own. Check `image_stats` in `stats.json` (content path) or the size of a `--save-images` dry run (lookup path) before uploading, and lower `layout.render_dpi` if needed.

## Safety

- Every write and delete is scoped to the manifest's `id`: rows with that `book_id` and objects under the `<id>/` prefix. Other books are never touched. Re-running is safe, but the two scripts differ: `pdf_ingest.py upload` skips images already there with the same size, removes this book's stale pages, items, passages and images after a rebuild, and re-embeds passages only when their text changed. `lookup_ingest.py` re-uploads every image and upserts every row on each run, and does not delete stale items or images; if a rebuild drops or renames items, delete that book's old `tb_items` rows yourself.
- Only index books you have the right to use. Keep your Supabase project and bucket private.
- Never commit PDFs, page images, `ingest/out/` or `ingest/.env`.

## Output folder

Both scripts write to `ingest/out/<id>/` by default (`--out` to change it):

| File | Written by | What |
|---|---|---|
| `report_<tag>.md` | lookup | Problems list, page map, items per chapter |
| `spot/`, `pages/` | lookup | Spot-check pages, saved page images (`--save-images`) |
| `pages.json`, `items.json`, `chunks.json`, `stats.json`, `captions.json` | content | What `upload` sends, plus the build summary |
| `pages/`, `thumbs/` | content | Page images and thumbnails (`build` without `--no-images`) |
| `embeddings_local.npy`, `retrieval_local.json` | content | Local dry-run vectors and retrieval results (the stored vectors come from `tb-embed`) |

The folder is safe to delete; a rebuild recreates it.
