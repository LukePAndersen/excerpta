// Edge Function tb-embed: text embeddings for the book content layer.
//
// POST { "texts": ["...", ...] }  ->  { model, dims, embeddings: number[][] }
//
// Uses Supabase's built-in gte-small model (384 dims, mean pooled, normalized), so there is no
// outside API account or key. The Excerpta server calls it with one question per request; the ingest
// scripts call it for passages.
//
// Deploy with:  supabase functions deploy tb-embed --no-verify-jwt
//
// Auth: the gateway does NOT check a JWT (--no-verify-jwt). This function compares the Bearer
// token, in constant time, to the TB_EMBED_SECRET secret if it is set, otherwise to the
// project's service-role key (SUPABASE_SERVICE_ROLE_KEY, or a key in SUPABASE_SECRET_KEYS).
// It never decodes or trusts JWT claims.
//
// Limits: at most MAX_TEXTS texts per request, each cut to MAX_CHARS characters. Edge Functions
// have a small CPU budget per request, so send ONE text per request where you can; batches
// close to MAX_TEXTS can hit the limit and fail with a 546/500.
import "jsr:@supabase/functions-js@2/edge-runtime.d.ts";

// deno-lint-ignore no-explicit-any
const session = new (globalThis as any).Supabase.ai.Session("gte-small");

const MAX_TEXTS = 32;
const MAX_CHARS = 8000;
// Generous upper bound on the request body (JSON escaping can grow text several times).
const MAX_BODY_BYTES = MAX_TEXTS * MAX_CHARS * 6 + 4096;

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

const encoder = new TextEncoder();

/** Constant-time string comparison: hash both sides, then compare the digests byte by byte. */
async function safeEqual(a: string, b: string): Promise<boolean> {
  const [da, db] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(a)),
    crypto.subtle.digest("SHA-256", encoder.encode(b)),
  ]);
  const x = new Uint8Array(da);
  const y = new Uint8Array(db);
  let diff = 0;
  for (let i = 0; i < x.length; i++) diff |= x[i] ^ y[i];
  return diff === 0;
}

/**
 * The tokens this function accepts. TB_EMBED_SECRET, if set, is the only one. Otherwise the
 * project's service-role key: the legacy SUPABASE_SERVICE_ROLE_KEY, plus any new-style secret
 * key (sb_secret_...) the platform injects in SUPABASE_SECRET_KEYS.
 */
function expectedTokens(): string[] {
  const secret = Deno.env.get("TB_EMBED_SECRET")?.trim();
  if (secret) return [secret];
  const out: string[] = [];
  const legacy = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")?.trim();
  if (legacy) out.push(legacy);
  try {
    const keys = JSON.parse(Deno.env.get("SUPABASE_SECRET_KEYS") ?? "{}") as Record<string, unknown>;
    for (const v of Object.values(keys ?? {})) if (typeof v === "string" && v.trim()) out.push(v.trim());
  } catch {
    /* not set or not JSON: ignore */
  }
  return out;
}

async function authorized(req: Request): Promise<boolean> {
  const header = req.headers.get("authorization") ?? "";
  const m = /^Bearer\s+(.+)$/i.exec(header.trim());
  const token = m ? m[1].trim() : "";
  if (!token) return false;
  let ok = false;
  // Compare against every candidate (no early exit) so timing does not depend on which matched.
  for (const expected of expectedTokens()) if (await safeEqual(token, expected)) ok = true;
  return ok;
}

Deno.serve(async (req: Request) => {
  if (req.method !== "POST") return json({ error: "POST only" }, 405);
  if (!(await authorized(req))) return json({ error: "unauthorized" }, 401);

  const declared = Number(req.headers.get("content-length") ?? "0");
  if (declared > MAX_BODY_BYTES) return json({ error: "request body too large" }, 413);

  let texts: unknown;
  try {
    const raw = await req.text();
    if (raw.length > MAX_BODY_BYTES) return json({ error: "request body too large" }, 413);
    texts = (JSON.parse(raw) as { texts?: unknown })?.texts;
  } catch {
    return json({ error: "body must be JSON: { texts: string[] }" }, 400);
  }
  if (
    !Array.isArray(texts) ||
    texts.length === 0 ||
    texts.length > MAX_TEXTS ||
    texts.some((t) => typeof t !== "string")
  ) {
    return json({ error: `texts must be an array of 1-${MAX_TEXTS} strings` }, 400);
  }

  try {
    const embeddings: number[][] = [];
    for (const t of texts as string[]) {
      const v = await session.run(t.slice(0, MAX_CHARS), { mean_pool: true, normalize: true });
      embeddings.push(Array.from(v as ArrayLike<number>));
    }
    return json({ model: "gte-small", dims: 384, embeddings });
  } catch (err) {
    return json({ error: `embedding failed: ${(err as Error).message}` }, 500);
  }
});
