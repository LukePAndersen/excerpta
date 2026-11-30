# Book manifest reference

Every book has one `manifest.json`. Every ingest script reads it, and the upload stores a copy in `tb_books.manifest`, so **never put secrets or local paths in it**. The PDF normally sits next to the manifest.

Three worked examples (invented books) are in `manifests/`:

- `example-lookup-book.json` for `lookup_ingest.py` (lookup layer only)
- `example-content-book.json` for `pdf_ingest.py` (lookup + content layer)
- `example-mh-ebook.json` for `mh_ingest.py` (a captured McGraw-Hill e-textbook)

Rules that apply to every field below:

- Any field marked *optional* can be left out; the script then uses the default shown.
- Regexes are Python `re` syntax written as JSON strings, so every backslash is doubled (`"\\d"`).
- **Font names match by substring.** A font field is a list of strings; a span's font matches when any string is contained in its name (`"Times"` matches `Times-Roman` and `Times-Italic`). Read the real names with `pdf_ingest.py debug` or with PyMuPDF.
- Sizes are in points. A size range is `[low, high]`, inclusive. Positions are PDF points from the top-left corner of the page.
- Page numbers called `pdf` are 1-based positions in the PDF file. "Printed" pages are the numbers printed on the page.

The defaults are the values the scripts were first tuned on. They are a starting point, not a promise: both ingesters are heuristic, and a new publisher's layout almost always needs a dry run and some tuning here.

## Common fields (all scripts)

| Field | Type | Default | Meaning |
|---|---|---|---|
| `id` | string | **required** | Book id: lowercase letters, digits, `-`, `_`. Used as the row key and the storage prefix `<id>/`. |
| `title` | string | **required** | Full title. Also prefixed to every passage before embedding. |
| `course_code` | string or null | null | Optional course the book belongs to. |
| `authors` | string or list | null | A list is joined with `, `. |
| `publisher` | string | null | Kept in the stored manifest only. |
| `edition`, `isbn` | string | null | Shown by the Excerpta server. Use a placeholder if you don't want to store the real ISBN. |
| `aliases` | list of strings | `[]` | Names the Excerpta server accepts for this book (`"stats"`, `"101"`). |
| `pdf` | string | **required** unless `--pdf` is given (not used by `mh_ingest.py`) | PDF file name, relative to the manifest. |
| `notes` | string | none | Book-specific quirks. The Excerpta server's `book_list` returns this as `notes`, so write it for the reader (e.g. "read problems from the page image"). |
| `known_typos` | list of `{kind, ref, note}` | `[]` | Misprints. The matching item is marked `suspect` with the note. Never fix book data. |
| `layout.render_dpi` | int | 150 (lookup), 200 (content) | PDF scripts only. Page image resolution. |
| `layout.thumb_dpi` | int | 60 | PDF scripts only. Thumbnail resolution. |
| `layout.notes` | list of strings | none | Free-form notes for whoever maintains the manifest. Not used by the scripts. |

Allowed item kinds (database CHECK constraint): `chapter, section, exercise, example, figure, table, exhibit, equation, definition, keyword, datafile, appendix, index, learning_goal, question, problem, self_test, time_out, box`. A new kind needs a migration and a matching change in the Excerpta server (`src/books.ts`).

## lookup_ingest.py

Chapter and section starts come from the PDF bookmarks. With no chapter bookmarks it falls back to the printed Contents (`patterns.contents_chapter`), then to the running header (`patterns.header_chapter`).

### layout

| Field | Type | Default | Meaning |
|---|---|---|---|
| `column_bin_width` | number | 150 | Lines are grouped into columns by `x // column_bin_width`. Use a value wider than the text block for a single-column book. |
| `band_break_font_size` | number | 12 | A line this size or larger (or wider than `wide_line_fraction`) starts a new horizontal band. |
| `wide_line_fraction` | number | 0.55 | A line wider than this fraction of the page width is full-width. |
| `folio_edge_fraction` | number | 0.08 | Top and bottom band (fraction of page height) searched for the printed page number. |
| `folio_max_font_size` | number | 11 | Largest font a folio can be set in. |
| `contents_scan_pages` | int | 40 | How many leading pages the printed-Contents fallback reads. |
| `section_heading_min_size` | number | 13 | Smallest font for a section heading matched by `patterns.section_heading`. |
| `example_min_size` | number | 11 | Smallest font for a bold example title. |
| `exercise_number_style.size` | number | none (any) | Font size of exercise numbers (matched within 0.6 pt). |
| `exercise_number_style.font_contains` | string | none (any) | Substring of the exercise-number font (case-insensitive). |
| `exercise_number_style.max_x_from_margin` | number | 6 | How far from a column margin the number may sit. |
| `exercise_number_style.column_margins_x` | list of numbers | none | Fixed left margins. Without it, each column's leftmost line on the page is its margin. |

### patterns

| Field | Default | Meaning |
|---|---|---|
| `toc_chapter` | `^(?:Chapter\s+)?(\d{1,2})\b[\s:.-]*(.*)$` | Level-1 bookmark that is a chapter: groups (number, title). Case-insensitive. |
| `toc_section` | `^(\d{1,2}\.\d{1,2})\s+(.*)$` | Bookmark that is a section: groups (number, title). |
| `contents_chapter` | `CHAPTER\s*(\d{1,2})\s*\n?\s*([^\n]+?)\s{2,}(\d{1,4})\s*\n` | Fallback only: a chapter line in the printed Contents text, groups (number, title, printed page). |
| `header_chapter` | `Chapter\s+(\d{1,2})` | Last fallback: chapter number found in the running header. |
| `folio_fallback` | `["^(\d{1,3})\s+Chapter\s+\d+\b", "^.+?\s+(\d{1,3})$"]` | Header lines that carry the folio with other text; group 1 is the page. |
| `section_heading` | `^(\d{1,2})\.(\d{1,2})\s+([A-Z][A-Z0-9 ,:;'\-–()/&]+)$` | Section heading in the body: groups (chapter, section, title). |
| `exercise_ref` | `^(\d{1,2})\.(\d{1,3})\b` | Exercise number at the start of a line: groups (chapter, number). |
| `exercise_block_start` | `["EXERCISES"]` | Headings that open an exercise block (case-insensitive). |
| `exercise_block_end` | `["KEY WORDS", "DATA FILES", "REFERENCES", "APPENDIX"]` | Band-breaking headings that close a block. |
| `exercise_groups` | `[{"match": "CHAPTER EXERCISES", "name": "Chapter Exercises and Applications"}, {"match": "BASIC", "name": "Basic"}, {"match": "APPLICATION", "name": "Application"}]` | First `match` contained in the block heading names the group (`group_name`). |
| `exercise_group_default` | `"Basic"` | Group when no `match` applies and no group is open yet. |
| `example` | `^\W*Example\s+(\d{1,2}\.\d{1,3})\s*(.*)$` | Bold example title: groups (ref, rest). |
| `example_method` | `\(([^)]+)\)\s*$` | Method in parentheses at the end of an example title. |
| `table` | `^Table\s+(\d{1,2}\.\d{1,3}[a-z]?)\s*(.*)$` | Bold table caption: groups (ref, title). |
| `figure` | `^Figure\s+(\d{1,2}\.\d{1,3})(?:\(([a-z])\))?\s*(.*)$` | Bold figure caption: groups (ref, sub-letter, title). |
| `keywords_heading` | `"KEY WORDS"` | Heading of the key-term list. |
| `datafiles_heading` | `"DATA FILES"` | Heading of the data-file list. |
| `keyword_line` | `^(.+?),\s*(\d{1,3})\s*$` | Key-term entry: groups (term, printed page). Wrapped entries are joined first. |
| `datafile_line` | `^([A-Za-z0-9_&\-\.' ]+?),\s*([\d,\s]+)$` | Data-file entry: groups (name, printed pages). |
| `bullet` | `^[•▪●\-*]\s*` | Bullet glyph at the start of a list entry. Some PDFs extract bullets as `·`. |

### other blocks

| Field | Type | Meaning |
|---|---|---|
| `back_matter.appendix_tables_printed_page` | int | Printed page where appendix tables start (Contents fallback only). |
| `back_matter.index_printed_page` | int | Printed page where the Index starts (Contents fallback only). |
| `ground_truth.<chapter>` | object | Hand counts checked by the dry run: `exercises`, `examples`, `tables`, `figures` (ints) and `printed_pages` `[first, last]`. Other keys are allowed as notes. |

## pdf_ingest.py

Chapters come from the chapter-opener line on the page (not from bookmarks, which can be wrong). Sections come from the printed Contents and get refs by position (`3.4`, `3.4.1`, marked `extra.synthetic_ref`). Rows are classed by font, size and position: `head` (running head/folio), `foot`, `caption`, `drop` (drop cap), `title`, `h1`–`h3`, `p` (prose) and `ex` (exhibit or table content). Run `debug --pages` to see the class of every row.

### source (page model)

| Field | Type | Default | Meaning |
|---|---|---|---|
| `folio_offset` | int | **required** | pdf page minus printed page for arabic folios. |
| `first_arabic_pdf_page` | int | 1 | First pdf page with an arabic folio. |
| `last_printed_pdf_page` | int | last page | Last pdf page that gets a printed number. |
| `front_matter_offset` | int or null | null (no roman pages) | pdf page minus roman page number for pages 2 to `first_arabic_pdf_page - 1`. Also maps roman Contents entries (e.g. an Introduction section on p. ii) to their pdf page; without it such entries are skipped with a build note. |
| `contents_pdf_pages` | `[first, last]` | none | The printed Contents. Without it no section items or Contents refs are made. |
| `index_pdf_pages` | `[first, last]` | none | The printed Index. Key-term items need it: an italic term becomes a `keyword` only if it is in the Index. |
| `zones` | list of `{name, pdf: [first, last]}` | `[]` | Prose outside the chapters (Foreword, Introduction) that should still become passages. |
| `parts` | object `{"<chapter>": "Part name"}` | `{}` | Stored on chapter items as `extra.part`. |

### layout.fonts

| Field | Default | Used for |
|---|---|---|
| `body` | `[]` (**set it**) | Body text; also Contents entries and Index entries. |
| `display` | `[]` (**set it**) | Chapter openers, headings, captions, drop caps. |
| `running_head` | = `display` | Running heads at the top of the page. |
| `folio` | = `running_head` | Folios checked against `source.folio_offset`. |
| `footnote` | = `body` | Footnote continuation lines. |
| `caption` | = `display` | Caption lines (also on sideways pages). |
| `contents_label` | = `display` | Chapter labels in the printed Contents ("Chapter 3", "INTRODUCTION"). |
| `italic` | `["Italic"]` | Key-term candidates and run-in `h5` headings. A font that also matches `bold_italic` is not italic. |
| `bold_italic` | `["BoldItalic"]` | Run-in `h4` headings. |
| `bold` | `["Bold"]` | A short bold body line on its own is a side heading (prose). |
| `h3_alt` | `[]` | A second font that marks `h3` headings. |

With `body` or `display` unset the script warns and almost every row is classed `ex`.

### layout.sizes

| Field | Default | Meaning |
|---|---|---|
| `body` | `[9.7, 10.3]` | Body text size. |
| `footnote_max` | 9.3 | Largest footnote size. |
| `caption` | `[9.5, 10.5]` | Caption size. |
| `caption_title` | `[8.5, 9.3]` | Body-font line right under a caption that continues the caption title. |
| `title_min` | 17 | Display text this large is a title (skipped) or an `h1` (see `chapter_title`). |
| `chapter_opener_min` | 17 | Smallest size of the chapter-opener line. |
| `chapter_title` | `[23, 25]` | Chapter title on the opener page; this size elsewhere in a chapter is an `h1`. |
| `drop_cap_min` | 26 | A single display letter this large is a drop cap. |
| `head_max` | 11.5 | Largest running-head size. |
| `contents_max` | 13 | Contents rows larger than this are ignored. |
| `chapter_appendix_min` | 20 | An `h1` larger than this inside a chapter becomes an `appendix` item. |
| `h1`, `h2`, `h3` | `[11.6, 12.4]`, `[10.6, 11.4]`, `[9.6, 10.4]` | Display-font heading sizes. |
| `h3_alt` | `[10, 11]` | Size for `fonts.h3_alt` headings. |

### layout.geometry

| Field | Default | Meaning |
|---|---|---|
| `head_max_y` | 62 | Rows above this are running heads; Contents and Index rows above it are skipped. |
| `folio_band` | 0.10 | Top/bottom fraction of the page where folios sit. |
| `footnote_min_y` | 150 | A footnote cannot start above this. |
| `left_margin_x` | 72 | Left edge of the text block. |
| `para_indent` | 18 | First-line paragraph indent. |
| `h1_max_x`, `h2_max_x`, `h3_max_x` | 84, 80, 80 | Headings start left of this. |
| `text_max_x0` | 135 | A prose row starts left of this. |
| `wide_row_x1` | 395 | A row ending right of this is full-measure prose. |
| `runin_min_x1` | 300 | A run-in italic heading needs a row at least this long. |
| `para_gap` | 7 | A vertical gap larger than this starts a new paragraph. |

### layout.contents, layout.index, layout.bookmarks

| Field | Default | Meaning |
|---|---|---|
| `contents.chapter_label` | `Chapter (\d{1,2})` | Chapter label line in the Contents (full match). |
| `contents.intro_label` | `"INTRODUCTION"` | Contents label for the zone of that name (matched case-insensitively); its entries count as chapter 0. |
| `contents.end_labels` | `(Afterword\|Bibliography\|Index)` | A label that ends the chapter entries. |
| `contents.level2_x` | 102 | An entry starting at or right of this is level 2. |
| `contents.wrap_x` | 116 | A line starting at or right of this continues the previous title. |
| `index.column_x` | `[72, 258]` | Left edge of each Index column. |
| `index.column_width` | 150 | Column width. |
| `index.continuation_indent` | 16 | Lines indented this much continue the entry above. |
| `index.sub_indent` | 6 | Lines indented this much (but less than the above) are sub-entries. |
| `bookmarks.skip_prefixes` | `["Part "]` | Level-1 bookmarks starting with these are not items. |
| `bookmarks.skip_titles` | `["Contents"]` | Level-1 bookmarks with these exact titles are not items. |
| `bookmarks.skip_regex` | `^(?:Chapter\s+)?\d{1,2}\b` | Level-1 chapter bookmarks (chapters come from the opener line). `""` disables it. Every other level-1 bookmark becomes an `appendix` item, except `Index`. |
| `bookmarks.title_separator` | `" • "` | The item ref is the bookmark title before this separator. |
| `bookmarks.header_min_page` | 5 | Bookmarks on or before this page are not used for page headers. |

### patterns, text, chunking, retrieval

| Field | Default | Meaning |
|---|---|---|
| `patterns.caption` | `^(EXHIBIT\|Exhibit\|FIGURE\|Figure\|TABLE\|Table\|APPENDIX\|Appendix)\s+(\d{1,2})\.(\d{1,3})\s*(?:\(([a-z])\))?\s*(.*)$` | Caption: groups (label, chapter, number, sub-letter, title). |
| `patterns.caption_kinds` | `{"EXHIBIT": "exhibit", "FIGURE": "figure", "TABLE": "table", "APPENDIX": "appendix"}` | Upper-case label to item kind. Every kind must be an allowed item kind. |
| `patterns.mention_labels` | every label except `APPENDIX` | Labels whose in-text mentions ("as Exhibit 3.2 shows") are attached to the caption's passage. |
| `patterns.chapter_opener` | `\^?Chapter (\d{1,2})` | Chapter-opener line (full match), group 1 the number. |
| `text.bullets` | `["■", "•", "▪", "□", "●"]` | Bullet glyphs, stripped and turned into a list flag. |
| `text.keep_upper` | `["I.", "II.", "III.", "IV.", "V."]` | Words kept in this exact form when an ALL-CAPS heading is title-cased (add acronyms like `"NPV"`, `"IPOs"`). |
| `chunking.target_words` | 450 | A passage is closed before it would pass this. |
| `chunking.min_words` | 150 | ...but not before it has this many. |
| `chunking.own_chunk_min_words` | 80 | A captioned exhibit this long (or an image or sideways one) gets its own passage. |
| `chunking.carry_max_words` | 60 | A section lead-in this short is carried into its first sub-section. |
| `retrieval_questions` | `[]` (needed for `retrieval-test`) | List of `{"question": "...", "expect": "<regex on heading_path>"}`. Heading paths look like `Ch 2 <chapter title> > <section> > ...`. Aim for about 8 questions; at least 6 should hit in the top 3. |

## mh_ingest.py (e-textbooks)

The manifest sits in the book folder made by `mh_capture.py`, next to `captures/` and `sections.json`. Section numbers are the reader's own ("12 of 700" means section 12), as listed in `sections.json`.

| Field | Default | Meaning |
|---|---|---|
| `source.type` | none | `"mh-epub-capture"`, for whoever reads the manifest later. |
| `source.first_section` | **required** | First section to read, usually 1. |
| `source.first_chapter_section` | **required** | Sections before this one are front matter (no chapter). Set it to the first chapter opener. |
| `source.last_page_section` | **required** | Last section that carries printed pages, usually the Index. Later sections (figure Text Alternatives) are not pages. |
| `source.index_section` | none | The Index section. Its page markers are stacked at the top, so it is cut by height and its page labels are estimates. |
| `source.figures_jsonl` | **required** | File name (in the book folder) of the figure descriptions. `mh_ingest.py figures` writes it from the Text Alternative sections. |
| `source.front_matter_last` | **required** | Last roman front-matter page (`"xxiv"`), so the build can list printed pages without a page marker. |
| `source.last_printed_page` | **required** | Last arabic printed page. |
| `known_typos`, `retrieval_questions` | `[]` | As for the PDF scripts. `known_typos` entries use `kind` and `ref` as `mh_ingest.py` stores them (`"example"`, `"3-4"`). |

`build` writes two fields back into the manifest: `text_quality` (`"clean"`) and `page_model` (what `pdf_page` means for this book, the printed-to-image map, and the printed pages that are approximate or have no marker). `upload` stores the whole manifest in `tb_books.manifest`, so the Excerpta server can explain the page model.

The chapter, section, box and item rules (Learning Goals, Time Out, Problems and so on) are in the script itself, tuned on one McGraw-Hill title. A title that labels things differently needs a dry run with `build --no-images` and changes in `mh_ingest.py`.

## Checking a manifest

1. `python lookup_ingest.py --manifest M --chapters 1 --no-upload` or `python pdf_ingest.py --manifest M debug --pages <a few>`.
2. Fix the manifest until the dry-run report has no problems (lookup) or the build summary shows matching folios, `contents entries with no heading matched: 0` and gap-free caption numbers (content).
3. Only then upload.
