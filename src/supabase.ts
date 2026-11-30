/**
 * Minimal Supabase REST client for the book tools.
 * PostgREST (tables + rpc), Storage (signed URLs, object download) and Edge Functions over fetch —
 * no SDK dependency: auth, timeouts, useful errors.
 *
 * Uses the service-role key (legacy JWT or new sb_secret_… key): the tb_* tables and the
 * private page-image bucket have RLS on with no policies, so nothing else can read them. The key
 * only ever lives in the host's environment variables (or a local .env), never in code or chat.
 */
import { log, redactUpstream } from "./redact.js";

export interface SupabaseConfig {
  url: string;
  serviceKey: string;
  bucket: string;
  /** Bearer secret for the tb-embed Edge Function. Defaults to the service key. */
  embedSecret?: string;
}

/** Three dot-separated base64url parts (a legacy Supabase JWT key). */
export function looksLikeJwt(key: string): boolean {
  return /^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(key);
}

export class SupabaseError extends Error {
  constructor(
    message: string,
    public readonly status?: number,
  ) {
    super(message);
    this.name = "SupabaseError";
  }
}

const REQUEST_TIMEOUT_MS = 20_000;

export class SupabaseClient {
  private readonly url: string;
  private readonly key: string;
  private readonly embedSecret: string;
  readonly bucket: string;

  constructor(config: SupabaseConfig) {
    this.url = config.url.trim().replace(/\/+$/, "");
    this.key = config.serviceKey.trim();
    this.embedSecret = config.embedSecret?.trim() || this.key;
    this.bucket = config.bucket;
    if (!/^https:\/\/[^\s/]+/i.test(this.url)) {
      throw new SupabaseError("SUPABASE_URL must be an https:// URL, e.g. https://YOUR-PROJECT-REF.supabase.co");
    }
    if (!/^https:\/\/[a-z0-9-]+\.supabase\.co$/i.test(this.url)) {
      log("[excerpta] warning: SUPABASE_URL is not a *.supabase.co project URL; continuing (self-hosted or proxied Supabase).");
    }
    if (this.key.length < 20) throw new SupabaseError("SUPABASE_SERVICE_ROLE_KEY is missing or too short.");
  }

  /** apikey on every request; Authorization only for JWT-style keys (sb_secret_… keys are not JWTs). */
  headers(extra: Record<string, string> = {}): Record<string, string> {
    const h: Record<string, string> = { apikey: this.key };
    if (looksLikeJwt(this.key)) h.Authorization = `Bearer ${this.key}`;
    return { ...h, ...extra };
  }

  private async request(path: string, init: RequestInit = {}): Promise<Response> {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), REQUEST_TIMEOUT_MS);
    try {
      const res = await fetch(`${this.url}${path}`, { ...init, signal: ctrl.signal });
      if (!res.ok) {
        let detail = "";
        try {
          detail = redactUpstream(await res.text());
        } catch {
          /* ignore */
        }
        throw new SupabaseError(`Supabase ${res.status} on ${path.split("?")[0]}: ${detail || res.statusText}`, res.status);
      }
      return res;
    } catch (err) {
      if (err instanceof SupabaseError) throw err;
      if ((err as Error).name === "AbortError") throw new SupabaseError(`Supabase request timed out after ${REQUEST_TIMEOUT_MS / 1000}s: ${path}`);
      throw new SupabaseError(`Supabase request failed: ${redactUpstream((err as Error).message)}`);
    } finally {
      clearTimeout(timer);
    }
  }

  /** GET /rest/v1/<table>?<PostgREST filters>. `params` values are raw PostgREST operators, e.g. { book_id: "eq.intro-stats" }. */
  async select<T>(table: string, params: Record<string, string>, opts: { limit?: number; order?: string } = {}): Promise<T[]> {
    const qs = new URLSearchParams(params);
    if (opts.order) qs.set("order", opts.order);
    if (opts.limit) qs.set("limit", String(opts.limit));
    const res = await this.request(`/rest/v1/${table}?${qs.toString()}`, { headers: this.headers() });
    return (await res.json()) as T[];
  }

  /** POST /rest/v1/rpc/<fn> */
  async rpc<T>(fn: string, args: Record<string, unknown>): Promise<T[]> {
    const res = await this.request(`/rest/v1/rpc/${fn}`, {
      method: "POST",
      headers: this.headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(args),
    });
    return (await res.json()) as T[];
  }

  /** POST /functions/v1/<name> — an Edge Function, called with Bearer TB_EMBED_SECRET (or the service key). */
  async invoke<T>(name: string, body: unknown): Promise<T> {
    const res = await this.request(`/functions/v1/${name}`, {
      method: "POST",
      headers: { apikey: this.key, Authorization: `Bearer ${this.embedSecret}`, "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    return (await res.json()) as T;
  }

  /** Time-limited URL to a private object. */
  async signedUrl(path: string, expiresInSec: number): Promise<string> {
    const res = await this.request(`/storage/v1/object/sign/${this.bucket}/${path}`, {
      method: "POST",
      headers: this.headers({ "Content-Type": "application/json" }),
      body: JSON.stringify({ expiresIn: expiresInSec }),
    });
    const body = (await res.json()) as { signedURL?: string };
    if (!body.signedURL) throw new SupabaseError(`No signedURL returned for ${path}`);
    return `${this.url}/storage/v1${body.signedURL}`;
  }

  /** Download a private object's bytes (for inline image content). */
  async download(path: string): Promise<{ bytes: Buffer; mimeType: string }> {
    const res = await this.request(`/storage/v1/object/${this.bucket}/${path}`, { headers: this.headers() });
    const mimeType = res.headers.get("content-type") ?? "application/octet-stream";
    return { bytes: Buffer.from(await res.arrayBuffer()), mimeType };
  }
}
