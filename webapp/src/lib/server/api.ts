import { API_URL, DOCS_PROXY_SECRET } from "$app/env/private";
import { logger } from "$lib/server/logger";

const SLOW_UPSTREAM_MS = 1000;

export function getApiBase(): string {
 return API_URL || "http://localhost:8080";
}

/**
 * The part of a SvelteKit `RequestEvent` a proxy call needs: the browser's request (for its headers) and the
 * client's address. A `RequestEvent` satisfies it, so routes pass their event straight through.
 */
export interface IncomingRequest {
 request: Request;
 getClientAddress: () => string;
}

/** Cloudflare Access puts the signed-in user's JWT here; the docserver verifies it and decides the scope. */
export const ACCESS_JWT_HEADER = "Cf-Access-Jwt-Assertion";
/** Proves to the docserver that the request came through this webapp, so it trusts `X-Docs-Client-IP`. */
export const PROXY_SECRET_HEADER = "X-Docs-Proxy-Secret";
/** The visitor's IP: the docserver's rate-limit key for public requests. */
export const CLIENT_IP_HEADER = "X-Docs-Client-IP";

function clientAddress(event: IncomingRequest): string | null {
 // Cloudflare sets CF-Connecting-IP to the visitor's address; without it, the socket peer.
 const forwarded = event.request.headers.get("CF-Connecting-IP")?.trim();
 if (forwarded) return forwarded;
 try {
  return event.getClientAddress() || null;
 } catch {
  return null;
 }
}

/**
 * The headers every upstream call carries: the Access JWT from the browser's request (unchanged, only when
 * present), the proxy secret (only when `DOCS_PROXY_SECRET` is set) and the client IP. Nothing else from the
 * incoming request is forwarded: no cookies, no `Authorization`, no other header.
 *
 * Cloudflare may deliver a signed-in browser's identity only as the `CF_Authorization` cookie, without the JWT
 * header (finding F24, settled in production in log mode). If it does, this is the one place to add a fallback
 * that reads that cookie and sends its value as `Cf-Access-Jwt-Assertion`; never forward the cookie header itself.
 */
export function upstreamHeaders(event: IncomingRequest): Record<string, string> {
 const headers: Record<string, string> = {};
 const jwt = event.request.headers.get(ACCESS_JWT_HEADER);
 if (jwt) headers[ACCESS_JWT_HEADER] = jwt;
 if (DOCS_PROXY_SECRET) headers[PROXY_SECRET_HEADER] = DOCS_PROXY_SECRET;
 const ip = clientAddress(event);
 if (ip) headers[CLIENT_IP_HEADER] = ip;
 return headers;
}

/**
 * Build an upstream path from a route param, or `null` when the param could escape its route. SvelteKit decodes
 * params, so `/api/bookmarks/..%2Fconversations%2Fx` arrives as `../conversations/x`, which a URL resolves to
 * `/api/conversations/x`. A `.` or `..` segment or a backslash is refused; every segment is percent-encoded, with
 * `/` kept between segments and the doc-ID colon kept readable (`src:docs/a.md`).
 */
export function encodePathParam(value: string): string | null {
 if (value.includes("\\")) return null;
 const segments = value.split("/");
 if (segments.some((s) => s === "." || s === "..")) return null;
 return segments.map((s) => encodeURIComponent(s).replaceAll("%3A", ":")).join("/");
}

/** The 400 a route answers, without calling upstream, when `encodePathParam` refuses its param. */
export function invalidPathResponse(): Response {
 return new Response(JSON.stringify({ error: "Invalid document ID" }), {
  status: 400,
  headers: { "Content-Type": "application/json" },
 });
}

function logUpstream(method: string, path: string, status: number, duration_ms: number): void {
 const fields = {
  event: "upstream_call",
  method,
  upstream_path: path,
  upstream_status: status,
  duration_ms,
 };
 if (status >= 500) {
  logger.error("Upstream returned server error", fields);
 } else if (status >= 400) {
  logger.warn("Upstream returned client error", fields);
 } else if (duration_ms >= SLOW_UPSTREAM_MS) {
  logger.warn("Slow upstream call", fields);
 }
}

function logUpstreamFailure(method: string, path: string, duration_ms: number, err: unknown): void {
 logger.error("Upstream call failed", {
  event: "upstream_error",
  method,
  upstream_path: path,
  duration_ms,
  error: err instanceof Error ? err.message : String(err),
 });
}

/** The status a proxy answers when the browser went away mid-call (nginx's "client closed request"). Nobody reads it. */
const CLIENT_GONE_STATUS = 499;

/**
 * GET a JSON endpoint on the docs server. Upstream headers are dropped,
 * except those named in `passHeaders`, which are copied when present, so
 * nothing reaches the browser by accident.
 *
 * The upstream fetch carries the browser request's abort signal. adapter-node aborts it when the browser's
 * connection closes before the response ends (a superseded search, a closed tab), so the upstream connection
 * closes too and the docs server stops work nobody will read.
 */
export async function proxyGet(
 event: IncomingRequest,
 path: string,
 passHeaders: string[] = [],
): Promise<Response> {
 const start = performance.now();
 const browserGone = event.request.signal;
 try {
  const res = await fetch(`${getApiBase()}${path}`, { headers: upstreamHeaders(event), signal: browserGone });
  const duration_ms = Math.round(performance.now() - start);
  logUpstream("GET", path, res.status, duration_ms);
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  for (const name of passHeaders) {
   const value = res.headers.get(name);
   if (value !== null) headers[name] = value;
  }
  return new Response(res.body, { status: res.status, headers });
 } catch (err) {
  const duration_ms = Math.round(performance.now() - start);
  if (browserGone.aborted) {
   logger.info("Upstream call abandoned: the browser went away", {
    event: "upstream_abandoned",
    method: "GET",
    upstream_path: path,
    duration_ms,
   });
   return new Response(null, { status: CLIENT_GONE_STATUS });
  }
  logUpstreamFailure("GET", path, duration_ms, err);
  return new Response(JSON.stringify({ error: "Backend unavailable" }), {
   status: 502,
   headers: { "Content-Type": "application/json" },
  });
 }
}

export async function proxyGetRaw(event: IncomingRequest, path: string): Promise<Response> {
 const start = performance.now();
 try {
  const res = await fetch(`${getApiBase()}${path}`, { headers: upstreamHeaders(event) });
  // Buffer the body so we can set Content-Length (required for inline PDF rendering).
  const body = await res.arrayBuffer();
  const duration_ms = Math.round(performance.now() - start);
  logUpstream("GET", path, res.status, duration_ms);
  const headers: Record<string, string> = {
   "Content-Type": res.headers.get("Content-Type") || "application/octet-stream",
   "Content-Length": String(body.byteLength),
  };
  const disposition = res.headers.get("Content-Disposition");
  if (disposition) {
   headers["Content-Disposition"] = disposition;
  }
  return new Response(body, { status: res.status, headers });
 } catch (err) {
  logUpstreamFailure("GET", path, Math.round(performance.now() - start), err);
  return new Response("Backend unavailable", {
   status: 502,
   headers: { "Content-Type": "text/plain" },
  });
 }
}

export async function proxyDelete(event: IncomingRequest, path: string): Promise<Response> {
 const start = performance.now();
 try {
  const res = await fetch(`${getApiBase()}${path}`, {
   method: "DELETE",
   headers: upstreamHeaders(event),
  });
  const duration_ms = Math.round(performance.now() - start);
  logUpstream("DELETE", path, res.status, duration_ms);
  return new Response(res.body, {
   status: res.status,
   headers: { "Content-Type": "application/json" },
  });
 } catch (err) {
  logUpstreamFailure("DELETE", path, Math.round(performance.now() - start), err);
  return new Response(JSON.stringify({ error: "Backend unavailable" }), {
   status: 502,
   headers: { "Content-Type": "application/json" },
  });
 }
}

export async function proxyPost(event: IncomingRequest, path: string, body: unknown): Promise<Response> {
 const start = performance.now();
 try {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 90_000);

  const res = await fetch(`${getApiBase()}${path}`, {
   method: "POST",
   headers: { ...upstreamHeaders(event), "Content-Type": "application/json" },
   body: JSON.stringify(body),
   signal: controller.signal,
  });
  clearTimeout(timeout);

  const duration_ms = Math.round(performance.now() - start);
  logUpstream("POST", path, res.status, duration_ms);

  return new Response(res.body, {
   status: res.status,
   headers: { "Content-Type": "application/json" },
  });
 } catch (err) {
  const duration_ms = Math.round(performance.now() - start);
  const timedOut = err instanceof Error && err.name === "AbortError";
  logUpstreamFailure("POST", path, duration_ms, timedOut ? new Error("Request timed out after 90s") : err);
  const message = timedOut ? "Request timed out" : "Backend unavailable";
  return new Response(JSON.stringify({ error: message }), {
   status: 502,
   headers: { "Content-Type": "application/json" },
  });
 }
}
