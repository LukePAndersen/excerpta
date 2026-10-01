/**
 * Minimal Supabase REST client for the textbook tools.
 * PostgREST (tables + rpc), Storage (signed URLs, object download) and Edge Functions over fetch —
 * no SDK dependency, same shape as CanvasClient: auth, timeouts, useful errors.
 *
 * Uses the service-role key: the tb_* tables and the private "textbooks" bucket
 * have RLS on with no policies, so nothing else can read them. The key only
 * ever lives in Railway > Variables (or a local .env), never in code or chat.
 */

export interface SupabaseConfig {
  url: string;
  serviceKey: string;
  bucket: string;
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
  readonly bucket: string;

  constructor(config: SupabaseConfig) {
    this.url = config.url.trim().replace(/\/+$/, "");
    this.key = config.serviceKey.trim();
    this.bucket = config.bucket;
    if (!/^https:\/\/[a-z0-9-]+\.supabase\.co$/i.test(this.url)) {
      throw new SupabaseError(`SUPABASE_URL looks wrong: "${this.url}". Expected https://<ref>.supabase.co`);
    }
    if (this.key.length < 40) throw new SupabaseError("SUPABASE_SERVICE_ROLE_KEY is missing or too short.");
  }

  private headers(extra: Record<string, string> = {}): Record<string, string> {
    return { apikey: this.key, Authorization: `Bearer ${this.key}`, ...extra };
  }

  private async request(path: string, init: RequestInit & { raw?: boolean } = {}): Promise<Response> {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), REQUEST_TIMEOUT_MS);
    try {
      const res = await fetch(`${this.url}${path}`, { ...init, signal: ctrl.signal });
      if (!res.ok) {
        let detail = "";
        try {
          detail = (await res.text()).slice(0, 300);
        } catch {
          /* ignore */
        }
        throw new SupabaseError(`Supabase ${res.status} on ${path.split("?")[0]}: ${detail || res.statusText}`, res.status);
      }
      return res;
    } catch (err) {
      if (err instanceof SupabaseError) throw err;
      if ((err as Error).name === "AbortError") throw new SupabaseError(`Supabase request timed out after ${REQUEST_TIMEOUT_MS / 1000}s: ${path}`);
      throw new SupabaseError(`Supabase request failed: ${(err as Error).message}`);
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

  /** POST /functions/v1/<name> — an Edge Function, called with the service-role key (tb-embed requires it). */
  async invoke<T>(name: string, body: unknown): Promise<T> {
    const res = await this.request(`/functions/v1/${name}`, {
      method: "POST",
      headers: this.headers({ "Content-Type": "application/json" }),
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
