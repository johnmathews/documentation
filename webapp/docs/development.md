# Development

## Prerequisites

- Node.js 22+
- [uv](https://docs.astral.sh/uv/) (for running the backend)
- The documentation MCP server, which lives beside this app in `../server`

## Running locally

You need **two processes** running: the backend MCP server and the frontend SvelteKit dev server.

### 1. Start the backend

```bash
cd ../server

# Install dependencies (first time only)
uv sync --group dev

# Start the server
DOCSERVER_DATA_DIR=./local-data DOCSERVER_CONFIG=./config/sources.local.yaml DOCSERVER_ACCESS_MODE=off \
  uv run python -m docserver
```

The backend starts on **port 8080** by default.

- `DOCSERVER_DATA_DIR=./local-data` is required because the default `/data` path only exists inside the Docker container.
- `DOCSERVER_CONFIG=./config/sources.local.yaml` points to a local sources config. See `../server/README.md` for how to configure sources.
- `DOCSERVER_ACCESS_MODE=off` gives every request private scope. The server's default, `enforce`, refuses to start
  without Cloudflare Access settings.

**Fast path for UI work.** By default the backend runs an ingestion cycle on
startup and again every 30 minutes — it loads the embedding model, git-fetches
every configured repo, and re-embeds changed docs. That makes laptops hot and
slow for no benefit when you're only iterating on the frontend against an
already-indexed corpus. Since `local-data` persists across runs, add
`DOCSERVER_POLL_INTERVAL=0 DOCSERVER_INGEST_ON_START=0` to serve the existing
corpus and skip all automatic ingestion:

```bash
DOCSERVER_DATA_DIR=./local-data DOCSERVER_CONFIG=./config/sources.local.yaml \
DOCSERVER_POLL_INTERVAL=0 DOCSERVER_INGEST_ON_START=0 DOCSERVER_ACCESS_MODE=off \
uv run python -m docserver
```

The server boots instantly and stays cool. When you do need fresh docs, POST
`/rescan` on the backend (or omit the two flags for one run). See the backend
repo's `docs/operations.md` → *Fast local development*.

### 2. Start the frontend

```bash
# Install dependencies (first time only)
npm install

# Start the dev server
npm run dev
```

The frontend starts on **port 5173** and proxies API requests to the backend at `http://localhost:8080` (configured in `.env`).

### Verify it works

Open http://localhost:5173 — you should see the UI without "Backend unavailable" errors. If the backend has no sources configured, you'll see "No documentation sources have been indexed yet", which is normal.

### Seeing the public demo locally

The webapp and the server on one machine talk over loopback, which the server always treats as private, so the demo
banner never shows in the setup above. To see public mode, start the server as in `../server/docs/operations.md` →
*Trying public scope locally* (placeholder Access settings, `enforce`), and set `API_URL` in `.env` to the machine's
LAN address, `http://<LAN address>:8080`. Only sources marked `public: true` in `sources.local.yaml` then appear.

## Configuration

The `.env` file configures the backend URL for local development:

```
API_URL=http://localhost:8080
```

In Docker/production, this is overridden by the `environment` key in `server/docker-compose.yml` (`API_URL=http://docserver:8080`). Do not change the port in `.env` — the backend defaults to 8080.

`DOCS_PROXY_SECRET` is optional locally. Set it to the server's `DOCSERVER_PROXY_SECRET` only to test the public
chat limits per visitor. Every variable the server code reads must be declared in `src/env.ts`
(`docs/architecture.md` → *Environment Variables*).

## Key commands

```bash
npm run dev            # Start dev server
npm run build          # Production build
npm run preview        # Preview production build
npm run test           # Run unit tests
npm run test:coverage  # Run unit tests with coverage (HTML report at coverage/index.html)
npm run test:e2e       # Run end-to-end tests (Playwright, e2e/)
npm run check          # svelte-check: types and a11y; fails on any warning
npm run lint           # ESLint
```

The server's `server/tests/test_web_contract.py` parses `src/lib/api.ts` and checks its types against real server
responses. Change a response type here and that test fails in `server/` CI until both sides agree.

`test:coverage` uses the `@vitest/coverage-v8` provider. The text summary
prints to stdout and the HTML report is written to `coverage/`
(gitignored). No thresholds are configured yet — visibility only.

## Project structure

```
src/
  lib/
    api.ts                # Client-side API types and fetch wrappers; streamChat/parseSSE for chat SSE
    api.test.ts           # searchDocuments params (exclude_types, limit), result filtering, degraded-header parsing
    sse.test.ts           # Tests for SSE parser and streaming chat
    resize.ts             # Panel width maths + `splitter` action (WAI-ARIA window splitter)
    resize.test.ts        # Keys, drag, clamping, cleanup
    tree.ts               # Pure helpers that build a nested FolderNode from a flat doc list
    tree.test.ts          # Unit tests for buildFolderTree / collectAllDocs
    stores.svelte.ts      # Shared reactive state (doc ID, sidebar state, DOC_TYPES, excludeNotDocs)
    colors.ts             # Deterministic source tag colors
    titles.ts             # Display formatting for sources and titles
    links.ts              # Relative-link rewriter; sanitises marked output before return
    sanitise.ts           # sanitiseHtml() — DOMPurify wrapper for both {@html} surfaces
    server/
      api.ts              # Proxy helpers (proxyGet/proxyPost/proxyDelete/proxyGetRaw), upstreamHeaders, encodePathParam
      api.test.ts         # Proxy helpers: URLs, timeouts, 502s, logging, identity headers, path guard
      session.ts          # loadScope: GET /api/session, fails closed to "public"
      session.test.ts
    components/
      Sidebar.svelte      # Source-rooted folder tree navigation (uses TreeNode)
      TreeNode.svelte     # Recursive collapsible folder/leaf renderer
      TocPanel.svelte     # Table of contents for the current document (active heading tracking)
      FloatingDocControls.svelte  # Bottom-right pill: scroll progress + bookmark toggle (44px touch targets)
      SearchPanel.svelte  # Search: source, type, exclude-non-docs (with <details> help) and date filters
      ChatPanel.svelte    # Conversation area used by the /chat page (.messages is aria-live)
      Breadcrumbs.svelte  # Breadcrumb navigation (clickable folder segments; supports a generic `crumbs` prop)
      BookmarkButton.svelte  # Bookmark toggle (inline in the doc-meta bar)
      PublicDemoBanner.svelte  # GOV.UK notification banner shown in public scope
      NotInPublicDemo.svelte   # Stand-in for /bookmarks and /status in public scope
  routes/
    +layout.server.ts     # Loads the visitor's scope once per page load (data.scope)
    +layout.svelte        # Main layout (header, sidebar, search drawer, Chat nav link to /chat, demo banner)
    layout.test.ts        # Public mode: banner shown, write controls hidden
    public-scope.test.ts  # Public mode across pages
    chat/                 # Standalone /chat page (history list + conversation area)
    source/[name]/[...path]/  # Folder-browse route (concertina subtree, shared with /source/[name])
    +page.svelte          # Home page (project list with metadata + summary bar)
    doc/[id]/
      +page.svelte        # Document viewer (single-line metadata bar, 75ch body measure)
    status/
      +page.svelte        # Server status (sort persisted to URL; polls health every 30s)
      page-logic.ts       # Pure helpers: parseSortParams / buildSortQuery / POLL_INTERVAL_MS
    api/                  # Server-side proxy routes (13; see docs/architecture.md)
      proxy-routes.test.ts  # One case per route; fails if a +server.ts has no case
      health/  scan/  search/
      sources/tree/  sources/[name]/tree/
      documents/[...id]/  files/[...id]/
      chat/stream/
      conversations/  conversations/[id]/
      bookmarks/  bookmarks/check/  bookmarks/[...id]/
  hooks.server.ts         # Request id, CSP header, request logging
  hooks.server.test.ts
```

## Docker

```bash
# Build
docker build -t unified-documentation-webapp .

# Run (standalone, connecting to a backend on the host)
docker run -p 3001:3000 -e API_URL=http://host.docker.internal:8080 unified-documentation-webapp
```

In production, both services run via `server/docker-compose.yml` where the UI connects to the backend at `http://docserver:8080` (container-to-container networking).

## Logs

The server emits structured JSON logs to stdout (errors to stderr). One line per request, plus a line for
each upstream call that fails, returns 4xx/5xx or takes 1 s or more. View them with:

```bash
# In Docker
docker logs -f documentation-webapp

# Locally, the dev server's `console`-style adapter output mixes with the JSON lines —
# pipe through jq for readability:
npm run dev 2>&1 | jq -R 'fromjson? // .'
```

See `docs/architecture.md` § Logging for the full list of events and fields.

## SSE streaming

The chat feature uses Server-Sent Events for real-time progress during the agentic tool-use loop. The backend (`sse-starlette`) sends events with `\r\n` line endings (CRLF), which the frontend normalizes to `\n` (LF) before parsing. The `parseSSE()` function in `api.ts` extracts event type and data from each SSE frame. Event types: `status`, `tool_call`, `tool_result`, `reply`, `error`.

The SvelteKit server route at `src/routes/api/chat/stream/+server.ts` proxies the SSE stream from the backend, preserving the streaming `ReadableStream` body without buffering.
