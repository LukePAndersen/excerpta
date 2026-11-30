#!/usr/bin/env node
import { StreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/streamableHttp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import express, { type Express, type NextFunction, type Request, type Response } from "express";
import { timingSafeEqual } from "node:crypto";
import { realpathSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { type Config, ConfigError, loadConfig } from "./config.js";
import { AuthLimiter } from "./ratelimit.js";
import { addLogSecret, log } from "./redact.js";
import { type Deps, SERVER_NAME, SERVER_VERSION, buildServer, createDeps } from "./server.js";

export { loadConfig, ConfigError } from "./config.js";
export { buildServer, createDeps, SERVER_NAME, SERVER_VERSION } from "./server.js";

/** Constant-time compare that never throws on length mismatch. */
export function safeEqual(a: string, b: string): boolean {
  const ab = Buffer.from(a);
  const bb = Buffer.from(b);
  if (ab.length !== bb.length) {
    timingSafeEqual(ab, ab); // keep timing roughly constant
    return false;
  }
  return timingSafeEqual(ab, bb);
}

/**
 * Errors raised by middleware (e.g. a malformed JSON body) never reach Express's default
 * HTML/stack-trace handler: they become a JSON-RPC error, logged with redaction.
 */
export function jsonRpcErrorHandler(err: unknown, _req: Request, res: Response, next: NextFunction): void {
  if (res.headersSent) {
    next(err);
    return;
  }
  const e = err as { type?: string } | null;
  const parseError = e?.type === "entity.parse.failed" || err instanceof SyntaxError;
  const tooLarge = e?.type === "entity.too.large";
  log(`[${SERVER_NAME}] request error:`, err instanceof Error ? err : String(err));
  if (parseError) {
    res.status(400).json({ jsonrpc: "2.0", error: { code: -32700, message: "Parse error" }, id: null });
  } else if (tooLarge) {
    res.status(413).json({ jsonrpc: "2.0", error: { code: -32600, message: "Request body too large" }, id: null });
  } else {
    res.status(500).json({ jsonrpc: "2.0", error: { code: -32603, message: "Internal server error" }, id: null });
  }
}

export interface CreateAppOptions {
  deps?: Deps;
  limiter?: AuthLimiter;
}

/**
 * The HTTP app (not listening). Bearer auth on /mcp; with AUTH_IN_PATH also /mcp/<token>.
 * Failed auth is rate limited per IP; a request with the correct token is never limited.
 */
export function createApp(config: Config, opts: CreateAppOptions = {}): Express {
  const authToken = config.authToken;
  if (!authToken) throw new ConfigError(["MCP_AUTH_TOKEN is required when TRANSPORT=http."]);
  addLogSecret(authToken);
  const deps = opts.deps ?? createDeps(config);
  const limiter = opts.limiter ?? new AuthLimiter();

  const app = express();
  app.disable("x-powered-by");
  app.set("trust proxy", config.trustProxy);

  // Unauthenticated health probe: reveals nothing about the server.
  app.get("/health", (_req: Request, res: Response) => {
    res.json({ ok: true });
  });

  const unauthorized = (res: Response) =>
    res.status(401).json({
      jsonrpc: "2.0",
      error: { code: -32001, message: "Unauthorized. Send 'Authorization: Bearer <MCP_AUTH_TOKEN>'." },
      id: null,
    });

  const auth = (req: Request, res: Response, next: NextFunction): void => {
    const header = req.headers.authorization ?? "";
    const bearer = header.startsWith("Bearer ") ? header.slice(7).trim() : "";
    const pathToken = typeof req.params.token === "string" ? req.params.token : "";
    if ((pathToken && safeEqual(pathToken, authToken)) || (bearer && safeEqual(bearer, authToken))) {
      next();
      return;
    }
    const ip = req.ip ?? req.socket.remoteAddress ?? "unknown";
    const wait = limiter.blockedFor(ip);
    if (wait > 0) {
      res.setHeader("Retry-After", String(Math.ceil(wait / 1000)));
      res.status(429).json({ jsonrpc: "2.0", error: { code: -32029, message: "Too many failed authentication attempts. Try again later." }, id: null });
      return;
    }
    if (limiter.recordFailure(ip)) log(`[${SERVER_NAME}] blocking ${ip} for ${limiter.blockMs / 60_000} min after ${limiter.maxFailures} failed auth attempts`);
    unauthorized(res);
  };

  const handleMcp = async (req: Request, res: Response) => {
    // Stateless: a fresh transport per request avoids request-id collisions
    // and lets the service scale horizontally without sticky sessions.
    const transport = new StreamableHTTPServerTransport({ sessionIdGenerator: undefined, enableJsonResponse: true });
    res.on("close", () => void transport.close());
    try {
      const server = buildServer(deps);
      await server.connect(transport);
      await transport.handleRequest(req, res, req.body);
    } catch (err) {
      log(`[${SERVER_NAME}] request failed:`, err);
      if (!res.headersSent) {
        res.status(500).json({ jsonrpc: "2.0", error: { code: -32603, message: "Internal server error" }, id: null });
      }
    }
  };

  // Stateless server: no server-initiated SSE stream and no sessions to delete.
  const methodNotAllowed = (_req: Request, res: Response) => {
    res.status(405).setHeader("Allow", "POST").json({ jsonrpc: "2.0", error: { code: -32000, message: "Method not allowed." }, id: null });
  };

  const json = express.json({ limit: "4mb" });
  const paths = config.authInPath ? ["/mcp", "/mcp/:token"] : ["/mcp"];
  for (const p of paths) {
    app.post(p, auth, json, handleMcp);
    app.get(p, auth, methodNotAllowed);
    app.delete(p, auth, methodNotAllowed);
  }

  app.use(jsonRpcErrorHandler);

  return app;
}

async function runHttp(config: Config): Promise<void> {
  const app = createApp(config);
  app.listen(config.port, "0.0.0.0", () => {
    log(
      `[${SERVER_NAME}] v${SERVER_VERSION} listening on :${config.port}. MCP endpoint POST /mcp` +
        (config.authInPath ? " (and /mcp/<MCP_AUTH_TOKEN>)" : ""),
    );
  });
}

async function runStdio(config: Config): Promise<void> {
  const server = buildServer(createDeps(config));
  await server.connect(new StdioServerTransport());
  log(`[${SERVER_NAME}] v${SERVER_VERSION} stdio transport ready`);
}

export async function main(env: NodeJS.ProcessEnv = process.env): Promise<void> {
  const config = loadConfig(env);
  log(`[${SERVER_NAME}] book tools ready (bucket "${config.supabase.bucket}")`);
  if (config.transport === "stdio") await runStdio(config);
  else await runHttp(config);
}

function isDirectRun(): boolean {
  const entry = process.argv[1];
  if (!entry) return false;
  try {
    return import.meta.url === pathToFileURL(realpathSync(entry)).href;
  } catch {
    return false;
  }
}

if (isDirectRun()) {
  main().catch((err: unknown) => {
    if (err instanceof ConfigError) log(`[${SERVER_NAME}] ${err.message}\nSet these in your host's environment variables (or a local .env) and restart.`);
    else log(`[${SERVER_NAME}] fatal:`, err);
    process.exit(1);
  });
}
