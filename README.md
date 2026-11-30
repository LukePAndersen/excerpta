# Excerpta: Your personal library for AI

*excerpta* (Latin): things picked out.

**Excerpta indexes books you supply, both PDFs and the McGraw-Hill e-textbooks you read in your browser, into your own Supabase project, and serves them to Claude (or any MCP app) through a small, self-hosted MCP server.** Ask for "exercise 5.23", "table 1.4" or "page 198" and you get that page exactly as printed. Ask "what does the book say about X" and you get the book's own passages with printed page numbers to cite.

- **Page-accurate.** Every page is stored as an image, and printed page numbers resolve through the book's own folios, so a citation points at the page in your copy.
- **E-textbooks, not just PDFs.** `ingest/mh_capture.py` saves a McGraw-Hill e-textbook from the browser reader you already sign in to, and `mh_ingest.py` turns it into page images, numbered items and clean passages. See [E-textbooks](ingest/README.md#add-an-e-textbook-mcgraw-hill-ebook-reader).
- **Two layers.** A lookup layer (numbered items and page images) for any PDF, and a content layer (passages with keyword + semantic search) for PDFs whose text extracts cleanly.
- **Yours.** One deployment, one Supabase project, your books. No outside AI account: embeddings come from Supabase's built-in `gte-small` model.
- **Read-only.** The server never writes; the ingest scripts on your own computer do the writing.
- **Remote or local.** Runs as a remote connector reachable from Claude on the web, desktop and phone, or locally over stdio.
- **One skill** (`book`) that turns the tools into `/book stats 5.23`, `/book finance what does the book say about the cost of capital`, walk-throughs and worked answers.

No book content is included. Only index books you have the right to use. Keep your Supabase project and bucket private.

## Contents

- [Tools](#tools)
- [How it fits together](#how-it-fits-together)
- [Quick start](#quick-start)
- [Authentication: header or URL path](#authentication-header-or-url-path)
- [Skill](#skill)
- [Companion: Pensum](#companion-pensum)
- [Configuration reference](#configuration-reference)
- [Local development](#local-development)
- [Security](#security)

## Tools

All read-only.

| Tool | What it does |
|---|---|
| `book_list` | Books you have indexed, their aliases, item counts, per-book `notes`, and whether they're ready for `book_ask`. |
| `book_outline` | A book's chapter map, or one chapter in detail (sections, exercise groups, examples, tables, figures, key terms). |
| `book_find` | Turns a reference (exercise, problem, example, table, figure, exhibit, section, page, term) into its location. |
| `book_get_pages` | Page images and short-lived links for a reference or page numbers, so you see the item as printed. |
| `book_search` | Full-text search over pages plus name search over indexed items. Returns locations. |
| `book_ask` | "What does the book say about X": the most relevant passages as text, with printed page numbers. |

References accept dots or hyphens (`3.1` = `3-1`), ranges (`5.23-5.27`), kinds (`problem 3-1`, `example 6.2`, `table A-1`, `figure 1.15b`, `exhibit 3.12`, `section 5.2`), printed pages (`page 198`, `page xiv`), PDF pages (`pdf 221`) and free text.

## How it fits together

```
your PDF ─────────> ingest/ (on your computer) ──> your Supabase project ──> Excerpta server ──> Claude
McGraw-Hill ──────>   pdf_ingest.py               tb_* tables, private      book_* tools
e-textbook            lookup_ingest.py            bucket, tb-embed
                      mh_capture.py + mh_ingest.py
```

1. [`supabase/`](supabase/README.md): one migration (`0001_books.sql`) and one Edge Function (`tb-embed`).
2. [`ingest/`](ingest/README.md): two heuristic PDF ingesters, an e-textbook capture and ingester (`mh_capture.py`, `mh_ingest.py`), and a manifest format ([`ingest/MANIFEST.md`](ingest/MANIFEST.md)). A new publisher's layout needs a dry run and some tuning.
3. `src/`: the MCP server.

The tables keep the names `tb_books`, `tb_pages`, `tb_items`, `tb_chunks` and the default bucket is `textbooks`, for compatibility with existing projects. Nothing about them is specific to textbooks.

## Quick start

### 1. Supabase

Create your own Supabase project, apply `supabase/migrations/0001_books.sql`, and deploy the `tb-embed` Edge Function. Follow [`supabase/README.md`](supabase/README.md). Note the project URL and the service-role key (or a `sb_secret_...` key).

**Free tier:** page images are most of a book's size. At 150-200 dpi a long book can approach the Supabase free-tier storage limit on its own. Check your plan's limits before uploading several books.

### 2. Index a book

On your own computer, with a PDF or a McGraw-Hill e-textbook you have the right to use:

```sh
cd ingest
python -m pip install -r requirements.txt
cp .env.example .env        # SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, optional TB_EMBED_SECRET
```

Then follow [`ingest/README.md`](ingest/README.md): start from an example manifest, dry-run one chapter, tune, upload, verify.

### 3. Configure the server

```sh
cp .env.example .env
openssl rand -hex 32      # paste the output into MCP_AUTH_TOKEN
```

| Variable | Value |
|---|---|
| `SUPABASE_URL` | `https://YOUR-PROJECT-REF.supabase.co` |
| `SUPABASE_SERVICE_ROLE_KEY` | Service-role JWT or `sb_secret_...` key. Server-side only. |
| `MCP_AUTH_TOKEN` | A random secret of at least 24 characters (HTTP transport only). Every client must present it. |

Set `TB_EMBED_SECRET` too if you set one on the function. Everything else is optional; see [Configuration reference](#configuration-reference).

### 4. Deploy

The server needs a public HTTPS URL for Claude on the web and phone to reach it.

**Railway** (the repo includes `railway.json`):

1. Fork this repo and create a Railway project from your fork. Railway builds the `Dockerfile` and health-checks `/health`.
2. Under **Variables**, add `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `MCP_AUTH_TOKEN` (and `TB_EMBED_SECRET` if used) and, for claude.ai, `AUTH_IN_PATH=true` ([why](#authentication-header-or-url-path)). Railway sets `PORT` itself.
3. Under **Networking**, generate a domain. Your MCP URL is `https://<your-domain>/mcp`.

**Docker** (any host that runs containers):

```sh
docker build -t excerpta .
docker run -d --name excerpta -p 3000:3000 --env-file .env excerpta
curl http://localhost:3000/health          # {"ok":true}
```

The server keeps no state on disk. Put it behind HTTPS (a reverse proxy or tunnel) before you connect a remote client. If more than one proxy sits in front of it, set `TRUST_PROXY` to the number of hops.

### 5. Connect Claude

**claude.ai (web, desktop app and mobile).** Add a custom connector in Claude's connector settings (available on plans that support custom connectors). Many accounts can't attach a custom header to a connector, so set `AUTH_IN_PATH=true` on the server and use this URL:

```
https://<your-domain>/mcp/<MCP_AUTH_TOKEN>
```

Name the connector `Excerpta`; the skill refers to "the Excerpta connector".

**Claude Code** (header auth, no `AUTH_IN_PATH` needed):

```sh
claude mcp add --transport http excerpta https://<your-domain>/mcp \
  --header "Authorization: Bearer <MCP_AUTH_TOKEN>"
```

**Other MCP clients that can set headers** (Cursor, VS Code with GitHub Copilot, Gemini CLI and others): URL `https://<your-domain>/mcp`, header `Authorization: Bearer <MCP_AUTH_TOKEN>`.

**ChatGPT** (Developer Mode; not tested yet). ChatGPT can't send a custom header, so set `AUTH_IN_PATH=true` on the server, create a connector with authentication set to **No auth**, and use `https://<your-domain>/mcp/<MCP_AUTH_TOKEN>` as its URL. The `book` skill is written for Claude, so in ChatGPT you get the tools without it.

**Local only (stdio).** No HTTP server, no `MCP_AUTH_TOKEN`. Build once (`npm ci && npm run build`), then point a desktop client at it:

```json
{
  "mcpServers": {
    "excerpta": {
      "command": "node",
      "args": ["/absolute/path/to/excerpta/dist/index.js"],
      "env": {
        "TRANSPORT": "stdio",
        "SUPABASE_URL": "https://YOUR-PROJECT-REF.supabase.co",
        "SUPABASE_SERVICE_ROLE_KEY": "replace_me"
      }
    }
  }
}
```

### 6. Check it

Ask Claude: "Use the Excerpta connector's `book_list` tool." You should see the books you indexed. Then install the [skill](#skill).

## Authentication: header or URL path

The MCP endpoint is public, so the token is what keeps it private. There are two ways to send it:

| | Bearer header (always on) | Token in path (`AUTH_IN_PATH=true`) |
|---|---|---|
| URL | `https://<host>/mcp` | `https://<host>/mcp/<MCP_AUTH_TOKEN>` |
| Sent as | `Authorization: Bearer <MCP_AUTH_TOKEN>` | part of the URL |
| Works with | Claude Code, most MCP clients | claude.ai and ChatGPT connectors that can't set headers |
| Risk | Header rarely ends up anywhere visible | URLs leak more easily: screenshots, shared settings, browser history, proxy logs |

Both use a constant-time comparison. The server redacts the token from its own log lines. The bearer header keeps working when `AUTH_IN_PATH` is on. With `AUTH_IN_PATH=true` the token must be URL-safe (letters, digits, `.`, `_`, `~`, `-`); `openssl rand -hex 32` output is.

**If the token leaks, rotate it:** generate a new `MCP_AUTH_TOKEN`, redeploy, and update every connector. OAuth is not supported in this version.

After 10 failed auth attempts from one IP within 10 minutes, that IP gets `429` for 10 minutes. A request with the correct token is never blocked.

## Skill

[`skills/book/SKILL.md`](skills/book/SKILL.md) (`/book`, also `/textbook` and `/tb`) has four modes: **PULL** a reference as printed, **ASK** what the book says (with page citations, and a plain "the book doesn't cover this" when it doesn't), **WALK** through a problem one step at a time, and **ANSWER** with full work (recomputed with code when a code tool is available). Details in [`skills/README.md`](skills/README.md).

**Claude Code:** this repo is also a plugin marketplace.

```
/plugin marketplace add LukePAndersen/excerpta
/plugin install excerpta@excerpta
```

Plugin skills are namespaced, so you run it as `/excerpta:book stats 5.23`, or just ask ("pull exercise 5.23 from my stats book").

**claude.ai:** zip the skill folder (`cd skills && zip -r book.zip book`) and upload the skill folder as a zip in Claude's skill settings. The uploaded skill keeps its plain name (`book`).

The plugin contains the skill only. It does not configure the connector, because the URL and token are yours; add the connector as in [step 5](#5-connect-claude).

## Companion: Pensum

[Pensum](https://github.com/LukePAndersen/pensum) is a separate, self-hosted Canvas LMS MCP server. It is optional. With both connectors in the same conversation, the `book` skill's "from an assignment" mode (`/book stats assignment homework 4`) reads an assignment's description through Pensum and pulls every book reference it lists. Without Pensum that mode is skipped, and everything else works on its own.

## Configuration reference

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `SUPABASE_URL` | yes | | `https://YOUR-PROJECT-REF.supabase.co` (any `https://` URL is accepted for self-hosted Supabase) |
| `SUPABASE_SERVICE_ROLE_KEY` | yes | | Service-role JWT or `sb_secret_...` key |
| `MCP_AUTH_TOKEN` | when `TRANSPORT=http` | | Client secret, at least 24 characters |
| `TRANSPORT` | no | `http` | `http` (remote, `/mcp`) or `stdio` (local) |
| `PORT` | no | `3000` | Listen port; most hosts set it |
| `AUTH_IN_PATH` | no | `false` | Also accept `/mcp/<MCP_AUTH_TOKEN>` |
| `TRUST_PROXY` | no | `1` | Reverse-proxy hops in front of the server, used to find the client IP for the rate limit. `0` if none. |
| `TEXTBOOK_BUCKET` | no | `textbooks` | Storage bucket for page images; must match the migration and `ingest/.env` |
| `TB_EMBED_SECRET` | no | service-role key | Bearer token for the `tb-embed` Edge Function |

A bad or missing value stops the server at startup with a message naming each variable to fix.

## Local development

Node 22 or newer.

```sh
npm ci
npm run build
npm test                                  # builds, then runs test/*.test.mjs (no network)
node --env-file=.env dist/index.js        # HTTP server on PORT
npm run stdio                             # stdio transport (SUPABASE_* must be in the environment)
```

Routes: `GET /health` returns `{"ok":true}` and nothing else. `POST /mcp` is the Streamable HTTP endpoint (stateless, JSON responses); `GET` and `DELETE` on it return `405`. With `AUTH_IN_PATH=true`, the same routes also exist at `/mcp/<MCP_AUTH_TOKEN>`.

## Security

Short version: anyone with `MCP_AUTH_TOKEN` can read every book you indexed through the server, and anyone with the Supabase service-role key can read and change your whole project. Keep both out of git and chats, rotate them if they leak, and prefer the header over the URL path when your client allows it. Read [SECURITY.md](SECURITY.md) for the threat model and how to report a vulnerability.

## License

MIT. See [LICENSE](LICENSE).
