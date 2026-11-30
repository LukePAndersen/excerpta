/** Tool-response helpers shared by every tool module. */
import { redact } from "./redact.js";

export const ok = (payload: unknown) => ({
  content: [{ type: "text" as const, text: JSON.stringify(payload, null, 2) }],
  structuredContent: payload as Record<string, unknown>,
});

export const fail = (message: string) => ({
  content: [{ type: "text" as const, text: `Error: ${redact(message)}` }],
  isError: true,
});

/** Wrap a handler so thrown errors become clean, redacted tool errors instead of stack traces. */
export async function guard<T>(fn: () => Promise<T>): Promise<T | ReturnType<typeof fail>> {
  try {
    return await fn();
  } catch (err) {
    return fail(err instanceof Error ? err.message : String(err));
  }
}

