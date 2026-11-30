# Security

## Threat model

Excerpta is **single tenant**: one deployment reads one Supabase project and serves only its owner. It has no user accounts, and nothing separates one caller from another. Whoever presents `MCP_AUTH_TOKEN` is treated as you.

What that means:

- **Anyone with `MCP_AUTH_TOKEN` can read every book you indexed** through the server: page images (as short-lived signed links or inline images), passages, item lists and search results. They cannot change anything through the server: every tool is read-only.
- **The Supabase service-role key never leaves the server.** It bypasses row level security and can read, change or delete everything in the project. It belongs in the server's environment and your local `ingest/.env` only, never in a client, a browser, a repo or a chat. The `tb_*` tables have RLS on with no policies, so the anon key can't read them, and the page-image bucket (default `textbooks`) is private; the server hands out signed URLs that expire after 15 minutes.
- **`TB_EMBED_SECRET`**, if set, is the only token the `tb-embed` Edge Function accepts. Anyone with it can spend your Edge Function quota. Without it the function accepts only the service-role key.
- **Book content is yours to protect.** Only index books you have the right to use, and keep the project and bucket private. Never commit PDFs, page images or `ingest/out/` (all git-ignored).
- **E-textbook capture.** `ingest/.mh-chrome-profile/` holds your sign-in to the reader: never share, copy or commit it. While the capture window is open, Chrome's debugging port (9222) lets any program on your computer control that window, so close it when the capture is done. `ingest/books/` holds the full text and page images of each captured book; treat it like the book itself (all three are git-ignored).

## Built-in protections

- **Bearer auth on every MCP request**, compared in constant time. With `AUTH_IN_PATH=true` the token is also accepted as `/mcp/<MCP_AUTH_TOKEN>`; the server redacts it from its own log lines, but a URL is easier to leak than a header (screenshots, shared settings, browser history, proxy and host request logs). Use the header where your client supports it.
- **Failed-auth rate limit:** after 10 failed attempts from one IP within 10 minutes, that IP gets `429` for 10 minutes (in memory, reset on restart). A request with the correct token is never blocked. The client IP comes from `X-Forwarded-For` according to `TRUST_PROXY` (default 1 hop); set it to match your proxy chain so the limit applies to the real client.
- **Health endpoint reveals nothing:** `GET /health` is unauthenticated and returns only `{"ok":true}`, with no version, tool list or configuration.
- **Upstream errors are trimmed:** error text passed back to clients is capped at 200 characters, with URLs that carry query strings, `Bearer ...` values and long JWT/base64-looking strings redacted.
- **Config checks at startup:** `SUPABASE_URL` must be `https://`, and `MCP_AUTH_TOKEN` must be at least 24 characters when `TRANSPORT=http`; the server refuses to start otherwise.
- **Container runs as a non-root user** and keeps no state on disk.

## Rotating secrets

Rotate a secret whenever it may have been exposed (pasted into a chat, committed, shown in a screenshot, or present on a lost device):

| Secret | How to rotate |
|---|---|
| `MCP_AUTH_TOKEN` | `openssl rand -hex 32`, update the host variable, redeploy, update every connector URL or header |
| `SUPABASE_SERVICE_ROLE_KEY` | Roll or replace the key in the Supabase dashboard, update the server and `ingest/.env` |
| `TB_EMBED_SECRET` | `supabase secrets set TB_EMBED_SECRET=...`, then update the server and `ingest/.env` |

Rotate `MCP_AUTH_TOKEN` routinely if you use `AUTH_IN_PATH=true`.

## Things this project does not do

- No OAuth and no multi-user support. Don't share one deployment between people.
- No TLS termination. Run it behind your host's HTTPS or a reverse proxy; never expose plain HTTP to the internet.
- The rate limit is per process and in memory. It slows token guessing; it is not a substitute for a long random token.

## Reporting a vulnerability

Please report security issues privately by opening a **private security advisory** on GitHub: the repository's **Security** tab > **Report a vulnerability** (https://github.com/LukePAndersen/excerpta/security/advisories/new). Don't open a public issue for a vulnerability.

Include what you found, how to reproduce it, and the version (`1.1.0` or a commit hash). Never include real tokens, keys or book content in a report.
