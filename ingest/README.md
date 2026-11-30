# Book ingest

These scripts turn a book you have the right to use into rows in your own Supabase project, so the Excerpta server's `book_*` tools can look things up in it. The book can be a PDF (a textbook, manual or reference) or a McGraw-Hill e-textbook you read in the browser. Run them on your own computer. Nothing here ships book content: you supply the book, and the PDF or capture, page images and build output stay on your disk (`ingest/out/` and `ingest/books/` are git-ignored).

Set up the database first (`supabase/README.md`): the `tb_*` tables, the private storage bucket and the `tb-embed` Edge Function.

## The two layers

**Lookup layer (pages and items).** Every page is stored as an image, and an index records where each numbered thing is: exercises, examples, tables, figures, exhibits, sections, key terms. Asking for "exercise 3.12" or "page 198" returns the page image, so the reader sees it exactly as printed. Tools: `book_find`, `book_get_pages`, `book_outline`, `book_search`.

**Content layer (passages).** The text is cut into passages of a few paragraphs, each stored with a keyword index and a 384-dimension embedding. Asking "what does the book say about X" returns the most relevant passages with printed page numbers to cite. Tool: `book_ask`.

The content layer needs a clean text layer. Many math-heavy PDFs extract symbols badly (`<` as `6`, minus signs lost, fractions flattened). Test before choosing: extract 20 paragraphs that contain numbers or symbols and compare them with the page images.

| Script | Builds | Use for |
|---|---|---|
| `lookup_ingest.py` | lookup layer | PDFs whose text is good enough to find numbered things but not to quote |
| `pdf_ingest.py` | lookup + content layer | PDFs whose text extracts cleanly |
| `mh_capture.py` | (capture) | saves a McGraw-Hill e-textbook from the browser reader, section by section |
| `mh_ingest.py` | lookup + content layer | a capture made by `mh_capture.py` |
| `common.py` | (shared) | config, Supabase client, local embedder, retrieval test, upload, verify |

**All the ingesters are heuristic.** They were tuned on particular layouts. For the two PDF scripts, every font name, size, position and pattern they depend on lives in the book's manifest (`MANIFEST.md`), and a new publisher's layout will need a dry run (`--no-upload` or `debug`) and some manifest tuning before the output is clean. `mh_ingest.py` keeps its rules in the script (see its section below). Expect to iterate.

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

## Add an e-textbook (McGraw-Hill eBook reader)

E-textbooks have no PDF. `mh_capture.py` saves the book from the browser reader you already use (text, HTML and a full-height screenshot of each reader section, plus the printed-page markers), and `mh_ingest.py` builds both layers from that capture. The result is the same as a PDF book: page images with printed page numbers, numbered items, and passages for `book_ask`, which come out especially clean because the reader's text is the publisher's own.

Use it only on e-textbooks you have paid access to, for your own study. The capture runs in your own browser with your own sign-in, at a slow, gentle pace that spaces out requests, and everything it saves stays on your computer until you upload it to your own Supabase project.

It was built and tested on one full-length McGraw-Hill textbook. Other McGraw-Hill titles use the same reader, so expect it to work with a dry run and some tuning. Other publishers' readers would need their own capture code.

1. **Install.** `python -m pip install -r requirements.txt` (includes `playwright`, `img2pdf` and `beautifulsoup4`). No `playwright install` is needed: the capture drives your installed Chrome. `tesseract` is optional; when it is on your PATH, `mh_ingest.py` uses it to read problem numbers from the margins of Problems sections.
2. **Open a capture window.** Start a separate Chrome with its own profile and remote debugging on port 9222, so your normal Chrome is not touched:
   ```
   # Windows (PowerShell)
   & "$env:ProgramFiles\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir="$PWD\.mh-chrome-profile" --no-first-run --disable-background-timer-throttling --disable-renderer-backgrounding
   # macOS
   "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --remote-debugging-port=9222 --user-data-dir="$PWD/.mh-chrome-profile" --no-first-run
   # Linux
   google-chrome --remote-debugging-port=9222 --user-data-dir="$PWD/.mh-chrome-profile" --no-first-run
   ```
   Run it from `ingest/`. Sign in to your school or McGraw-Hill account in that window and open the eBook. The profile folder `.mh-chrome-profile/` keeps you signed in; it is git-ignored and must never be shared or committed.
3. **Recon.** `python mh_capture.py recon --book books/<id>` writes `books/<id>/recon/` (the reader's structure). The defaults in `mh_capture.py` match the McGraw-Hill reader; if recon shows different selectors, put the right ones in `books/<id>/config.json`.
4. **Capture.** Try three sections first, then the whole book:
   ```
   python mh_capture.py sections --book books/<id> --max 3
   python mh_capture.py sections --book books/<id>
   ```
   A full book takes a few hours at the default pace. It is safe to stop and re-run: saved sections are skipped. If the reader signs you out, sign in again in the capture window and re-run. `--headless` runs it without a visible window once you are signed in: close the visible window first, and set `start_url` in `config.json` to the reader URL of the first section. `recapture --wide` / `--paged` re-shoots sections whose tables are cut off.
5. **Manifest.** Copy `manifests/example-mh-ebook.json` to `books/<id>/manifest.json`. Set the id, title, authors and aliases, and take the section numbers from `books/<id>/sections.json`: `first_section`, `first_chapter_section` (the first chapter opener), `last_page_section` (the last section with printed pages, usually the Index), `index_section`, `front_matter_last` (the last roman page) and `last_printed_page`. Fields are in `MANIFEST.md`.
6. **Figure descriptions.** `python mh_ingest.py --manifest books/<id>/manifest.json figures` writes `figures_jsonl` from the reader's Text Alternative sections, so figures are searchable by what they show.
7. **Build, check, upload.** `build --no-images` until the summary is clean (every printed page has a tile, items per chapter look right), then `build`, `embed-local`, `retrieval-test`, `upload`, `verify`, the same as `pdf_ingest.py`.

On an e-textbook, `pdf_page` is a sequential page-image number in reading order, not a page of a PDF. A printed page that renders very tall is split into several images that share its printed page number, and `build` writes the full printed-to-image map into the manifest (`page_model`). Sections that stack all their page markers at the top (Problems, Index) get estimated page labels, listed as approximate.

`mh_capture.py pdf` can also stitch the screenshots into one image-only PDF as a backup. `mh_ingest.py` never reads it.

## Storage size

`pdf_ingest.py` stores 256-colour PNGs; on a text-heavy book at 200 dpi (worth it for small-type tables) they averaged about 120 KB a page. `lookup_ingest.py` stores full-colour PNGs, which are larger. Either way, page images for a long book at 150–200 dpi can approach the Supabase free-tier storage limit (1 GB at the time of writing) on their own. Check `image_stats` in `stats.json` (content path) or the size of a `--save-images` dry run (lookup path) before uploading, and lower `layout.render_dpi` if needed.

## Safety

- Every write and delete is scoped to the manifest's `id`: rows with that `book_id` and objects under the `<id>/` prefix. Other books are never touched. Re-running is safe, but the two scripts differ: `pdf_ingest.py upload` skips images already there with the same size, removes this book's stale pages, items, passages and images after a rebuild, and re-embeds passages only when their text changed. `lookup_ingest.py` re-uploads every image and upserts every row on each run, and does not delete stale items or images; if a rebuild drops or renames items, delete that book's old `tb_items` rows yourself.
- Only index books you have the right to use. Keep your Supabase project and bucket private.
- Never commit PDFs, captures, page images, `ingest/out/`, `ingest/books/`, `ingest/.env` or `.mh-chrome-profile/`.

## Output folder

The ingest scripts write to `ingest/out/<id>/` by default (`--out` to change it). `mh_ingest.py` writes the same files as `pdf_ingest.py` (`pages.json`, `items.json`, `chunks.json`, `stats.json`, `pages/`, `thumbs/`, local embeddings); its capture lives in the book folder you gave `mh_capture.py`.

| File | Written by | What |
|---|---|---|
| `report_<tag>.md` | lookup | Problems list, page map, items per chapter |
| `spot/`, `pages/` | lookup | Spot-check pages, saved page images (`--save-images`) |
| `pages.json`, `items.json`, `chunks.json`, `stats.json`, `captions.json` | content | What `upload` sends, plus the build summary |
| `pages/`, `thumbs/` | content | Page images and thumbnails (`build` without `--no-images`) |
| `embeddings_local.npy`, `retrieval_local.json` | content | Local dry-run vectors and retrieval results (the stored vectors come from `tb-embed`) |

The folder is safe to delete; a rebuild recreates it.
