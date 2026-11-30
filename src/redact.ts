/**
 * Redaction for anything that leaves the server as error text or a log line.
 * Upstream services (Supabase Storage, PostgREST, Edge Functions) sometimes echo request URLs, tokens or
 * signed links in their error bodies; none of that should reach a client.
 */

/** Max characters of upstream (Supabase) error text passed on to clients. */
export const UPSTREAM_ERROR_MAX = 200;

const PATTERNS: Array<[RegExp, string | ((m: string, ...g: string[]) => string)]> = [
  // Bearer <anything>
  [/\bBearer\s+[^\s"',;]+/gi, "Bearer [redacted]"],
  // URLs with a query string: keep origin + path, drop the query
  [/\bhttps?:\/\/[^\s"'<>?]+\?[^\s"'<>]*/gi, (m) => `${m.slice(0, m.indexOf("?"))}?[redacted]`],
  // JWTs (three base64url parts)
  [/\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b/g, "[redacted-jwt]"],
  // Supabase new-style keys
  [/\bsb_(?:secret|publishable)_[A-Za-z0-9_-]+/g, "[redacted-key]"],
  // Any other long base64 / hex-looking run
  [/[A-Za-z0-9+/_=-]{40,}/g, "[redacted]"],
];

/** Redact secrets and secret-bearing URLs from free text. */
export function redact(text: string, extraSecrets: string[] = []): string {
  let out = text;
  for (const s of extraSecrets) {
    if (s && s.length >= 8) out = out.split(s).join("[redacted]");
  }
  for (const [re, rep] of PATTERNS) out = out.replace(re, rep as never);
  return out;
}

/** Redact, then cap at `max` characters with a visible marker. */
export function redactUpstream(text: string, max = UPSTREAM_ERROR_MAX): string {
  const clean = redact(text).replace(/\s+/g, " ").trim();
  return clean.length <= max ? clean : `${clean.slice(0, max)}…`;
}

const logSecrets: string[] = [];

/** Register a secret (e.g. MCP_AUTH_TOKEN) that must never appear in a log line. */
export function addLogSecret(secret: string | undefined): void {
  if (secret && !logSecrets.includes(secret)) logSecrets.push(secret);
}

/** console.error with redaction. stderr is safe for both transports (stdout is the stdio channel). */
export function log(...parts: unknown[]): void {
  const text = parts
    .map((p) => (p instanceof Error ? `${p.name}: ${p.message}` : typeof p === "string" ? p : JSON.stringify(p)))
    .join(" ");
  console.error(redact(text, logSecrets));
}
