# Architecture

> Looking for *why* a particular shape was chosen rather than *what* it
> looks like? See [Architecture Decision Records](adr/README.md). The
> ADR set covers the chroma sidecar topology (ADR 0001), the per-cycle
> ingestion subprocess (ADR 0002), the chat-model startup probe
> (ADR 0003), the hybrid search pipeline (ADR 0004) and the access model
> (ADR 0005). For what is decided now, read the digest first:
> [ADRs in force](adr/in-force.md).

## Overview

The Unified Documentation Server has three layers:

```
Git Repos (local/remote)
        |
        v
  [Ingestion Layer]     Polls repos, parses markdown, chunks text
        |
        v
  [Knowledge Base]      SQLite (metadata) + ChromaDB (vector embeddings)
        |
        v
  [MCP Server]          mcp MCPServer, stateless streamable HTTP; tools in tools.py
```

## Ingestion Layer

**Module:** `src/docserver/ingestion.py`

The ingestion layer manages git repositories and converts markdown files into searchable documents.

### Components

- **RepoManager**: Handles git operations for a single source. Remote repos are cloned into `/data/clones/<source_name>/` on first run, then fetched and hard-reset to `origin/<branch>` on later cycles. A clone directory that is not a valid repository, or whose HEAD is corrupt, is deleted and cloned again in the same cycle. It only ever deletes a path directly inside `/data/clones/`; config loading rejects source names that are empty, `.`, `..` or contain a slash. Local sources are read as plain directories: no git command ever runs on them.

- **DocumentParser**: Reads files and extracts metadata. Supports two parsing modes:
  - **Markdown** (`parse_markdown`): Reads text content, extracts title from first `#` heading (or filename as fallback), creation date (from `git log --follow --diff-filter=A`), modification time (filesystem mtime), and file size. Content is stored for chunking and search.
  - **Binary** (`parse_binary`): For non-text files like PDFs (extensions in `BINARY_EXTENSIONS`). Stores metadata only (title from filename stem, dates, size) with empty content. Binary files are not chunked or embedded — they appear in the sidebar tree but are served raw via the `/api/files/` endpoint rather than rendered as text.

- **Chunking** (section-aware): Documents are split into ~400-character chunks using a multi-step strategy:
  1. Parse markdown headings into a section tree
  2. Within each section, group blocks (paragraphs, lists, code fences) into chunks at ~400 chars
  3. Prepend each chunk with its section heading path (e.g. `[Setup > Networking > Ports]`) so chunks are self-describing in isolation
  4. Add ~100 chars of overlap from the previous chunk (prefixed with `[...]`) to preserve context across boundaries

  Special handling:
  - **Lists**: Contiguous list items (`-`, `*`, `1.`) are kept together as a single block
  - **Code fences**: Everything between ` ``` ` markers stays in one block; headings inside code fences are ignored
  - **Oversized blocks**: Blocks larger than the target size are emitted whole rather than split mid-content

- **Ingester**: Runs one full ingestion cycle. The docserver never runs it in its own process: an `IngesterSupervisor` (`ingestion_supervisor.py`) owns an APScheduler timer controlled by the `poll_interval` setting (default: 1800 seconds / 30 minutes), and on each tick, `POST /rescan` or `reindex` it spawns `python -m docserver.ingestion_worker`, which runs `Ingester.run_once` and exits (ADR 0002). A watchdog kills a worker that runs past `DOCSERVER_INGEST_TIMEOUT` (default 3600 s) or prints nothing for `DOCSERVER_INGEST_STALL_TIMEOUT` (default 300 s, paused while the worker syncs); the kill takes the worker's whole process group. On each cycle:
  1. Clean up orphaned sources — detects renames via URL matching before deleting (see below)
  2. Sync all repos in parallel using a thread pool (clone on first run, then fetch + hard reset to match remote)
  3. **Short-circuit when the remote HEAD is already indexed**: each remote clone records the last commit whose walk finished with no write errors (`.git/docserver-indexed-head`, event `indexed_head_recorded`). When the HEAD equals that commit and the source has documents, the ingester logs `skip_unchanged` and skips the per-source pipeline (no file walk, no SQLite reads, no `git log` for creation dates). Any other state walks the source, so a cycle killed part-way resumes on the next cycle without a new push. A remote whose HEAD cannot be read is skipped as an error (`remote_head_unreadable`) and keeps its documents. **Local sources are not short-circuited** because they have no HEAD to compare; they always proceed to the file walk and rely on content-hash comparison (step 6) to detect edits.
  4. Enumerate files matching glob patterns (default: `**/*.md`). Add `**/*.pdf` to include PDFs. Root-level `README.md` files are always included even when custom patterns are specified. Files matching `exclude_patterns` are removed after inclusion matching.
  5. Bulk-fetch git creation dates for all files in a single `git log` call (with per-file fallback for renamed files)
  6. Compare SHA-256 content hash against stored hash — skip unchanged files
  7. Parse and chunk changed files
  8. Batch-upsert into the knowledge base in batches of 64 items, chunks before their parent. A parent row carries the file's `content_hash`, which is what lets a later cycle skip the file, so a parent whose chunks failed is held back. A file that cannot be read (`OSError`) keeps its old copy and blocks the HEAD record for that cycle
  9. Delete stale documents that no longer exist in the repo

  **Performance optimizations:**
  - **Parallel source sync**: Git fetch/pull for multiple sources runs concurrently via `ThreadPoolExecutor` (up to 2 workers; 4 parallel git forks could exceed the container's memory limit). Ingestion (KB writes) remains sequential since SQLite and ChromaDB are not thread-safe.
  - **Bulk git dates**: Instead of spawning one `git log` subprocess per file, a single `git log --diff-filter=A --name-only` call retrieves creation dates for all files. Files not found (e.g. renamed) fall back to per-file lookup.
  - **Batch ChromaDB upserts**: Chunks are collected and upserted in batches (flushed every 64 items), so the ONNX embedding model runs `DOCSERVER_EMBEDDING_BATCH_SIZE` chunks (default 8) per forward pass instead of one at a time.
  - **Batch SQLite upserts**: Uses `executemany` within a single connection/transaction instead of one connection per document.
  - **Content hash skipping**: Uses SHA-256 content hashing (not filesystem mtime), so files are correctly skipped even after a fresh clone where all mtimes are reset.

  Typical poll cycles (no changes) finish in seconds. Each file being indexed is logged with a progress counter, change type (`new` or `modified`), file path, and chunk count. Batch flushes are logged with item counts and running totals. Completion stats break down files into new/modified/skipped/deleted/error counts.

  Orphan cleanup only runs during full ingestion cycles (not when specific sources are targeted via the `sources` parameter).

- **Rename detection**: When a source name changes in `sources.yaml` but points to the same repository, the ingester detects this and migrates data in-place instead of deleting and re-indexing from scratch. Detection works by comparing the git remote URL of orphaned clone directories against configured source URLs. URLs are normalised (stripped of credentials, `.git` suffix, trailing slashes, case-insensitive) so that `https://token@github.com/User/Repo.git` and `https://github.com/user/repo` match correctly. When a rename is detected:
  1. SQLite doc_ids and source columns are updated to the new name
  2. ChromaDB entries are migrated with their existing embeddings preserved (no re-computation)
  3. The clone directory is renamed

  This avoids expensive re-cloning and re-embedding. A typical rename migration completes in under a second versus minutes for a full re-index. If the new name already has data in the KB, the rename is skipped and the orphan is deleted normally (prevents false matches).

### Document ID Scheme

Each file produces two types of records:

| Type | Doc ID Format | Purpose |
|------|--------------|---------|
| Parent doc | `source:relative/path.md` | Metadata-only record for structured queries |
| Chunk      | `source:relative/path.md#chunk0` | Text content for semantic search            |

Parent docs have `is_chunk = False` and are stored in SQLite only. Chunks have `is_chunk = True` and are stored in both SQLite and ChromaDB.

Binary files (e.g. PDFs) are stored as parent docs with empty content and zero chunks. They appear in the document tree but have no vector embeddings and are not searchable. The raw file is served via the `/api/files/` endpoint.

## Knowledge Base

**Module:** `src/docserver/knowledge_base.py`

Dual-store design:

### SQLite (`/data/documents.db`)

Stores all document metadata in a single `documents` table:

```sql
doc_id        TEXT PRIMARY KEY
source        TEXT NOT NULL
file_path     TEXT NOT NULL
title         TEXT
content       TEXT
chunk_index   INTEGER
total_chunks  INTEGER
created_at    TEXT           -- UTC ISO timestamp (+00:00) of the commit that added the file
modified_at   TEXT           -- UTC ISO timestamp (+00:00) from file mtime
indexed_at    TEXT           -- ISO timestamp when we indexed it
size_bytes    INTEGER
is_chunk      BOOLEAN
section_path  TEXT           -- heading hierarchy, e.g. "Setup > Ports"
content_hash  TEXT           -- SHA-256 of file content for change detection
type          TEXT           -- one of documentation/journal/prompt/not-docs
```

A secondary `meta (key, value)` table records a versioned cache key the last
time classifications were reapplied. The key combines
`_DOC_TYPES_DEFAULTS_VERSION` (a string in `knowledge_base.py` — currently
`v2`) with the SHA256 of `document-types.yml`, stored as `"{version}:{sha}"`
(empty `sha` when no YAML is present). On startup the docserver compares the
current combined key against the stored value; identical values
short-circuit (O(1) check), differing values trigger a backfill that
reclassifies every parent doc and syncs ChromaDB metadata. Bumping
`_DOC_TYPES_DEFAULTS_VERSION` therefore forces a one-shot reclassification
across every deployment, even when no YAML file is in use — required
whenever the baked-in default rules change.

Every stored timestamp is UTC with a `+00:00` suffix, so sorting and date
bounds can compare them as strings. git's `%aI` keeps the author's offset, so
the ingester converts it (`to_utc_iso` in `knowledge_base.py`). Rows written
before 2026-12-10 kept their offset; each init converts any `created_at` that
does not end `+00:00`, parent and chunk rows alike, and logs
`created_at_utc_backfill`. Once the table is clean that step is one query that
finds nothing. NULL stays NULL, and a value that won't parse is left as it was
with a warning. `query_documents()` converts a bound that carries an offset
or `Z` to UTC; a bare date or naive time is read as UTC.

Supports structured queries like:
- "When was documentation about X created?"
- "List all files in source Y"
- "What was indexed after date Z?"

Parent docs (non-chunks) are returned by `query_documents()` so results represent whole files, not fragments.

#### Document types

Each parent document and chunk carries a `type` in the `documents` table.
Stage 2 ships four types — `documentation`, `journal`, `prompt`, `not-docs` —
defined in `config/document-types.yml` (resolved from `DOCSERVER_DOCUMENT_TYPES_CONFIG`,
defaults to `/config/document-types.yml`). When the YAML is absent, the
classifier falls back to a baked-in default rule set
(`_DEFAULT_GLOBAL_RULES` in `config.py`) that covers the common cases —
`**/journal/**` → `journal`, `**/prompts/**` → `prompt`, `**/*.lock` and
`**/.DS_Store` → `not-docs` — so the webapp's Journal page works
out-of-the-box without an operator copying the example YAML. An explicit
YAML's `global_rules` REPLACES the defaults (no merge). Classifier rules
are first-match-wins, per-source before global, then `fallback_type`. When
`document-types.yml` is a directory (left by an old single-file bind mount)
the server logs `doc_types_config_is_directory` and uses the defaults; when
the `.yml` file is missing it uses a `.yaml` sibling if there is one
(`doc_types_config_alt_extension`).

Search, query and chat accept `exclude_types`; REST `/api/search` takes it
comma-separated and/or as repeated `exclude_type` parameters. The parent
document's `type` in SQLite decides exclusion. BM25 joins `documents`; the
dense leg's Chroma `$nin` filter on chunk metadata is only a pre-filter
(Chroma keeps records with no `type` key), and every candidate is checked
against SQLite before it is returned.

If the backfill's Chroma type sync fails, the server does not record the rules
hash. It sets the `meta` flag `doc_types_chroma_dirty=1` (event
`doc_types_chroma_dirty`) instead, and the next start reconciles: it pages
through Chroma's chunk metadata and sets each chunk's `type` to its SQLite
value (`doc_types_chroma_reconciled`, field `fixed`). Sync and reconcile both
work in batches of 500.

### ChromaDB (sidecar service)

ChromaDB runs as a **separate Docker service** (the `chroma` container in
`docker-compose.yml`) that owns its own volume at `/chroma-data`. The
docserver and the ingestion worker both connect to it via
`chromadb.HttpClient(host=DOCSERVER_CHROMA_HOST, port=DOCSERVER_CHROMA_PORT)`.

This separation is required, not merely convenient: in `chromadb >= 1.5.x`,
opening two `PersistentClient` instances against the same on-disk path
corrupts the SQLite store backing Chroma (chroma-core/chroma#5868). With
the ingestion worker now running as a separate process from the server,
both processes need a single owner of the database — the sidecar fills
that role.

For tests, `KnowledgeBase` falls back to an in-process `PersistentClient`
when `DOCSERVER_CHROMA_HOST` is unset. The test path is single-process so
the sidecar is not needed.

Stores chunk text with vector embeddings for the **dense leg of L1** (see "Search Pipeline" below). Uses the **all-mpnet-base-v2** embedding model via ONNX Runtime (768 dimensions, ~110MB resident, runs locally with no external API calls). The embedding model is loaded **client-side** (in the docserver and ingestion worker processes), not in the Chroma sidecar — only pre-computed vectors cross the wire. ONNX Runtime was chosen over PyTorch-based sentence-transformers to keep Docker images small (~650MB vs ~8GB) and build times fast. The Dockerfile uses a multi-stage build: the builder stage installs dependencies and downloads the model, then the final stage copies the result with `--chown` to avoid layer duplication. Unused onnxruntime transitive dependencies (sympy, mpmath) are stripped in the builder stage.

Only chunks are stored in ChromaDB. Parent docs are excluded since they have no content body. Each chunk's metadata in ChromaDB includes `source`, `file_path`, `title`, `chunk_index`, `total_chunks`, and `section_path` for filtering.

## Search Pipeline

Two entry points run the same two-stage hybrid pipeline (ADR 0004):

- `KnowledgeBase.search_detailed()` is chunk-level: the `search_docs` tool, for
  both MCP and chat.
- `KnowledgeBase.search_documents_detailed()` is parent-level: `/api/search`.
  Each row has the nine contract C1 keys: `doc_id`, `source`, `file_path`,
  `title`, `created_at`, `modified_at`, `score`, `snippet`, `type`.

Both return a `SearchOutcome`: the results, the stage timings (`SearchTimings`:
`embed_ms`, `dense_ms`, `bm25_ms`, `fuse_ms`, `rerank_ms`, `total_ms`, the
candidate counts and the cold-load flags) and `degraded`, the stages that
failed. `slot_wait_ms` is the time the query embedding and the rerank waited
for `INFERENCE_SLOT`, summed: each passes a `SlotWait` (`embedding.py`) to the
model call, which adds the time it took to get the slot. `embed_ms` and
`rerank_ms` include that wait. `search()` and `search_documents()` are thin
wrappers that return the results alone. The `search` and `api_search` log
events carry the timings.

`search_documents_detailed()` also takes `abandoned`, a `threading.Event` that
`/api/search` sets when its client disconnects. The search checks it before the
query embedding and before the rerank, and the `SlotWait` checks it again as
each model call gets `INFERENCE_SLOT`, the wait that matters under load. Once
it is set, the search runs no more model work and returns no results, with
`SearchOutcome.abandoned` naming the stage: `embed`, `embed_slot`, `rerank` or
`rerank_slot`. An abandoned search is not counted in `search_health()`.

```
Query
  │
  ├─► L1a: SQLite FTS5 BM25         (top 100 chunks)
  │     bm25(chunks_fts, 2.0, 1.0)  — title weighted 2x content
  │
  └─► L1b: ChromaDB cosine          (top 100 chunks)
  │     all-mpnet-base-v2 (768d)
  │
  ▼
RRF fusion (k=60) ──► top 50 chunks
  │
  ▼
L2: cross-encoder/ms-marco-MiniLM-L6-v2 (ONNX int8)
  │
  ▼
Dedup chunk → parent (best chunk wins)  ──►  top N parent docs
```

Why each stage exists:

- **BM25 (L1a)** rescues queries on rare named entities and exact identifiers
  (proper nouns, product names, version strings) where dense embeddings cluster
  in the semantic neighbourhood without distinguishing the surface form. Title
  is included in the FTS5 columns and weighted 2× the content, so title-only
  matches still surface. Tokenizer: `unicode61 remove_diacritics 2` — no
  stemming, so `Strava` matches `strava` matches `STRAVA`.
  `_sanitize_fts_query` turns the query into quoted tokens joined by `OR`, for
  recall: a chunk matching some words is a candidate, and BM25 still ranks
  chunks matching more words higher. It strips `"`, punctuation at either end
  of a token and NUL bytes, drops 43 English stop-words unless every token is
  one, and keeps at most 16 tokens. Quoting means no query can raise an FTS5
  syntax error.
- **Dense (L1b)** handles paraphrase and conceptual queries where the user's
  wording differs from the document's wording. BM25 alone fails here. The
  docserver embeds the query itself (the same ONNX all-mpnet-base-v2 model the
  worker uses) and sends the vector to Chroma; the sidecar never runs a model.
- **RRF fusion** combines the two ranked lists without requiring score
  normalisation; only rank position matters. k=60 is the standard default.
- **Cross-encoder (L2)** re-scores each candidate with full query–passage
  attention, resolving cases where both BM25 and dense produce plausible but
  wrong orderings. ms-marco-MiniLM-L6-v2 was chosen over heavier models (L12,
  bge-reranker) and LLM rerankers: ~85 MB resident, no API calls. It is the
  cost of a search: about 0.5 s for 50 pairs on an M2 Max laptop and 6.1 s on
  the infra VM before 2026-12-11 (ADR 0004's note of that date has the numbers).

Settings (env vars, in `config.py`; `50`, `512` and `384` restore the pipeline as it was before 2026-12-11):

| Env var | Default | Effect |
|---|---|---|
| `DOCSERVER_RERANK_CANDIDATES` | 40 | Fused L1 chunks the cross-encoder reranks. Also caps `search_docs` `num_results` and `/api/search` `limit`: no search returns more |
| `DOCSERVER_CHAT_RERANK_CANDIDATES` | 30 | Fused L1 chunks the chat agent's `search_docs` reranks, passed per call to `search_detailed`. Never fewer than the results asked for, never more than `DOCSERVER_RERANK_CANDIDATES`. MCP and `/api/search` pass nothing and rerank `DOCSERVER_RERANK_CANDIDATES` |
| `DOCSERVER_RERANK_MAX_TOKENS` | 256 | Tokens of each (query, chunk) pair the cross-encoder reads. Pairs are batched shortest first, each batch padded to its own longest pair, and the scores put back in candidate order |
| `DOCSERVER_QUERY_PAD_TOKENS` | 128 | Length the query pads to before it is embedded. Chunks still pad to 384 at ingestion. With the int8 model 128 and 384 give the same vector; below 128 it moves |
| `DOCSERVER_ORT_THREADS` | unset | ONNX Runtime intra-op threads for the server's two sessions; unset keeps ONNX Runtime's default |

Configuration constants (in `knowledge_base.py`):

| Constant | Default | Effect |
|---|---|---|
| `_RRF_CANDIDATE_K` | 100 | Top-K returned by each L1 leg |
| `_RRF_K` | 60 | RRF damping constant |
| `_BM25_TITLE_WEIGHT` | 2.0 | FTS5 title column weight in `bm25()` |
| `_BM25_CONTENT_WEIGHT` | 1.0 | FTS5 content column weight in `bm25()` |
| `_RERANK_BATCH_SIZE` (in `reranker.py`) | 8 | Cross-encoder pairs per ONNX call. Bigger batch = fewer calls, higher peak activation memory. 8 mirrors `_DEFAULT_EMBEDDING_BATCH_SIZE` and keeps transient RSS under the 1024 MB cgroup ceiling. |

**Memory:** the docserver container is capped at `mem_limit: 1024m`,
`mem_reservation: 320m` (see `docker-compose.yml`). Both ONNX models load
lazily on first search and stay resident: ~110 MB for mpnet, ~85 MB for
the cross-encoder. Steady state once both are loaded is ~445 MB, leaving
~580 MB headroom for transient activations and the ingestion subprocess.

Concurrency keeps that headroom predictable:

- Tool bodies and blocking REST routes run on worker threads
  (`asyncio.to_thread`), so a slow search never blocks the event loop or
  `/health`.
- `INFERENCE_SLOT` (`embedding.py`), a one-slot semaphore, lets one ONNX
  forward pass run at a time across both models. Concurrent searches queue,
  so their activation tensors never stack.
- `/api/search` runs a watcher task beside its search thread. It polls
  `request.is_disconnected()` about every 100 ms and sets the search's
  `abandoned` event when the client has gone; a search admitted by the public
  gate after that stops at once (stage `gate`). So an abandoned search gives
  up its place in the queues instead of holding the slot for work nobody
  reads.
- Each model has a load lock, so two first searches load it once.

> **Operational note:** production on `infra` runs from an Ansible-rendered
> compose at `/srv/infra/docker-compose.yml`, separate from this repo's
> `docker-compose.yml`. Memory-limit changes need to be applied in both
> places (the home-server template is the source for production). See
> `operations.md` → *Production deploy*.

The score field on returned dicts is the cross-encoder logit (higher = better).
If the reranker fails to load or score, `rerank_detailed()` logs the error and
returns the L1 RRF order with a failure flag, and the search lists `rerank` in
`degraded`. A failed query embedding (`embed_failed`) lists `embed`, a failed
Chroma lookup (`dense_search_failed`) lists `dense`, and a failed BM25 query
lists `bm25`; the other leg still runs. Search never 500s because one stage is
sick, but it says so: `search_docs` puts a `Note: search degraded — <stages>
failed` line first, `/api/search` sets `X-Search-Degraded`, and
`KnowledgeBase.search_health()` keeps counters and the last degraded search for
`/health`.

**Operational note:** the `chunks_fts` virtual table is backfilled from
existing chunk rows on first init after the schema lands on a populated
database. The backfill is idempotent and runs in a single
`INSERT INTO chunks_fts SELECT … FROM documents WHERE is_chunk = TRUE`.

## MCP Server

**Modules:** `src/docserver/server.py` (MCPServer wiring, REST routes, chat agent) and
`src/docserver/tools.py` (the tool logic)

Built with the mcp SDK's `MCPServer` (mcp 2.x), exposes seven tools over streamable HTTP at `/mcp`. The
transport is stateless (`stateless_http=True`): the server issues no
`mcp-session-id` and each POST stands alone. `build_app()` in `server.py` builds the one Starlette app that holds
`/mcp` and every REST route (`/health`, `/rescan`, `/api/*`), and `run_server()` serves it with uvicorn on
`DOCSERVER_HOST:DOCSERVER_PORT`. mcp enables DNS-rebinding protection only when that host is a loopback address
(`127.0.0.1`, `localhost`, `::1`), and then accepts only loopback `Host` headers; production binds `0.0.0.0`.
A caller mistake in a tool (unknown doc ID or source, bad argument) reaches the client as an error result with its
message; any other exception reaches it only as "Error executing tool <name>". The server `instructions` field
provides domain context (home server infrastructure, project types) so that MCP clients can determine when these
tools are relevant. It names no source, because every client gets it whatever its scope. `list_sources` names the
sources the caller may search:

| Tool               | Use Case                                                          |
|--------------------|-------------------------------------------------------------------|
| `search_docs`      | Natural language questions ("what ports does VM X use?")          |
| `query_docs`       | Structured filters (source, path, title, created/modified range, doc type), sorted by `order_by` |
| `get_document`     | Retrieve a document by ID, one page of text at a time             |
| `list_sources`     | Show all sources with file/chunk counts and last indexed time     |
| `ingestion_status` | Configured vs indexed sources, plus the running/last ingestion cycle |
| `reindex`          | Start an ingestion cycle in the background; returns at once       |
| `get_bookmarks`    | The user's bookmarked documents                                   |

Each tool has a title and MCP annotations: the six read tools are read-only and
closed-world; `reindex` is not read-only, not destructive, idempotent and
open-world (`_read_tool` / `_reindex_tool` in `server.py`).

Every MCP tool runs its body on a worker thread through `_run_tool`, which logs
one `mcp_tool_call` event per call. The chat agent calls the same `tools.run_*`
functions. Only the caps differ:

| Cap | `MCP_CAPS` | `CHAT_CAPS` |
|---|---|---|
| `search_docs` results (default / max) | 10 / 50 | 3 / 10 |
| Search result text | full chunk | 300-char snippet |
| `get_document` page (default / max chars) | 20 000 / 100 000 | 6 000 / 6 000 |
| `query_docs` rows (max) | 100 | 20, key fields only |

The chat agent pages through a long document with `offset` like any MCP client.

### Endpoints

No route sends CORS headers, and there are no OPTIONS handlers (an OPTIONS request gets 405). The webapp calls the API
server-side from its SvelteKit routes, so the browser never makes a cross-origin request.


Each endpoint below serves the caller's scope (*Access and scope*). In public scope, `operations.md` → *Public demo*
says what each one returns.

- `/mcp` — MCP protocol endpoint (streamable HTTP transport)
- `/api/session` (GET) — The caller's scope: `{"scope": "private"}` or `{"scope": "public"}`. The webapp reads it once
  per page load to hide write controls and show the demo banner.
- `/health` — Health check returning overall status (`healthy`/`degraded`/`error`), poll interval, total source/chunk counts, and per-source breakdown (source status [`healthy`/`warning`/`error`/`unknown`], file count, chunk count, last indexed time, last checked time, last error, consecutive failure count, and `repo_url`/`branch` — `repo_url` is the normalised `https://github.com/owner/repo` base when the source's configured path is a github URL, else `null`; the webapp uses these to render a "View on GitHub" link). Per-source status is persisted in a `source_status` SQLite table so it survives server restarts. The per-source counts come from one `GROUP BY source` over `documents` (read from the covering index `idx_documents_source_summary`), cached in the server process until the supervisor reports a successful ingestion cycle; a public `/health` filters the cached rows to its sources. Also returns `chroma_alive` / `chroma_error`, `last_ingestion` (diagnostic metrics from the most recent ingestion cycle: duration, RSS peak before/after, per-batch flush timing), `last_ingestion_failure` (exit code and reason, including a watchdog kill), `last_stats`, `ingestion_running`, `current_progress`, `search` (search counters and the last degraded search; a degraded search within 15 minutes, `_SEARCH_DEGRADED_WINDOW_S`, turns `healthy` into `degraded`), `chat_available` (`chat_model_valid` and a key is set), and `chat_model_valid` / `chat_model_error` fields populated by a startup probe against the Anthropic API — when `chat_model_valid` is `false`, the chat endpoints short-circuit with HTTP 503. A public-scope caller gets only `status`, `chat_available` and the public sources' `source`, `repo_url` and `branch`.
- `/rescan` (POST) — Start an ingestion cycle in the background and return at once. Optional `?source=name` and `?force=true`. Returns `{status: "started", force, sources}`, or 409 `{status: "already_running"}` when a cycle is in flight, or 403 in public scope. The outcome lands in `/health`.
- `/api/tree` (GET) — Legacy category-grouped document tree. Each source has `root_docs` (root-level files like README.md), `docs` (files in subdirectories), `journal` (files under journal/), `engineering_team` (files under .engineering-team/), `learning_journal` (files under learning/), `research` (files under research/), `skills` (files under skills/), `runbooks` (files under runbooks/), and `pdf` (any file ending in .pdf). Retained for backwards compatibility; the webapp's tree views consume the `/api/sources/tree` endpoints below.
- `/api/sources/tree` (GET) — Bulk file listing for every configured source. Returns `{"sources": [{"source": name, "files": [...]}, ...]}` with parent docs only (chunks excluded). Each file has the nine contract C2 fields: `doc_id`, `source`, `file_path`, `title`, `created_at`, `modified_at`, `size_bytes`, `type`, `line_count`. Iterates configured sources rather than only KB-populated ones, so newly-added sources appear in the webapp sidebar before their first scan completes. The webapp builds the nested folder tree client-side by splitting `file_path` on `/`.
- `/api/sources/{name}/tree` (GET) — Same shape but for one source: `{"source": name, "files": [...]}`. Returns 404 if `name` is not in `config.sources` (an unknown source name is strictly an error, not an empty list).
- `/api/documents/:doc_id` (GET) — The stored document row (`kb.get_document`), as is: no reassembly from chunks.
- `/api/files/:doc_id` (GET) — Raw file served from disk with correct MIME type and `Content-Disposition: inline`. Used by the UI to embed PDFs in an iframe. Includes path traversal protection.
- `/api/search?q=&source=&limit=&exclude_types=` (GET) — Hybrid search (BM25 + dense via RRF, then cross-encoder rerank), one row per parent document with the nine C1 keys. `limit` defaults to 20 and is clamped to 1..100 and to `DOCSERVER_RERANK_CANDIDATES` (40); a non-integer is a 400, and so is a missing `q`. Types to leave out come as `exclude_types` (comma-separated) and/or repeated `exclude_type`. When a stage failed the response carries `X-Search-Degraded: <stages>` (e.g. `rerank` or `dense,rerank`). A search whose client disconnects stops at its next check, runs no more model work and logs `search_abandoned` instead of `api_search`. See "Search Pipeline" above.
- `/api/chat` (POST) — Agentic chat with tool use and token-efficient prompt caching. Uses Claude Opus 4 (`claude-opus-4-7` by default, configurable via `DOCSERVER_CHAT_MODEL` env var). At server startup the configured model is probed against the Anthropic Models API; if the model does not resolve (404) or the key is refused (401/403), the endpoint short-circuits with HTTP 503 (`chat_model_valid` on `/health` reflects the same state). Other probe errors count as transient, and a bad key never stops the server from starting. Errors from the upstream API are mapped: `RateLimitError` → 429, `NotFoundError`/`BadRequestError` → 500 (server config error), `APIConnectionError`/`InternalServerError` → 502 (true gateway failure). The system prompt includes the current UTC date (computed at request time, not server startup) so the model has accurate temporal context for date-based queries. The agent has access to `search_docs`, `query_docs`, `get_document`, `list_sources`, and `get_bookmarks` tools and will proactively research across all indexed sources to answer questions. Accepts optional `doc_id` (current document), `page_context` (`{source?, category?}` for source/category pages), `conversation_id` (to continue a conversation), and `history` (message history). Returns `{reply, conversation_id}`. Conversations are persisted server-side in SQLite for review and resumption. In public scope the chat stores nothing, uses `DOCSERVER_PUBLIC_CHAT_MODEL` with at most 3 tool rounds, and is rate-limited (*Access and scope* → *Limits*). Token usage is optimized via: Anthropic prompt caching (static instructions and tool definitions cached across loop iterations — cached tokens don't count toward ITPM rate limits), compact inventory context (per-source category counts only, not per-document listings), tool result caps (`CHAT_CAPS`: search chunks capped at 300 chars, documents paged at 6000 chars via `offset`, query results return key fields only), and automatic compaction of older tool results in the agentic loop to prevent linear token accumulation.

  **At the round cap.** The loop allows `max_tool_iterations` tool rounds after the first model call: 10 in private scope (`CHAT_MAX_TOOL_ITERATIONS`) and 3 in public scope (`PUBLIC_CHAT_MAX_TOOL_ITERATIONS`). The model call that follows the last allowed round is the final call, and it carries `tool_choice={"type": "none"}`, so the model cannot call a tool. Its last user turn also ends with a text block after the tool results, `CHAT_FINAL_ANSWER_PROMPT`, which asks for the answer: with tool use off and a turn of tool results only, the model ended its turn with no text in production on 2026-12-16. `tools` stays in that request because the history holds `tool_use` blocks. No call is added: the loop still makes `max_tool_iterations + 1` model calls at most, and `/api/chat` and `/api/chat/stream` behave the same. The server logs `chat_round_cap` at INFO when it makes that call. Before 2026-12-16 the call after the last round could come back asking for another tool, and the reply was an empty string.
- `/api/chat/stream` (POST) — SSE streaming version of `/api/chat`. Same request body, but returns a `text/event-stream` response with real-time progress events during the agentic tool-use loop. Event types: `status` (thinking/iteration updates), `tool_call` (before tool execution, includes tool name and input), `tool_result` (after execution, includes human-readable summary), `reply` (final response with conversation_id), `error` (on failure). Uses `sse-starlette` with 15-second ping keep-alive. Anthropic API calls are wrapped in `asyncio.to_thread` to avoid blocking the event loop.
- `/api/conversations` (GET) — Private scope only, like every conversation and bookmark route (403 in public scope). List saved conversations (id, title, created\_at, updated\_at, message\_count, preview), most recent first.
- `/api/conversations/:id` (GET) — Load a specific conversation with full message history.
- `/api/conversations/:id` (DELETE) — Delete a conversation.
- `/api/bookmarks` (GET) — List bookmarked documents for a user (default: "default"). Returns enriched entries with document metadata (title, source, file_path, dates, size). Accepts optional `?user_id=` query param.
- `/api/bookmarks` (POST) — Add a bookmark. Body: `{doc_id, user_id?}`. Idempotent — re-adding keeps the original timestamp.
- `/api/bookmarks/check` (POST) — Bulk-check bookmark status. Body: `{doc_ids: [...], user_id?}`. Returns `{doc_id: boolean}` map.
- `/api/bookmarks/:doc_id` (DELETE) — Remove a bookmark. Accepts optional `?user_id=` query param.

### Logging

**Module:** `src/docserver/logging_config.py`

Structured JSON logging to stdout for Docker log collection. Each log line is a JSON object with `timestamp`, `level`, `logger`, `message`, and any extra structured fields (all extra fields are included automatically). Configurable via `DOCSERVER_LOG_FORMAT` (json/text) and `DOCSERVER_LOG_LEVEL`.

Logging covers every phase: config loading, KB initialization, ingestion cycle start/end, per-source sync/clone/file-enumeration/upsert/cleanup, embedding model status, search queries, and chat requests. Chat logging captures: request entry (user message preview, conversation ID, model, history length), per-tool-call timing and result size, token usage per API iteration, and request completion (total duration, tool call count, reply length). Credentials are redacted in all log output. Each log line includes an `event` field for easy filtering (e.g. `sync_start`, `ingestion_done`, `chat_request`, `chat_stream_complete`, `chat_tool_call`).

## Access and scope

**Modules:** `src/docserver/access.py` (identity and scope), `src/docserver/public_limits.py` (public chat and search
limits). Decision: [ADR 0005](adr/0005-access-model-and-public-scope.md). Settings, modes and the rollout:
`operations.md` → *Access*.

### Where scope is decided

`build_app()` wraps the whole Starlette app, `/mcp` and every REST route, in `AccessMiddleware`. Lifespan events
pass through untouched. For each HTTP request the middleware asks `AccessPolicy.resolve` for a `RequestAccess`: the
identity (`user_jwt`, `service_jwt`, `bearer`, `loopback`, `anonymous`, `invalid_jwt`, `invalid_bearer`, or
`unchecked` in `off` mode), the scope granted, the scope the identity alone would get, and the client IP. It logs one
`access_decision` line and stores the result twice:

- in `request.state.access`, which routes read with `access_from_request(request)`
- in a context variable, which tool bodies read with `current_access()` / `current_scope()`. `asyncio.to_thread`
  copies it into the worker thread. Outside a request these raise `RuntimeError`, so no code falls back to a scope.

`Scope` is frozen: `allowed_sources` (`None` means every source), `can_write`, `persist_chat` and a log `label`.
`Scope.private(label)` allows everything. `Scope.public(sources)` allows the sources marked `public: true`
(`public_source_names(config)`) and nothing else.

### Where scope is enforced

- **Reads.** Every `KnowledgeBase` read method takes `allowed_sources` as a required keyword with no default:
  both search legs (a Chroma `where` on `source` and `source IN (...)` on FTS5), `query_documents`, `get_document`,
  `get_full_document`, the trees and the source summaries. Filtering by the `source` column happens before fusion,
  so a public search still fills its candidate lists when private docs would rank first. A doc ID or source name
  outside the scope behaves as one that does not exist.
- **Writes and the owner's data.** `/rescan` checks `can_write`. Bookmarks, conversations, `ingestion_status` and
  `reindex` require private scope. Every refusal uses one message (`tools.public_refusal`): 403 over REST, an error
  result over MCP.
- **Chat.** The chat inventory cache is keyed by `allowed_sources`, so a public chat never sees the private
  inventory. Public chat drops the `get_bookmarks` tool and its instruction, and never touches `conversations.db`.
- **Health.** Public `/health` returns only the overall status, `chat_available` and the public sources' names and
  GitHub links.
- **Tests.** `tests/test_public_scope.py` seeds a public and a private source, enumerates the app's routes and the
  MCP tools, and calls each one anonymously. A new route or tool without a scope decision fails it.

### Limits

`public_limits.py` holds two in-process, in-memory limiters. The server is one process, so they need no shared store,
and a restart resets them.

- `PublicChatLimiter`: per client IP, `DOCSERVER_PUBLIC_CHAT_PER_HOUR` chats in any rolling hour, and
  `DOCSERVER_PUBLIC_CHAT_PER_DAY` across all visitors per UTC day. It tracks at most 10,000 visitors and drops expired
  ones. A refusal is a 429 with `Retry-After`.
- `SearchGate`: public searches run one at a time with two waiting, before they reach `INFERENCE_SLOT`. A waiting
  public search never holds the model slot, so a private search queues behind one public search at most.

The client IP is `X-Docs-Client-IP` only when `X-Docs-Proxy-Secret` matches `DOCSERVER_PROXY_SECRET`, else the
socket peer.

Search latency, and what each pipeline setting costs, is in [ADR 0004](adr/0004-hybrid-search-pipeline.md).

## Deployment

The docserver image (Python 3.13) runs all three layers, next to a Chroma sidecar container (ADR 0001). The ONNX embedding model files are pre-downloaded during the Docker build into `/app/models-cache`. On first startup, this is copied to `/data/models/all-mpnet-base-v2` (the persistent volume; the reranker goes from `/app/reranker-cache` to `/data/models/ms-marco-MiniLM-L6-v2`) so subsequent restarts load the model instantly without re-downloading.

Source paths in `sources.yaml` support `${VAR}` environment variable expansion for authenticating with private repositories (e.g. `https://${GITHUB_TOKEN}@github.com/...`).

Data persists in a named Docker volume mounted at `/data`. Local repos are mounted read-only into `/repos/`.

```yaml
# docker-compose.yml volumes
volumes:
  - docserver-data:/data                    # Persistent storage
  - ./config:/config:ro                     # sources.yaml, optional document-types.yml
  - /path/to/repo:/repos/repo-name:ro      # Local repos
```

The whole `config/` folder is mounted, not single files: a single-file bind mount of a missing
`document-types.yml` made Docker create a directory in its place.
