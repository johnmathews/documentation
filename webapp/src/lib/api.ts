// All API requests go through SvelteKit server routes (same origin),
// which proxy to the backend. No CORS issues, no build-time config needed.

/** The document types the backend classifier ships, in display order.
 * Mirrors `config._DEFAULT_DOC_TYPES` on the server. */
export const DOC_TYPE_VALUES = ["documentation", "journal", "prompt", "not-docs"] as const;

export type DocType = (typeof DOC_TYPE_VALUES)[number];

/** One file row from the tree endpoints (contract C2). */
export interface TreeDocument {
 doc_id: string;
 source: string;
 file_path: string;
 title: string | null;
 created_at: string | null;
 modified_at: string | null;
 size_bytes: number | null;
 /** Null until the classifier has typed the document. */
 type: DocType | null;
 /** Derived from stored content by the backend; PDFs/empty docs → 0. */
 line_count: number | null;
}

/** Per-source file list returned by GET /api/sources/{name}/tree. */
export interface SourceTree {
 source: string;
 files: TreeDocument[];
}

/** Bulk response from GET /api/sources/tree. */
export interface AllSourcesTree {
 sources: SourceTree[];
}

export interface FullDocument {
 doc_id: string;
 source: string;
 file_path: string;
 title: string | null;
 content: string | null;
 created_at: string | null;
 modified_at: string | null;
 size_bytes: number | null;
 type?: DocType;
}

/** One row from GET /api/search (contract C1). */
export interface SearchResult {
 doc_id: string;
 source: string;
 file_path: string;
 title: string | null;
 created_at: string | null;
 modified_at: string | null;
 score: number;
 snippet: string;
 type: DocType;
}

export interface ChatMessage {
 role: "user" | "assistant";
 content: string;
}

export interface HealthSource {
 source: string;
 source_status: "healthy" | "warning" | "error" | "unknown";
 file_count: number;
 chunk_count: number;
 last_indexed: string | null;
 last_checked: string | null;
 last_error: string | null;
 last_error_at: string | null;
 consecutive_failures: number;
 /** Browseable github base (https://github.com/owner/repo), or null for
  * local-path / non-github sources. Powers the "View on GitHub" link. */
 repo_url: string | null;
 /** Branch the source is indexed from (used to build the github blob URL). */
 branch: string | null;
}

export interface ScanStats {
 upserted: number;
 deleted: number;
 skipped: number;
 new: number;
 modified: number;
 files: number;
 errors: number;
}

export interface ScanProgress {
 phase: "starting" | "syncing" | "discovery_done" | "processing";
 // discovery_done fields
 total_docs?: number;
 sources_changed?: number;
 sources_total?: number;
 // processing fields
 current?: number;
 total?: number;
 source?: string;
 doc?: string;
}

export interface HealthStatus {
 status: "healthy" | "degraded" | "error";
 total_sources: number;
 total_chunks: number;
 poll_interval_seconds: number;
 sources: HealthSource[];
 last_ingestion?: { completed_at?: string } | null;
 last_stats?: Record<string, ScanStats> | null;
 ingestion_running?: boolean;
 current_progress?: ScanProgress | null;
}

/** Fetch `path` and throw on a non-2xx status; callers that need headers use this. */
async function apiResponse(path: string, options?: RequestInit): Promise<Response> {
 const res = await fetch(path, options);
 if (!res.ok) {
  const body = await res.json().catch(() => ({ error: res.statusText }));
  throw new Error(body.error || `API error ${res.status}`);
 }
 return res;
}

async function apiFetch<T>(path: string, options?: RequestInit): Promise<T> {
 return (await apiResponse(path, options)).json();
}

export async function fetchHealth(): Promise<HealthStatus> {
 const health = await apiFetch<HealthStatus>("/api/health");
 // In the public scope the docs server sends a reduced body with no per-source detail.
 return { ...health, sources: health.sources ?? [] };
}

// ---- Session ----

/**
 * What the docs server lets this visitor do. `private`: everything. `public`: read-only, public sources only;
 * the UI hides write controls and shows the public demo banner.
 */
export type AccessScope = "private" | "public";

/** `GET /api/session`. Loaded server-side in `+layout.server.ts`; pages read it as `data.scope`. */
export interface SessionInfo {
 scope: AccessScope;
}

/**
 * Build a GitHub blob URL for a file in a source, or null when the source
 * isn't github-backed. `repoUrl` is the normalised base the backend sends
 * (`https://github.com/owner/repo`); `filePath` is the doc's path within
 * the repo. Path segments are encoded but `/` separators are preserved.
 */
export function githubFileUrl(
 repoUrl: string | null | undefined,
 branch: string | null | undefined,
 filePath: string,
): string | null {
 if (!repoUrl || !filePath) return null;
 const ref = branch && branch.trim() ? branch.trim() : "main";
 const cleanPath = filePath
  .split("/")
  .filter(Boolean)
  .map(encodeURIComponent)
  .join("/");
 return `${repoUrl.replace(/\/+$/, "")}/blob/${encodeURIComponent(ref)}/${cleanPath}`;
}

// ---- Manual scan trigger ----

export type ScanTriggerStatus = "started" | "already_running" | "error";

export interface ScanTriggerResponse {
 status: ScanTriggerStatus;
 sources?: string | string[];
 force?: boolean;
}

export interface ScanSummary {
 added: number;
 updated: number;
 removed: number;
 errors: number;
}

/**
 * POST /api/scan. Returns immediately — the scan runs asynchronously on the
 * server. Resolves to {status: "started"} on success or {status: "already_running"}
 * if a scan was already in flight.
 */
export async function triggerScan(): Promise<ScanTriggerResponse> {
 const res = await fetch("/api/scan", {
  method: "POST",
  headers: { "Content-Type": "application/json" },
 });
 if (res.status === 409) {
  return { status: "already_running" };
 }
 if (!res.ok) {
  const body = await res.json().catch(() => ({ error: res.statusText }));
  throw new Error(body.error || `API error ${res.status}`);
 }
 return res.json();
}

/**
 * Poll /api/health until the supervisor has finished a scan that started
 * after `triggeredAtMs` (wall-clock ms when the user clicked the button).
 *
 * Resolves with the per-source stats summary once the scan completes, or
 * `null` if it times out before completion. Honours an `AbortSignal` so the
 * caller can cancel (e.g. on component unmount).
 *
 * If `onProgress` is supplied, it fires on every poll with the latest
 * `current_progress` payload (or `null` if the backend isn't reporting one
 * yet). Lets the UI render "Processing X/N" without owning a separate poll.
 */
export async function pollScan(
 triggeredAtMs: number,
 opts: {
  intervalMs?: number;
  timeoutMs?: number;
  signal?: AbortSignal;
  onProgress?: (progress: ScanProgress | null) => void;
 } = {},
): Promise<ScanSummary | null> {
 const interval = opts.intervalMs ?? 2000;
 const timeout = opts.timeoutMs ?? 600_000;
 const deadline = Date.now() + timeout;

 while (Date.now() < deadline) {
  if (opts.signal?.aborted) return null;
  await new Promise((r) => setTimeout(r, interval));
  if (opts.signal?.aborted) return null;

  let health: HealthStatus;
  try {
   health = await fetchHealth();
  } catch {
   continue; // transient — keep polling
  }

  opts.onProgress?.(health.current_progress ?? null);

  const completedAt = health.last_ingestion?.completed_at;
  if (
   !health.ingestion_running &&
   completedAt &&
   Date.parse(completedAt) >= triggeredAtMs
  ) {
   return summariseScan(health.last_stats ?? null);
  }
 }
 return null;
}

/**
 * Backwards-compatible shim. New code should call `pollScan` directly.
 */
export async function pollUntilScanDone(
 triggeredAtMs: number,
 opts: { intervalMs?: number; timeoutMs?: number; signal?: AbortSignal } = {},
): Promise<ScanSummary | null> {
 return pollScan(triggeredAtMs, opts);
}

export function summariseScan(
 perSource: Record<string, ScanStats> | null | undefined,
): ScanSummary {
 const out: ScanSummary = { added: 0, updated: 0, removed: 0, errors: 0 };
 if (!perSource) return out;
 for (const s of Object.values(perSource)) {
  out.added += s.new ?? 0;
  out.updated += s.modified ?? 0;
  out.removed += s.deleted ?? 0;
  out.errors += s.errors ?? 0;
 }
 return out;
}

export async function fetchSourceTree(name: string): Promise<SourceTree> {
 return apiFetch<SourceTree>(`/api/sources/${encodeURIComponent(name)}/tree`);
}

export async function fetchAllSourcesTree(): Promise<AllSourcesTree> {
 return apiFetch<AllSourcesTree>("/api/sources/tree");
}

export async function fetchDocument(docId: string): Promise<FullDocument> {
 return apiFetch<FullDocument>(`/api/documents/${encodeURIComponent(docId)}`);
}

export interface SearchFilters {
 source?: string;
 docType?: DocType;
 excludeTypes?: DocType[];
 createdAfter?: string;
 createdBefore?: string;
 modifiedAfter?: string;
 modifiedBefore?: string;
}

/** How many results the search panel shows. */
export const SEARCH_RESULT_LIMIT = 20;

/** What to ask for when the date filters narrow results client-side, so they
 * pick from a wider pool than the top 20. The server reranks at most 50
 * chunks, so in practice this returns up to about 50 documents. */
const NARROWING_FETCH_LIMIT = 100;

/** The types to leave out on the server. An explicit `docType` wins: it
 * excludes every other type, even when `excludeTypes` names `docType`. */
function excludedTypes(filters?: SearchFilters): DocType[] {
 if (filters?.docType) return DOC_TYPE_VALUES.filter((t) => t !== filters.docType);
 return [...new Set(filters?.excludeTypes ?? [])];
}

function hasDateFilter(filters?: SearchFilters): boolean {
 return Boolean(
  filters?.createdAfter || filters?.createdBefore || filters?.modifiedAfter || filters?.modifiedBefore,
 );
}

/** What `searchDocuments` returns. `degraded` lists the search stages that
 * failed on the server (e.g. `["dense"]` or `["dense", "rerank"]`), read from
 * the `X-Search-Degraded` header; it is empty when the search ran in full. */
export interface SearchResponse {
 results: SearchResult[];
 degraded: string[];
}

function parseDegraded(header: string | null): string[] {
 if (!header) return [];
 return header
  .split(",")
  .map((stage) => stage.trim())
  .filter(Boolean);
}

/** Search the docs. Aborting `signal` (a newer query superseded this one) aborts the fetch, and through the proxy the
 * docs server's search. */
export async function searchDocuments(
 query: string,
 filters?: SearchFilters,
 signal?: AbortSignal,
): Promise<SearchResponse> {
 const params = new URLSearchParams({ q: query });
 if (filters?.source) params.set("source", filters.source);
 const exclude = excludedTypes(filters);
 if (exclude.length > 0) params.set("exclude_types", exclude.join(","));
 if (hasDateFilter(filters)) params.set("limit", String(NARROWING_FETCH_LIMIT));
 const res = await apiResponse(`/api/search?${params}`, signal ? { signal } : undefined);
 const results: SearchResult[] = await res.json();
 return {
  results: filterResults(results, filters).slice(0, SEARCH_RESULT_LIMIT),
  degraded: parseDegraded(res.headers.get("X-Search-Degraded")),
 };
}

function filterResults(results: SearchResult[], filters?: SearchFilters): SearchResult[] {
 if (!filters) return results;
 return results.filter((r) => {
  if (filters.docType && r.type !== filters.docType) return false;
  if (filters.createdAfter && r.created_at && r.created_at < filters.createdAfter) return false;
  if (filters.createdBefore && r.created_at && r.created_at > filters.createdBefore) return false;
  if (filters.modifiedAfter && r.modified_at && r.modified_at < filters.modifiedAfter) return false;
  if (filters.modifiedBefore && r.modified_at && r.modified_at > filters.modifiedBefore) return false;
  return true;
 });
}

export async function fetchSources(): Promise<string[]> {
 const health = await fetchHealth();
 return health.sources.map((s) => s.source);
}

export interface PageContext {
 source?: string;
 category?: string;
}

export interface ChatResponse {
 reply: string;
 /** `null` in the public demo, which stores no chats. */
 conversation_id: string | null;
}

// ---- Streaming chat (SSE) ----

export interface StreamCallbacks {
	onStatus?: (data: { status: string; iteration?: number }) => void;
	onToolCall?: (data: { index: number; tool: string; input: Record<string, unknown> }) => void;
	onToolResult?: (data: { index: number; tool: string; summary: string }) => void;
	onReply?: (data: ChatResponse) => void;
	onError?: (error: string) => void;
}

export async function streamChat(
	message: string,
	callbacks: StreamCallbacks,
	docId?: string,
	history?: ChatMessage[],
	pageContext?: PageContext,
	conversationId?: string,
): Promise<void> {
	const body: Record<string, unknown> = { message };
	if (docId) body.doc_id = docId;
	if (pageContext) body.page_context = pageContext;
	if (history?.length) body.history = history;
	if (conversationId) body.conversation_id = conversationId;

	const response = await fetch("/api/chat/stream", {
		method: "POST",
		headers: { "Content-Type": "application/json" },
		body: JSON.stringify(body),
	});

	if (!response.ok) {
		const err = await response.json().catch(() => ({ error: response.statusText }));
		throw new Error((err as { error?: string }).error || `API error ${response.status}`);
	}

	const reader = response.body!.getReader();
	const decoder = new TextDecoder();
	let buffer = "";
	let gotReplyOrError = false;

	while (true) {
		const { done, value } = await reader.read();
		if (done) break;
		buffer += decoder.decode(value, { stream: true }).replace(/\r/g, "");

		const parts = buffer.split("\n\n");
		buffer = parts.pop()!;

		for (const part of parts) {
			if (!part.trim()) continue;
			const parsed = parseSSE(part);
			if (!parsed) continue;

			switch (parsed.event) {
				case "status":
					callbacks.onStatus?.(JSON.parse(parsed.data));
					break;
				case "tool_call":
					callbacks.onToolCall?.(JSON.parse(parsed.data));
					break;
				case "tool_result":
					callbacks.onToolResult?.(JSON.parse(parsed.data));
					break;
				case "reply":
					callbacks.onReply?.(JSON.parse(parsed.data));
					gotReplyOrError = true;
					break;
				case "error":
					callbacks.onError?.(JSON.parse(parsed.data).error);
					gotReplyOrError = true;
					break;
			}
		}
	}

	if (!gotReplyOrError) {
		throw new Error("Connection lost — no response received");
	}
}

export function parseSSE(raw: string): { event: string; data: string } | null {
	let event = "message";
	const dataLines: string[] = [];

	for (const line of raw.split("\n")) {
		if (line.startsWith("event:")) {
			event = line.slice(6).trim();
		} else if (line.startsWith("data:")) {
			dataLines.push(line.slice(5).trim());
		}
	}

	if (dataLines.length === 0) return null;
	return { event, data: dataLines.join("\n") };
}

export interface ConversationSummary {
 id: string;
 title: string;
 created_at: string;
 updated_at: string;
 message_count: number;
 preview: string;
}

export interface ConversationFull {
 id: string;
 title: string;
 created_at: string;
 updated_at: string;
 page_context: PageContext | null;
 messages: ChatMessage[];
}

export async function listConversations(): Promise<ConversationSummary[]> {
 return apiFetch<ConversationSummary[]>("/api/conversations");
}

export async function getConversation(id: string): Promise<ConversationFull> {
 return apiFetch<ConversationFull>(`/api/conversations/${encodeURIComponent(id)}`);
}

export async function deleteConversation(id: string): Promise<void> {
 await apiFetch<{ deleted: boolean }>(`/api/conversations/${encodeURIComponent(id)}`, {
  method: "DELETE",
 });
}

// ---- Bookmarks ----

export interface BookmarkEntry {
 doc_id: string;
 user_id: string;
 bookmarked_at: string;
 title: string | null;
 source: string | null;
 file_path: string | null;
 created_at: string | null;
 modified_at: string | null;
 size_bytes: number | null;
 type?: DocType;
}

export async function listBookmarks(): Promise<BookmarkEntry[]> {
 return apiFetch<BookmarkEntry[]>("/api/bookmarks");
}

export async function addBookmark(docId: string): Promise<void> {
 await apiFetch<{ doc_id: string }>("/api/bookmarks", {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ doc_id: docId }),
 });
}

export async function removeBookmark(docId: string): Promise<void> {
 await apiFetch<{ deleted: boolean }>(`/api/bookmarks/${encodeURIComponent(docId)}`, {
  method: "DELETE",
 });
}

export async function checkBookmarks(docIds: string[]): Promise<Record<string, boolean>> {
 return apiFetch<Record<string, boolean>>("/api/bookmarks/check", {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ doc_ids: docIds }),
 });
}
