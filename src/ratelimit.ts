/**
 * In-memory limiter for failed bearer attempts: after `maxFailures` failures from one IP
 * within `windowMs`, that IP gets 429 for `blockMs`. Only failures count, and a request
 * that presents the correct token is never blocked (callers check the token first).
 */
export interface AuthLimiterOptions {
  maxFailures?: number;
  windowMs?: number;
  blockMs?: number;
  maxTrackedIps?: number;
}

interface Entry {
  failures: number[];
  blockedUntil: number;
}

export class AuthLimiter {
  readonly maxFailures: number;
  readonly windowMs: number;
  readonly blockMs: number;
  private readonly maxTrackedIps: number;
  private readonly entries = new Map<string, Entry>();

  constructor(opts: AuthLimiterOptions = {}) {
    this.maxFailures = opts.maxFailures ?? 10;
    this.windowMs = opts.windowMs ?? 10 * 60_000;
    this.blockMs = opts.blockMs ?? 10 * 60_000;
    this.maxTrackedIps = opts.maxTrackedIps ?? 10_000;
  }

  /** Milliseconds until the IP may try again, or 0 when it is not blocked. */
  blockedFor(ip: string, now: number = Date.now()): number {
    const e = this.entries.get(ip);
    if (!e) return 0;
    return e.blockedUntil > now ? e.blockedUntil - now : 0;
  }

  /** Record one failed attempt. Returns true when this failure triggered a block. */
  recordFailure(ip: string, now: number = Date.now()): boolean {
    if (!this.entries.has(ip) && this.entries.size >= this.maxTrackedIps) this.prune(now);
    const e = this.entries.get(ip) ?? { failures: [], blockedUntil: 0 };
    e.failures = e.failures.filter((t) => now - t < this.windowMs);
    e.failures.push(now);
    let blocked = false;
    if (e.failures.length >= this.maxFailures) {
      e.blockedUntil = now + this.blockMs;
      e.failures = [];
      blocked = true;
    }
    this.entries.set(ip, e);
    return blocked;
  }

  /**
   * Make room in a full map. Expired entries go first; then the oldest non-blocked entries.
   * An active block is never lifted to make room.
   */
  private prune(now: number): void {
    for (const [ip, e] of this.entries) {
      if (e.blockedUntil <= now && e.failures.every((t) => now - t >= this.windowMs)) this.entries.delete(ip);
    }
    if (this.entries.size < this.maxTrackedIps) return;
    const evictable = [...this.entries.entries()]
      .filter(([, e]) => e.blockedUntil <= now)
      .sort((a, b) => (a[1].failures.at(-1) ?? 0) - (b[1].failures.at(-1) ?? 0));
    const target = Math.max(1, Math.floor(this.maxTrackedIps / 10));
    for (const [ip] of evictable.slice(0, target)) this.entries.delete(ip);
  }

  isTracked(ip: string): boolean {
    return this.entries.has(ip);
  }

  get size(): number {
    return this.entries.size;
  }
}
