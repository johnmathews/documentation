import type { AccessScope, SessionInfo } from "$lib/api";
import { getApiBase, upstreamHeaders, type IncomingRequest } from "$lib/server/api";
import { logger } from "$lib/server/logger";

const SESSION_TIMEOUT_MS = 5000;

/**
 * The visitor's scope, as the docs server decides it from the forwarded identity (`GET /api/session`).
 * Fails closed: any error, a non-2xx status or an unexpected body means `public`, so a broken backend never shows
 * write controls. It only hides controls; the docs server enforces the scope on every call regardless.
 */
export async function loadScope(event: IncomingRequest): Promise<AccessScope> {
 try {
  const res = await fetch(`${getApiBase()}/api/session`, {
   headers: upstreamHeaders(event),
   signal: AbortSignal.timeout(SESSION_TIMEOUT_MS),
  });
  if (!res.ok) {
   logger.warn("Session lookup failed; treating the visitor as public", {
    event: "session_error",
    upstream_status: res.status,
   });
   return "public";
  }
  const body = (await res.json()) as Partial<SessionInfo> | null;
  return body?.scope === "private" ? "private" : "public";
 } catch (err) {
  logger.warn("Session lookup failed; treating the visitor as public", {
   event: "session_error",
   error: err instanceof Error ? err.message : String(err),
  });
  return "public";
 }
}
