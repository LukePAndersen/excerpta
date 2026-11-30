-- 0001_books.sql — book tables, search functions and the private page-image bucket for Excerpta.
--
-- Required by the Excerpta server and the ingest scripts. Safe to run more than once.
-- Table names (tb_*) and the default bucket name ('textbooks') are kept for compatibility:
-- a project that already has them keeps working without renaming anything.
--
-- Two layers:
--   lookup layer   tb_books / tb_pages / tb_items. One row per page image, plus an index of the
--                  numbered things in the book (exercises, examples, tables, sections, key terms ...).
--   content layer  tb_chunks. Passages of clean text with a full-text index and a 384-dim
--                  gte-small embedding made by the tb-embed Edge Function. Powers book_ask.
--
-- Access: every table has row level security ON and NO policies, and the anon / authenticated
-- roles get no privileges at all. Only the service-role key (the MCP server and the ingest
-- scripts) can read or write. Every tb_* function is executable by service_role only.

create schema if not exists extensions;
create extension if not exists pg_trgm with schema extensions;
create extension if not exists vector with schema extensions;

-- Resolve vector / gin_trgm_ops / similarity() whether the extensions live in "extensions"
-- (a fresh Supabase project) or in "public" (an older project that already had them there).
set search_path = public, extensions;

-- ---------------------------------------------------------------------------------------------
-- Tables
-- ---------------------------------------------------------------------------------------------

create table if not exists public.tb_books (
  id            text primary key,                 -- short slug, e.g. 'intro-stats'
  course_code   text,
  title         text not null,
  authors       text,
  edition       text,
  isbn          text,
  aliases       text[] not null default '{}',     -- what users type: 'stats', 'intro-stats', '101'
  pdf_pages     int,
  manifest      jsonb not null default '{}'::jsonb, -- the ingest manifest; manifest.notes and
                                                    -- manifest.page_model are read by the server
  ingested_at   timestamptz,
  created_at    timestamptz not null default now()
);

create table if not exists public.tb_pages (
  book_id       text not null references public.tb_books(id) on delete cascade,
  pdf_page      int  not null,                    -- 1-based image number
  printed_page  text,                             -- folio as printed ('198', 'xiv'); "page N" resolves here
  chapter       int,
  section       text,
  header        text,
  body_text     text,                             -- search only; never returned by the server
  image_path    text,                             -- object path inside the bucket
  thumb_path    text,
  tsv           tsvector generated always as (to_tsvector('english', coalesce(body_text, ''))) stored,
  primary key (book_id, pdf_page)
);

create table if not exists public.tb_items (
  id            bigserial primary key,
  book_id       text not null references public.tb_books(id) on delete cascade,
  kind          text not null,                    -- see tb_items_kind_check below
  ref           text not null,                    -- as printed: '5.23', '3-1', 'LG 3-1'
  chapter       int,
  section       text,
  title         text,
  method        text,
  group_name    text,
  start_page    int not null,                     -- pdf_page where the item starts
  end_page      int,                              -- inclusive; null = one page
  printed_page  text,
  snippet       text,
  data_files    text[] not null default '{}',
  suspect       boolean not null default false,   -- known misprint; note in extra.suspect_note
  extra         jsonb not null default '{}'::jsonb,
  unique (book_id, kind, ref)
);

-- Item kinds. src/books.ts ITEM_KINDS must list exactly these.
alter table public.tb_items drop constraint if exists tb_items_kind_check;
alter table public.tb_items add constraint tb_items_kind_check check (kind in (
  'chapter','section','exercise','example','figure','table',
  'equation','definition','keyword','datafile','appendix','index',
  'learning_goal','question','problem','self_test','time_out','box',
  'exhibit'
));

create table if not exists public.tb_chunks (
  id            bigserial primary key,
  book_id       text not null references public.tb_books(id) on delete cascade,
  chapter       int,
  section_ref   text,
  heading_path  text,                             -- 'Chapter 5 > 5.2 Sampling distributions'
  kind          text not null,                    -- 'prose', 'exhibit', 'box' ...
  start_page    int,
  end_page      int,
  printed_start text,
  printed_end   text,
  text          text not null,
  tsv           tsvector generated always as
                  (to_tsvector('english', coalesce(heading_path, '') || ' ' || coalesce(text, ''))) stored,
  embedding     vector(384),                      -- gte-small, mean pooled, normalized
  extra         jsonb not null default '{}'::jsonb
);

-- ---------------------------------------------------------------------------------------------
-- Indexes
-- ---------------------------------------------------------------------------------------------

create index if not exists tb_pages_tsv_idx        on public.tb_pages using gin (tsv);
create index if not exists tb_pages_printed_idx    on public.tb_pages (book_id, printed_page);
create index if not exists tb_items_lookup_idx     on public.tb_items (book_id, kind, ref);
create index if not exists tb_items_chapter_idx    on public.tb_items (book_id, chapter, kind);
create index if not exists tb_items_title_trgm     on public.tb_items using gin (title gin_trgm_ops);
create index if not exists tb_items_method_trgm    on public.tb_items using gin (method gin_trgm_ops);
create index if not exists tb_chunks_tsv_idx       on public.tb_chunks using gin (tsv);
create index if not exists tb_chunks_embedding_idx on public.tb_chunks using hnsw (embedding vector_cosine_ops);
create index if not exists tb_chunks_book_idx      on public.tb_chunks (book_id, chapter);

-- ---------------------------------------------------------------------------------------------
-- Access: RLS on, no policies; service_role only
-- ---------------------------------------------------------------------------------------------

alter table public.tb_books  enable row level security;
alter table public.tb_pages  enable row level security;
alter table public.tb_items  enable row level security;
alter table public.tb_chunks enable row level security;

revoke all on table public.tb_books, public.tb_pages, public.tb_items, public.tb_chunks from anon, authenticated;
grant select, insert, update, delete on table public.tb_books, public.tb_pages, public.tb_items, public.tb_chunks to service_role;
revoke all on sequence public.tb_items_id_seq, public.tb_chunks_id_seq from anon, authenticated;
grant usage, select on sequence public.tb_items_id_seq, public.tb_chunks_id_seq to service_role;
grant usage on schema extensions to service_role;

-- ---------------------------------------------------------------------------------------------
-- Functions (called by the server through POST /rest/v1/rpc/<name>)
-- ---------------------------------------------------------------------------------------------

-- Item counts per kind for one book (book_list).
create or replace function public.tb_book_stats(p_book text)
returns table(kind text, n bigint)
language sql
stable
set search_path = public, extensions
as $$
  select kind, count(*) from public.tb_items where book_id = p_book group by kind order by kind;
$$;

-- Page ranges and a few counts per chapter (book_outline without a chapter).
create or replace function public.tb_chapter_stats(p_book text)
returns table(
  chapter integer, first_pdf integer, last_pdf integer, first_printed text, last_printed text,
  sections bigint, exercises bigint, examples bigint, tables_ bigint, figures bigint,
  keywords bigint, datafiles bigint
)
language sql
stable
set search_path = public, extensions
as $$
  select p.chapter,
         min(p.pdf_page), max(p.pdf_page),
         (array_agg(p.printed_page order by p.pdf_page))[1],
         (array_agg(p.printed_page order by p.pdf_page desc))[1],
         (select count(*) from public.tb_items i where i.book_id = p_book and i.chapter = p.chapter and i.kind = 'section'),
         (select count(*) from public.tb_items i where i.book_id = p_book and i.chapter = p.chapter and i.kind = 'exercise'),
         (select count(*) from public.tb_items i where i.book_id = p_book and i.chapter = p.chapter and i.kind = 'example'),
         (select count(*) from public.tb_items i where i.book_id = p_book and i.chapter = p.chapter and i.kind = 'table'),
         (select count(*) from public.tb_items i where i.book_id = p_book and i.chapter = p.chapter and i.kind = 'figure'),
         (select count(*) from public.tb_items i where i.book_id = p_book and i.chapter = p.chapter and i.kind = 'keyword'),
         (select count(*) from public.tb_items i where i.book_id = p_book and i.chapter = p.chapter and i.kind = 'datafile')
  from public.tb_pages p
  where p.book_id = p_book and p.chapter is not null
  group by p.chapter
  order by p.chapter;
$$;

-- Item counts per (chapter, kind); the outline uses this instead of hardcoded kind columns.
create or replace function public.tb_kind_counts(p_book text)
returns table(chapter integer, kind text, n bigint)
language sql
stable
set search_path = public, extensions
as $$
  select i.chapter, i.kind, count(*) from public.tb_items i
  where i.book_id = p_book group by i.chapter, i.kind order by i.chapter, i.kind;
$$;

-- Fuzzy item search by title / method / ref / snippet (pg_trgm).
-- Dropped first so a changed return type re-applies cleanly; grants are re-applied below.
drop function if exists public.tb_search_items(text, text, text, integer, integer);
create or replace function public.tb_search_items(
  p_book text,
  p_query text,
  p_kind text default null,
  p_chapter integer default null,
  p_limit integer default 10
)
returns table(
  id bigint, kind text, ref text, chapter integer, section text, title text, method text,
  group_name text, start_page integer, end_page integer, printed_page text, snippet text,
  data_files text[], suspect boolean, extra jsonb, score real
)
language sql
stable
set search_path = public, extensions
as $$
  select i.id, i.kind, i.ref, i.chapter, i.section, i.title, i.method, i.group_name,
         i.start_page, i.end_page, i.printed_page, i.snippet,
         i.data_files, i.suspect, i.extra,
         greatest(similarity(coalesce(i.title, ''), p_query),
                  similarity(coalesce(i.method, ''), p_query),
                  similarity(i.ref, p_query),
                  similarity(coalesce(i.snippet, ''), p_query) * 0.8)::real as score
  from public.tb_items i
  where i.book_id = p_book
    and (p_kind is null or i.kind = p_kind)
    and (p_chapter is null or i.chapter = p_chapter)
    and (coalesce(i.title, '') ilike '%' || p_query || '%'
         or coalesce(i.method, '') ilike '%' || p_query || '%'
         or coalesce(i.snippet, '') ilike '%' || p_query || '%'
         or similarity(coalesce(i.title, ''), p_query) > 0.25
         or similarity(coalesce(i.method, ''), p_query) > 0.25)
  order by score desc, i.chapter, i.start_page
  limit greatest(1, least(p_limit, 50));
$$;

-- Full-text page search with a short highlighted headline.
create or replace function public.tb_search_pages(
  p_book text,
  p_query text,
  p_chapter integer default null,
  p_limit integer default 10
)
returns table(
  pdf_page integer, printed_page text, chapter integer, section text, header text, rank real, headline text
)
language sql
stable
set search_path = public, extensions
as $$
  select p.pdf_page, p.printed_page, p.chapter, p.section, p.header,
         ts_rank(p.tsv, websearch_to_tsquery('english', p_query))::real as rank,
         ts_headline('english', coalesce(p.body_text, ''), websearch_to_tsquery('english', p_query),
                     'MaxWords=28, MinWords=12, MaxFragments=2, FragmentDelimiter= … ') as headline
  from public.tb_pages p
  where p.book_id = p_book
    and p.tsv @@ websearch_to_tsquery('english', p_query)
    and (p_chapter is null or p.chapter = p_chapter)
  order by rank desc, p.pdf_page
  limit greatest(1, least(p_limit, 50));
$$;

-- Hybrid passage search: full-text rank and vector similarity fused with Reciprocal Rank Fusion
-- (k = 60). The question's words are OR-ed for the full-text side (a natural-language question
-- rarely has every word in one passage); ranking still favours passages that match more of them.
-- q_embedding comes from tb-embed; PostgREST accepts it as a JSON string "[0.01, ...]".
create or replace function public.tb_search_chunks(
  q text,
  q_embedding vector(384),
  books text[] default null,
  k integer default 8
)
returns table(
  id bigint, book_id text, chapter integer, section_ref text, heading_path text, kind text,
  start_page integer, end_page integer, printed_start text, printed_end text, text text, extra jsonb,
  fts_rank real, similarity real, score real
)
language sql
stable
set search_path = public, extensions
as $$
  with qq as (
    select nullif(replace(plainto_tsquery('english', q)::text, '&', '|'), '')::tsquery as tsq
  ),
  fts as (
    select c.id, ts_rank_cd(c.tsv, qq.tsq) as r,
           row_number() over (order by ts_rank_cd(c.tsv, qq.tsq) desc, c.id) as rn
    from public.tb_chunks c, qq
    where qq.tsq is not null and c.tsv @@ qq.tsq
      and (books is null or c.book_id = any(books))
    order by r desc, c.id
    limit 50
  ),
  vec as (
    select c.id, row_number() over (order by c.embedding <=> q_embedding) as rn
    from public.tb_chunks c
    where c.embedding is not null and (books is null or c.book_id = any(books))
    order by c.embedding <=> q_embedding
    limit 50
  ),
  fused as (
    select coalesce(f.id, v.id) as id, f.r,
           coalesce(1.0 / (60 + f.rn), 0) + coalesce(1.0 / (60 + v.rn), 0) as score
    from fts f full outer join vec v on v.id = f.id
  )
  select c.id, c.book_id, c.chapter, c.section_ref, c.heading_path, c.kind,
         c.start_page, c.end_page, c.printed_start, c.printed_end, c.text, c.extra,
         coalesce(fu.r, 0)::real as fts_rank,
         (1 - (c.embedding <=> q_embedding))::real as similarity,
         fu.score::real as score
  from fused fu join public.tb_chunks c on c.id = fu.id
  order by fu.score desc, c.id
  limit greatest(1, least(k, 50));
$$;

revoke execute on function public.tb_book_stats(text)                              from public, anon, authenticated;
revoke execute on function public.tb_chapter_stats(text)                           from public, anon, authenticated;
revoke execute on function public.tb_kind_counts(text)                             from public, anon, authenticated;
revoke execute on function public.tb_search_items(text, text, text, integer, integer) from public, anon, authenticated;
revoke execute on function public.tb_search_pages(text, text, integer, integer)    from public, anon, authenticated;
revoke execute on function public.tb_search_chunks(text, vector, text[], integer)  from public, anon, authenticated;

grant execute on function public.tb_book_stats(text)                              to service_role;
grant execute on function public.tb_chapter_stats(text)                           to service_role;
grant execute on function public.tb_kind_counts(text)                             to service_role;
grant execute on function public.tb_search_items(text, text, text, integer, integer) to service_role;
grant execute on function public.tb_search_pages(text, text, integer, integer)    to service_role;
grant execute on function public.tb_search_chunks(text, vector, text[], integer)  to service_role;

-- ---------------------------------------------------------------------------------------------
-- Storage: private bucket for page images and thumbnails
-- ---------------------------------------------------------------------------------------------
-- The bucket name is 'textbooks'. If you change it here, set TEXTBOOK_BUCKET to the same name
-- for the Excerpta server and the ingest scripts. The bucket is forced private on every run; the
-- server hands out short-lived signed URLs instead.

insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('textbooks', 'textbooks', false, 10485760, array['image/png', 'image/jpeg', 'image/webp'])
on conflict (id) do update set public = false;

reset search_path;
