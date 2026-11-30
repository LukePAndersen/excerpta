// Shared test helpers: a global fetch mock (no network) and fixtures.
export const SB_URL = "https://YOUR-PROJECT-REF.supabase.co";
export const SB_KEY = "sb_secret_abcdefghijklmnopqrstuvwxyz";
export const TOKEN = "t0k3n-for-tests-0123456789abcdef"; // gitleaks:allow

const realFetch = globalThis.fetch;

/**
 * Replace global fetch. `handler(url: URL, init) => { status?, body?, headers? } | undefined`.
 * Unhandled requests fail the call loudly. Returns { calls, restore }.
 */
export function mockFetch(handler) {
  const calls = [];
  globalThis.fetch = async (input, init = {}) => {
    const url = new URL(typeof input === "string" ? input : input.url);
    calls.push({ url, init, method: (init.method ?? "GET").toUpperCase(), headers: { ...(init.headers ?? {}) }, body: init.body });
    const r = await handler(url, init);
    if (!r) return new Response(JSON.stringify({ errors: [{ message: `unmocked ${url.pathname}` }] }), { status: 599 });
    const body = r.body === undefined ? "" : typeof r.body === "string" ? r.body : JSON.stringify(r.body);
    return new Response(r.status === 204 ? null : body, {
      status: r.status ?? 200,
      headers: { "content-type": "application/json", ...(r.headers ?? {}) },
    });
  };
  return { calls, restore: () => (globalThis.fetch = realFetch) };
}

export function baseConfig(overrides = {}) {
  return {
    transport: "http",
    port: 0,
    authToken: TOKEN,
    authInPath: false,
    trustProxy: 1,
    supabase: { url: SB_URL, key: SB_KEY, bucket: "textbooks" },
    ...overrides,
  };
}
