import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { registerBookTools } from "./books.js";
import type { Config } from "./config.js";
import { SupabaseClient } from "./supabase.js";

export const SERVER_NAME = "excerpta";
export const SERVER_VERSION = "1.1.0";

/** Long-lived objects shared by every request. */
export interface Deps {
  supabase: SupabaseClient;
}

export function createDeps(config: Config): Deps {
  const supabase = new SupabaseClient({
    url: config.supabase.url,
    serviceKey: config.supabase.key,
    bucket: config.supabase.bucket,
    embedSecret: config.supabase.embedSecret,
  });
  return { supabase };
}

/** A fresh MCP server with every book tool registered. */
export function buildServer(deps: Deps): McpServer {
  const server = new McpServer({ name: SERVER_NAME, version: SERVER_VERSION });
  registerBookTools(server, deps.supabase);
  return server;
}
