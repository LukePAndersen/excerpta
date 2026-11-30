/**
 * Environment configuration. Pure: `loadConfig(env)` never exits the process;
 * it throws ConfigError naming every variable that needs fixing.
 */

export type Transport = "http" | "stdio";

export interface SupabaseSettings {
  url: string;
  key: string;
  bucket: string;
  embedSecret?: string;
}

export interface Config {
  transport: Transport;
  port: number;
  /** Required when transport is http. */
  authToken?: string;
  /** Also accept /mcp/<MCP_AUTH_TOKEN> (for clients that cannot set a header). */
  authInPath: boolean;
  /** Express `trust proxy` hop count. */
  trustProxy: number;
  supabase: SupabaseSettings;
}

export class ConfigError extends Error {
  constructor(public readonly problems: string[]) {
    super(`Configuration error:\n  - ${problems.join("\n  - ")}`);
    this.name = "ConfigError";
  }
}

export const MIN_AUTH_TOKEN_LENGTH = 24;

const val = (env: NodeJS.ProcessEnv, name: string): string | undefined => {
  const v = env[name];
  return v && v.trim() ? v.trim() : undefined;
};

const truthy = (v: string | undefined) => !!v && /^(1|true|yes|on)$/i.test(v);

export function loadConfig(env: NodeJS.ProcessEnv = process.env): Config {
  const problems: string[] = [];

  const sbUrl = val(env, "SUPABASE_URL");
  const sbKey = val(env, "SUPABASE_SERVICE_ROLE_KEY");
  if (!sbUrl) {
    problems.push("SUPABASE_URL is required: your own Supabase project URL, e.g. https://YOUR-PROJECT-REF.supabase.co");
  } else if (!/^https:\/\/[^\s/]+/i.test(sbUrl)) {
    problems.push("SUPABASE_URL must be an https:// URL, e.g. https://YOUR-PROJECT-REF.supabase.co");
  }
  if (!sbKey) {
    problems.push("SUPABASE_SERVICE_ROLE_KEY is required: the service-role (legacy JWT) or sb_secret_… key from Project Settings > API.");
  } else if (sbKey.length < 20) {
    problems.push("SUPABASE_SERVICE_ROLE_KEY looks too short. Use the service-role (legacy JWT) or sb_secret_… key.");
  }

  const transportRaw = (val(env, "TRANSPORT") ?? "http").toLowerCase();
  let transport: Transport = "http";
  if (transportRaw === "stdio" || transportRaw === "http") transport = transportRaw;
  else problems.push(`TRANSPORT must be "http" or "stdio" (got "${transportRaw}").`);

  const authToken = val(env, "MCP_AUTH_TOKEN");
  if (transport === "http") {
    if (!authToken) {
      problems.push("MCP_AUTH_TOKEN is required when TRANSPORT=http. Generate one with: openssl rand -hex 32");
    } else if (authToken.length < MIN_AUTH_TOKEN_LENGTH) {
      problems.push(`MCP_AUTH_TOKEN is too short (${authToken.length} chars). Use at least ${MIN_AUTH_TOKEN_LENGTH} random characters, e.g. openssl rand -hex 32`);
    } else if (truthy(val(env, "AUTH_IN_PATH")) && !/^[A-Za-z0-9._~-]+$/.test(authToken)) {
      problems.push("MCP_AUTH_TOKEN must be URL-safe (letters, digits, . _ ~ -) when AUTH_IN_PATH=true.");
    }
  }

  const portRaw = val(env, "PORT") ?? "3000";
  const port = Number.parseInt(portRaw, 10);
  if (!Number.isInteger(port) || port < 0 || port > 65535) problems.push(`PORT must be a number 0-65535 (got "${portRaw}").`);

  const trustRaw = val(env, "TRUST_PROXY") ?? "1";
  let trustProxy = Number(trustRaw);
  if (!Number.isInteger(trustProxy) || trustProxy < 0) {
    if (/^false$/i.test(trustRaw)) trustProxy = 0;
    else problems.push(`TRUST_PROXY must be a non-negative integer hop count (got "${trustRaw}").`);
  }

  if (problems.length) throw new ConfigError(problems);

  return {
    transport,
    port,
    authToken,
    authInPath: truthy(val(env, "AUTH_IN_PATH")),
    trustProxy,
    supabase: {
      url: sbUrl!,
      key: sbKey!,
      bucket: val(env, "TEXTBOOK_BUCKET") ?? "textbooks",
      embedSecret: val(env, "TB_EMBED_SECRET"),
    },
  };
}
