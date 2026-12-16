# Architecture

## Overview

The documentation UI is a SvelteKit web application that provides a browsable interface to documentation indexed by the
documentation MCP server. It includes a real-time chat interface powered by Claude that has full context of the
documentation.

## Components

### Frontend (SvelteKit)

- **Layout**: Sidebar + content area, with an optional Search drawer. Chat is no longer a docked panel — it is a
  standalone `/chat` page (conversation history left, active conversation right). The header bar has the product
  name "Documentation Library" (shortened to "Library" on mobile) on the left and two icon groups on the right: utility
  actions (theme toggle, scan now, server status, print) and the Files / Search toggles plus a Chat **nav link**, separated by a
  vertical border. The "scan now" button triggers an immediate ingestion via `POST /api/scan` — the icon (refresh-cw)
  spins while scanning, and a banner anchored to the top-right corner of the viewport shows live progress. The banner
  text walks through: "Checking sources for changes…" (sync), "Found N documents from M sources to update" or
  "No changes detected" (after discovery), "Processing X/N — <doc path>" (per-file as work proceeds), and finally
  "Scan complete — N added, M updated, K removed" (or "Scan failed: …" / "Scan timed out"). Progress is polled from
  `/api/health` every 2 s during a scan; the backend exposes a `current_progress` field that mirrors the latest
  `scan_progress` event from the ingestion worker. The banner has a coloured left border (brand-blue while scanning,
  GOV.UK green for success-with-changes, GOV.UK red for errors) and a × dismiss button; it auto-clears 6 s after
  completion. Pages that display scan-affected data (homepage, `/status`) subscribe to a `scanTick` store and re-fetch
  when it ticks.
  The service navigation bar below the header contains page-level navigation links: Projects and Bookmarks. The
  per-bucket Root Docs / Dev Journal / Learning Journal / Engineering Team views that previously lived here were
  retired in Stage 2: the folder tree and the Search panel's type filter replaced those filename-substring
  buckets. The sidebar (file picker) and search panel have mutual exclusion — opening one closes
  the other. Keyboard shortcuts: `Cmd/Ctrl+B` toggles Files, `Cmd/Ctrl+K` toggles Search, `Cmd/Ctrl+J` goes to the
  `/chat` page, `Cmd/Ctrl+.` toggles the table of contents, and `?` opens a modal listing all shortcuts (suppressed when focus is in an
  input/textarea/contenteditable so search and chat keep accepting `?` as text). Shortcuts ignore Shift/Alt modifiers to
  avoid colliding with browser/devtools combos.
- **Sidebar**: Single-purpose Files panel — tree navigation organized by Source > Folder > Document, mirroring the
  actual on-disk repo structure. Sources collapse independently; the per-source body renders via `TreeNode.svelte`, a
  recursive component that splits each document's `file_path` into nested folder nodes. The top two folder levels
  auto-expand; deeper levels collapse by default. Expand-all / collapse-all controls operate via a one-shot
  `forceExpanded` prop that each `TreeNode` honours once and then releases back to local control. Source-tree data
  comes from `GET /api/sources/tree` (bulk) on first render; the client-side `buildFolderTree` helper
  (`src/lib/tree.ts`) turns the flat `{file_path}` list into the nested `FolderNode` tree. The tree has no type
  filter: the type controls live only in the Search panel.
- **Mobile Responsiveness**: Full-screen modal sidebar/search drawer on mobile (100% width in both portrait and
  landscape) with slide-in/out animations, swipe gestures (edge-swipe to open/close), 44px minimum
  touch targets, safe-area-inset handling for notched devices (top bar, content, sidebar, and chat input all respect
  `env(safe-area-inset-*)`), dynamic viewport height (`100dvh`), explicit 16px font size on mobile inputs to prevent iOS
  Safari auto-zoom, 16px base font size on mobile (up from 14px desktop default) for comfortable reading on phone
  screens, and a landscape-phone breakpoint (`max-height: 500px`) ensuring drawers remain full-screen modals on rotated
  phones. The `/chat` page stacks on mobile: the conversation list is shown by default and opening a conversation swaps
  to the conversation view with a back affordance.
- **Document Viewer**: Renders markdown documents with a GOV.UK caption-xl (`.doc-caption`) above the H1 showing the
  document's repo-relative file path in monospace, and a metadata bar below (bookmark · source · modified · words ·
  "View on GitHub") that wraps naturally on narrow viewports. The breadcrumbs + caption + title sit in the sticky `.doc-header`;
  the metadata bar lives just below as normal flow content and scrolls off the top with the body so it doesn't take
  up viewport real estate while reading. The body prose is capped at `var(--measure)` (75ch) as
  a defensive measure independent of the layout grid. Markdown is rendered via `marked` and passed through
  `sanitiseHtml` (DOMPurify) before reaching `{@html}` — see "Markdown rendering & XSS hardening" below. Relative
  links between documents (e.g. `[text](other.md)`) are automatically rewritten at
  render time so they navigate to the correct document within the app — the original markdown files are unchanged and
  still work on GitHub and locally. Links to `.md` files resolve to `/doc/{docId}` routes; links to other files (images,
  etc.) resolve to `/api/files/{docId}`. The link resolution logic lives in `src/lib/links.ts`, which also injects stable
  slug `id` attributes onto h1–h3 headings (deterministically deduplicated) and exposes `extractHeadings()` to populate
  the document table of contents. The TOC renders as a sticky right-rail (`DocToc.svelte`, 240px wide) next to the
  article column on viewports ≥1200px and hides below that breakpoint; the active heading is tracked via
  `IntersectionObserver` on the `.content` scroller, and clicking an entry smooth-scrolls to that heading. The rail can
  be toggled (open/closed) via `Cmd/Ctrl+.` or the list-icon button on the floating doc-controls pill, with the choice
  persisted in `localStorage` (`doc-toc-open`). A floating pill in the bottom-right corner shows scroll progress
  (percentage) and a bookmark
  toggle that stays in sync with the in-doc bookmark icon. The pill is hidden for PDFs and `@media print`. PDF files are detected by
  file extension and displayed in an inline iframe via the `/api/files/` proxy route, with "Open in new tab" and
  "Download" action buttons above the viewer. A print button in the top bar triggers `window.print()` with `@media print`
  styles that hide all UI chrome, force light colours, use compact 10pt typography with pre-wrap for code blocks, and
  render the metadata bar in a print-friendly layout. Print styles use `!important` to override Svelte-scoped styles.
- **Chat page**: `src/lib/components/ChatPanel.svelte` is the conversation
  area embedded inside the standalone `/chat` page (no longer a docked
  right-side panel). Messages render as a document-style transcript — a
  centred reading column with `YOU` / `AGENT` uppercase labels above each
  message, user content in a light `--accent-dim` tint, assistant content
  as plain markdown — replacing the prior chat-bubble layout. Supports
  multiline input (Shift+Enter for newlines, Enter to send) and message
  editing (pencil icon below sent user messages — clicking loads the text
  into the input, truncates from the edit point on submit). The textarea
  auto-focuses on mount and is re-focused after each reply so the user can
  keep typing without clicking back.
- **Search**: Dedicated search panel (separate from the sidebar). Typing searches after a 300 ms pause; Enter
  searches at once (`SearchPanel.svelte`). The server ranks the results (see *Backend* below); the panel shows 20.
  - **Filters.** Source and Type selects, an **Exclude non-documentation files** checkbox (the `excludeNotDocs`
    store, persisted as `exclude-not-docs`), and a collapsible Created/Modified date section.
  - **Type filtering is server-side.** `searchDocuments` (`src/lib/api.ts`) sends one comma-joined `exclude_types`
    parameter. The checkbox sends `exclude_types=not-docs`. A chosen type wins over the checkbox: it excludes every
    other type, so choosing "Not documentation" shows only those files even with the box ticked. The type list comes
    from `DOC_TYPE_VALUES` in `api.ts`, which the server's contract test compares with the server's own list.
  - **Date filters are client-side.** With any date set, the request asks for `limit=100` and the panel keeps the
    first 20 matches. The server reranks at most 50 chunks, so up to 50 documents come back to filter.
  - **Help.** A native `<details>` ("What does this exclude?") under the checkbox explains it, in the GOV.UK Details
    style.
  - **Degraded search.** `searchDocuments` returns `{ results, degraded }`, with `degraded` parsed from the
    `X-Search-Degraded` header. When it is non-empty, the panel shows a GOV.UK inset-text notice
    (`#search-degraded-notice`, inside a `role="status"` region) above the results, saying some documents may be
    missing or ranked lower than usual. A cleared box or a full search hides it; a stale response never changes it.
  - **Superseded searches.** A new keystroke, a submit or a cleared box aborts the search in flight
    (`searchDocuments` takes an `AbortSignal`), so the proxy aborts its upstream call and the docs server drops it. A
    response that still lands from an older search is dropped, as before.
  - Results show source tags, titles, file paths and dates. Search state (query, filters, results) survives closing
    and reopening the panel. Opening it closes the Files panel.
  - **Resizing.** On desktop both side panels have a resize handle on their right edge: a WAI-ARIA window splitter
    (`role="separator"` with `aria-valuenow`, 250–800 px). Drag it, or focus it and press the arrow keys (Shift for a
    bigger step), Home or End. The logic lives in `src/lib/resize.ts`. Widths persist as `sidebar-width` and
    `search-width`; the default is 320 px (384 px on large screens).
- **Homepage**: Project list table at `/` with sortable columns (Project, Status, Last updated, Documents). Default
  sort is by last updated descending. Click column headers to sort; click again to toggle direction. Between the
  masthead and the table sits a one-line summary bar — `<status badge> · N projects · N documents · last scan Xm ago`
  — that links to `/status`. Each row shows its per-source status badge plus a relative time-ago label beside the
  last-updated date. Health data is fetched in parallel with the tree and degrades gracefully if `/api/health` fails.
  Subtle zebra striping (`var(--bg-zebra)`) anchors row rhythm.
- **Source Pages**: Per-source view at `/source/<name>` and per-folder view at `/source/<name>/[...path]`, both
  rendering one flat (non-indented) table per directory. On the root view each directory is its own group with
  `Root Documents` (repo-root files) first; on the folder view the current folder's docs render in a `Files` group
  and any descendant directories become sibling groups (e.g. `Files`, `Archive`). Each table has **Title /
  Filename (basename) / Modified / Created / Lines** columns; a Recent / A-Z toggle sorts within every group. The
  folder view's masthead carries a GOV.UK caption-xl above the H1 chaining the source + parent folder labels
  (e.g. "SRE Agent › Documentation"); the H1 itself is the formatted current folder. Data comes from
  `GET /api/sources/{name}/tree` (404 if the source is not configured); `line_count` is derived server-side from
  stored content. The recursive `TreeNode.svelte` concertina is no longer used by the folder-browse route — it
  remains only in the Sidebar.
- **Server Status**: Admin page at `/status` showing backend health with per-source monitoring. Each source row shows:
  status (Healthy/Warning/Error/Unknown), file count, chunk count, last updated time, and last scanned time. Per-source
  status is computed from consecutive scan failures (1 = warning, 2+ = error) and staleness of last-checked relative to
  the poll interval (>2x = warning, >5x = error). The overall system badge aggregates these: Healthy (all sources OK),
  Degraded (any source warning/error), Error (all sources failing). Error messages are shown on hover. Status badges
  carry `aria-describedby` pointing at a visually-hidden `<dl>` of meanings so screen readers announce the description
  alongside the colour-coded label. Failure counts display in parentheses next to the status label. All columns are
  sortable; sort state persists in URL search params (`?sort=…&dir=…`) so refresh / bookmark / back-forward all work.
  The page polls source health every 30s while the tab is visible (paused on `visibilitychange`, immediate catch-up
  fetch on visible). Pure sort + interval helpers live in `src/routes/status/page-logic.ts` (unit-tested). Proxied
  via `/api/health`.

### Server Routes (SvelteKit)

SvelteKit server routes act as a proxy between the browser and the MCP server backend. This eliminates CORS concerns and
allows runtime configuration of the backend URL.

Routes, one `+server.ts` each under `src/routes/api/`. `src/routes/api/proxy-routes.test.ts` holds the same table as test
cases and fails when a `+server.ts` is added or removed without a matching case:

| Webapp route                           | Backend call                                 |
| -------------------------------------- | -------------------------------------------- |
| `GET /api/health`                      | `GET /health`                                |
| `POST /api/scan`                       | `POST /rescan`                               |
| `GET /api/search?…`                    | `GET /api/search?…` (query string as sent)   |
| `GET /api/sources/tree`                | `GET /api/sources/tree`                      |
| `GET /api/sources/:name/tree`          | `GET /api/sources/:name/tree`                |
| `GET /api/documents/:id`               | `GET /api/documents/:id`                     |
| `GET /api/files/:id`                   | `GET /api/files/:id` (raw bytes)             |
| `POST /api/chat/stream`                | `POST /api/chat/stream` (SSE passed through) |
| `GET /api/conversations`               | `GET /api/conversations`                     |
| `GET`, `DELETE /api/conversations/:id` | the same path and method                     |
| `GET`, `POST /api/bookmarks`           | the same (`GET` sends `user_id`, `default`)  |
| `POST /api/bookmarks/check`            | `POST /api/bookmarks/check`                  |
| `DELETE /api/bookmarks/:id`            | `DELETE /api/bookmarks/:id`                  |

- **Helpers.** Most routes use `proxyGet`, `proxyPost` or `proxyDelete` (`src/lib/server/api.ts`). `/api/files/` uses
  `proxyGetRaw`, which keeps `Content-Type` and `Content-Disposition` and sets `Content-Length`. One route calls
  `fetch` directly, `POST /api/chat/stream`, so it can stream, and it sends the same identity headers. Each helper
  takes the route's `RequestEvent` first, for those headers (*Identity forwarding* below).
- **Headers.** `proxyGet` drops every upstream header except the names in its optional `passHeaders` list, copied
  only when the docs server sent them, so nothing reaches the browser by accident. `/api/search` passes
  `X-Search-Degraded`, which names the search stages that failed (e.g. `dense` or `dense,rerank`).
- **Errors.** An unreachable backend gives a 502 on every route. Only the `proxyPost` routes (`scan`, `bookmarks`
  `POST`, `bookmarks/check`) time out, after 90 s, with a 502 "Request timed out". `/api/chat/stream` has no timeout.
- **Aborts.** `proxyGet` hands the browser request's abort signal (`event.request.signal`) to its upstream fetch.
  adapter-node aborts that signal when the browser's connection closes before the response ends, so a superseded
  search or a closed tab closes the upstream connection too, and the docs server stops that search before its next
  model step. The proxy then logs `upstream_abandoned` and answers 499, which nobody reads. The other helpers keep
  their upstream call running when the browser goes.
- **Streaming.** `/api/chat/stream` returns the upstream body unbuffered with `text/event-stream`, so each event
  reaches the browser as it arrives.
- **IDs.** SvelteKit decodes route params, so `/api/bookmarks/..%2Fconversations%2Fx` arrives as
  `../conversations/x`, which a URL would resolve to another endpoint. Every route with a param first runs
  `encodePathParam`, which refuses a `.` or `..` segment or a backslash with a 400 `{"error": "Invalid document ID"}`
  and no upstream call. The doc-ID routes (`documents`, `files`, `bookmarks/:id`) then percent-encode each segment,
  keeping `/` between segments and the doc-ID colon readable. `conversations/:id` and `sources/:name` encode the whole
  param as one segment.

### Identity forwarding

The docs server decides what each visitor may see (server ADR 0005). The webapp only carries the proof.
`upstreamHeaders(event)` in `src/lib/server/api.ts` builds the headers every upstream call sends:

| Header | Value | Sent when |
| --- | --- | --- |
| `Cf-Access-Jwt-Assertion` | the browser request's own header, unchanged | Cloudflare Access put one on the request |
| `X-Docs-Proxy-Secret` | `DOCS_PROXY_SECRET` | the variable is set |
| `X-Docs-Client-IP` | `CF-Connecting-IP`, else the socket address (`getClientAddress()`) | an address is known |

Nothing else from the browser request goes upstream: no cookies, no `Authorization`, no other header. The server
verifies the JWT itself. It trusts `X-Docs-Client-IP`, its rate-limit key for the public demo, only when the secret
matches its `DOCSERVER_PROXY_SECRET`. Without the secret the server keys public limits on the webapp's own address,
so every demo visitor shares one allowance.

Cloudflare may deliver a signed-in browser's identity only as the `CF_Authorization` cookie, without the header. The
comment on `upstreamHeaders` marks it as the one place to add a fallback that sends the cookie's value as
`Cf-Access-Jwt-Assertion`. The cookie header itself must never be forwarded.

### Public demo mode

`src/routes/+layout.server.ts` calls `loadScope` (`src/lib/server/session.ts`) once per full page load. It sends
`GET /api/session` upstream with the headers above and returns `"private"` or `"public"` as `data.scope`. It fails
closed: a network error, a non-2xx status, a 5-second timeout or an unexpected body all mean `public`, logged as
`session_error`. Pages treat anything but `"private"` as public.

In public scope the UI:

- shows a GOV.UK notification banner under the service navigation on every page (`PublicDemoBanner.svelte`): "This
  is a public demo. It shows documentation from public GitHub repositories only." The layout adds its height to
  `--header-height` and measures it again on resize
- hides the Scan now button, the server status link and the Bookmarks navigation link
- shows `NotInPublicDemo.svelte` in place of `/bookmarks` and `/status`
- on the doc page, renders no bookmark toggle (`BookmarkButton`, `FloatingDocControls canBookmark={false}`) and makes
  no bookmark lookup
- on `/chat`, drops the conversation history column, its delete control and the history fetch, and shows one
  conversation with a New button
- on the home page, fetches no health summary and shows no Status column.

Hiding a control is presentation only. The docs server refuses every write and every read of the owner's data in
public scope (403), whatever the UI shows.

### Markdown rendering & XSS hardening

The webapp renders untrusted markdown via `{@html}` in two places: ChatPanel assistant messages and `/doc/[id]`
document bodies. Both render paths pipe their `marked`-rendered HTML through `sanitiseHtml` (in `src/lib/sanitise.ts`),
which wraps `isomorphic-dompurify` with an allowlist covering the tags `marked` emits for standard markdown (plus
`<mark>` for future highlight support) and denies `<script>`, `<style>`, `<iframe>`, all event-handler attributes, and
`javascript:` / `data:` / `vbscript:` URIs. `isomorphic-dompurify` works in both SSR (jsdom shim) and the browser.
ChatPanel's `renderMarkdown` wraps both its return paths (link-rewrite via `renderMarkdownWithLinks` and plain
`marked.parse`); `renderMarkdownWithLinks` in `src/lib/links.ts` also sanitises internally, so the link-rewrite path
is double-wrapped as defence-in-depth (DOMPurify is idempotent). Unit tests in `src/lib/sanitise.test.ts` cover the
strip side, the preserve side, and idempotence.

### Content-Security-Policy

Every server response carries a `Content-Security-Policy` header, set in
`src/hooks.server.ts` via `buildCspHeader()` (in `src/lib/server/csp.ts`).
This is the second security layer — DOMPurify is the in-app sanitiser; CSP
is what the browser enforces even if a sanitiser bypass shipped.

The first-pass policy (round 4) is deliberately permissive:

- `default-src 'self'` — no cross-origin loads by default.
- `script-src 'self' 'unsafe-inline' https://static.cloudflareinsights.com` — SvelteKit
  hydration uses inline bootstrap scripts; nonce-based tightening is a follow-up. Cloudflare's
  Web Analytics beacon, injected into every itsa-pizza.com page, loads from
  `static.cloudflareinsights.com` (2026-12-11; before that the CSP blocked it and the site counted
  nothing). It reports to the site's own `/cdn-cgi/rum`, so `connect-src` stays `'self'`.
- `style-src 'self' 'unsafe-inline'` — Svelte component scoped styles
  render as inline `<style>`.
- `img-src 'self' data:` — markdown can embed `data:` image URIs.
- `connect-src 'self'` — backend lives behind the same-origin proxy.
- `frame-src 'self'` — PDFs are embedded same-origin via `/api/files/...`.
- `frame-ancestors 'none'` — no clickjacking.
- `base-uri 'self'`, `form-action 'self'`, `object-src 'none'` — lock the
  classic CSP escape hatches.

The handler only sets the header if it's not already present on the
response, so per-route overrides remain possible. Unit tests in
`src/lib/server/csp.test.ts` lock the directive shape.

### Logging

The webapp emits structured JSON logs to stdout (and stderr for errors), matching the backend's log shape so the
streams aggregate cleanly when read together. The logger lives in `src/lib/server/logger.ts` and is wired into
SvelteKit via `src/hooks.server.ts`. All entries include `timestamp`, `level`, `logger: "docwebapp"`, `message`, and
an `event` discriminator.

| Event             | When                                            | Notable fields                                                |
| ----------------- | ----------------------------------------------- | ------------------------------------------------------------- |
| `server_start`    | Once on boot                                    | `api_url`, `node_env`, `port`                                 |
| `request_done`    | Every browser request that completes            | `request_id`, `method`, `path`, `status`, `duration_ms`       |
| `server_error`    | SvelteKit `handleError` hook fires              | `request_id`, `path`, `error`, `stack`                        |
| `upstream_call`   | Proxy call returned 4xx/5xx, or took ≥ 1 s      | `method`, `upstream_path`, `upstream_status`, `duration_ms`   |
| `upstream_error`  | Proxy fetch threw or timed out                  | `method`, `upstream_path`, `duration_ms`, `error`             |
| `upstream_abandoned` | The browser went away during a `proxyGet` call, which aborted it | `method`, `upstream_path`, `duration_ms`           |

Severity rules: `request_done` logs at `info` for 2xx, `warn` for 4xx, `error` for 5xx. `upstream_call`
(`logUpstream` in `src/lib/server/api.ts`) logs nothing for a fast 2xx: `error` for 5xx, `warn` for 4xx, and `warn`
for a 2xx that took `duration_ms ≥ 1000` (slow-call signal). The two routes that call `fetch` directly
(`DELETE /api/conversations/:id`, `POST /api/chat/stream`) log no upstream events. Failures inside the proxy
(`upstream_error`) — e.g. backend container down, DNS failure, 90s POST timeout — log at `error` with the underlying
exception message; previously these were swallowed silently. `upstream_abandoned` logs at `info`: a browser that
leaves is not a failure.

A short per-request id (base36 counter) is generated in the `handle` hook, stored on `event.locals.requestId`, and
included in every log line for the request, so a single user action can be traced through the request log and any
errors it produced.

### Backend (Documentation MCP Server)

The MCP server provides REST endpoints alongside its MCP tools. The webapp calls these (full list in the route table
above):

- `GET /api/sources/tree`, `GET /api/sources/:name/tree` — per-source file lists for the sidebar, the home page and the
  source pages. Each file row has exactly `doc_id, source, file_path, title, created_at, modified_at, size_bytes,
  type, line_count` (contract C2, `KnowledgeBase.get_source_files`).
- `GET /api/documents/:doc_id` — full document content.
- `GET /api/search?q=&source=&limit=&exclude_types=` — hybrid search (`KnowledgeBase.search_documents`):
  - SQLite FTS5 BM25 over chunk text and title, plus Chroma embeddings (all-mpnet-base-v2), fused with reciprocal rank
    fusion (k=60);
  - the top 50 chunks are reranked by a cross-encoder, and the best chunk per document is kept;
  - `limit` defaults to 20 and is clamped to 1–100 (a non-integer is a 400);
  - `exclude_types` is comma-separated and applies to both retrieval legs;
  - each row is exactly `doc_id, source, file_path, title, created_at, modified_at, score, snippet, type` (contract C1).
- `POST /api/chat/stream` — the chat agent, streamed as server-sent events (`status`, `tool_call`, `tool_result`,
  `reply`, `error`).
- `GET /api/session` — `{"scope": "private" | "public"}`. Called server-side only, by `+layout.server.ts`. The webapp
  has no `/api/session` route of its own.
- `GET`/`DELETE /api/conversations…`, `/api/bookmarks…`, `GET /health` and `POST /rescan`.

The server's `tests/test_web_contract.py` parses `src/lib/api.ts` and checks its interfaces, the `DocType` list, the
`ScanProgress` phases and the search parameters against a seeded server, so a change on either side that breaks the
other fails in CI.

## Deployment

Both services run in the same docker-compose stack:

- `docserver` — MCP server on port 8080 (mapped to 8085)
- `documentation-webapp` — SvelteKit app on port 3000 (mapped to 3002)

The UI connects to the backend via the internal Docker network using `http://docserver:8080`.

## Environment Variables

| Variable            | Where        | Description                                    |
| ------------------- | ------------ | ---------------------------------------------- |
| `API_URL`           | UI container | Backend URL (default: `http://localhost:8080`) |
| `DOCS_PROXY_SECRET` | UI container | Sent as `X-Docs-Proxy-Secret`. Must equal the server's `DOCSERVER_PROXY_SECRET`. Unset: the client IP is still sent, but the server ignores it |
| `ANTHROPIC_API_KEY` | MCP server   | Required for the chat endpoint                 |
| `PORT`              | UI container | Server port (default: `3000`)                  |

SvelteKit 3 hands the app code only the variables declared in `src/env.ts`, imported from `$app/env/private`. An
undeclared variable reads as `undefined` with no error, so add one line there for each new UI variable. `PORT` is read
by adapter-node itself and needs no declaration.
