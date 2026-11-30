# Supabase setup

Excerpta keeps everything in **your own** Supabase project: the page index, the passages, the
page images (in a private Storage bucket) and the `tb-embed` Edge Function that makes
embeddings. Nothing here is shared with anyone else, and no book content is included. Only
index books you have the right to use.

```
supabase/
  migrations/0001_books.sql       tables, search functions, private "textbooks" bucket
  functions/tb-embed/index.ts     Edge Function: gte-small embeddings for book_ask and ingest
```

**Names kept for compatibility.** The tables are still called `tb_books`, `tb_pages`, `tb_items`
and `tb_chunks`, and the default bucket is still `textbooks`, so a project that already has these
tables and that bucket works as is. Nothing about them is specific to textbooks: any PDF book fits.

## 1. Create a project

Create a project at supabase.com (the free tier is enough to start). From **Project Settings > API**
note the project URL (`https://YOUR-PROJECT-REF.supabase.co`) and the **service-role** key (or a
new-style **secret** key, `sb_secret_...`). The Excerpta server and the ingest scripts need both:

```
SUPABASE_URL=https://YOUR-PROJECT-REF.supabase.co
SUPABASE_SERVICE_ROLE_KEY=<service-role or secret key>
```

The service-role key bypasses row level security. Keep it on the server and in your local
`.env` only. Never put it in a browser, a client app, a repo, or a chat.

## 2. Apply the migration

`0001_books.sql` is idempotent (safe to run again).

**Option A: SQL editor.** In the dashboard open **SQL Editor**, paste the contents of
`migrations/0001_books.sql` and run it.

**Option B: Supabase CLI.** From the repo root:

```sh
supabase login
supabase init            # only if supabase/config.toml does not exist yet; keeps these files
supabase link --project-ref YOUR-PROJECT-REF
supabase db push
```

What the migration creates:

- Extensions `pg_trgm` and `vector` in the `extensions` schema.
- Tables `tb_books`, `tb_pages`, `tb_items`, `tb_chunks`. Row level security is **on** with
  **no policies**, and the `anon` / `authenticated` roles get no privileges, so only the
  service-role key can read or write them.
- Functions `tb_book_stats`, `tb_chapter_stats`, `tb_kind_counts`, `tb_search_items`,
  `tb_search_pages`, `tb_search_chunks`, each with a fixed `search_path` and executable by
  `service_role` only.
- A **private** Storage bucket `textbooks` for page images and thumbnails (10 MB per file,
  PNG/JPEG/WebP). Re-running the migration sets it back to private if it was made public.

If you rename the bucket, change it in `0001_books.sql` and set `TEXTBOOK_BUCKET` to the
same name for the server and the ingest scripts.

## 3. Deploy the tb-embed Edge Function

`book_ask` and the ingest scripts turn text into 384-dimension embeddings with Supabase's
built-in `gte-small` model, so there is no outside AI account or key. Deploy it with JWT
verification turned off; the function checks its own secret instead:

```sh
supabase functions deploy tb-embed --no-verify-jwt
```

Then choose who may call it. **Recommended:** set a dedicated secret and give the same value to
the Excerpta server and the ingest scripts as `TB_EMBED_SECRET`:

```sh
supabase secrets set TB_EMBED_SECRET="$(openssl rand -hex 32)"
supabase secrets list   # shows the name, not the value; keep your copy of the value
```

How the function authorizes a request (`Authorization: Bearer <token>`):

- If `TB_EMBED_SECRET` is set, the token must equal it. Nothing else is accepted.
- Otherwise the token must be the project's service-role key (legacy JWT key or a new
  `sb_secret_...` key).

Comparison is constant-time, and the function never reads or trusts JWT claims. Anyone with the
token can spend your Edge Function quota, so treat it like a password and rotate it with
`supabase secrets set` if it leaks.

Request: `POST /functions/v1/tb-embed` with `{ "texts": ["..."] }` returns
`{ "model": "gte-small", "dims": 384, "embeddings": [[...]] }`. Up to 32 texts per request, each
cut to 8,000 characters. Edge Functions have a small CPU budget per request, so **send one text
per request** where you can; large batches can time out.

## 4. Index a book

See `../ingest/README.md`. The ingest scripts fill `tb_books`, `tb_pages`, `tb_items` and
`tb_chunks` and upload page images to the bucket.

## Storage and the free tier

Page images are the largest part of a book. At 150-200 dpi a long book can take several
hundred MB, and the free tier's database and file storage limits are small (check your plan's
current limits on the Supabase pricing page). Render at a lower dpi, index fewer books, or move
to a paid plan if you get close. Embeddings and page text are small by comparison.

## Security checklist

- Keep the `textbooks` bucket **private**. The server hands out short-lived signed URLs.
- Do not add RLS policies to the `tb_*` tables; the server uses the service-role key.
- Keep `SUPABASE_SERVICE_ROLE_KEY` and `TB_EMBED_SECRET` out of git (`.env` is ignored).
- Rotate keys from the dashboard (and `TB_EMBED_SECRET` with `supabase secrets set`) if one leaks.
