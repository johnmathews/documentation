# Documentation MCP Server

An MCP server that indexes documentation from git repositories and makes it searchable by AI agents. Designed to run as a
containerized service on a home server, providing documentation context to agents via the Model Context Protocol.

## Architecture

```
Git Repos (local/remote)
        |
        v
  [Ingestion Worker]    Subprocess spawned per cycle (every 30 min), parses markdown,
        |               chunks text, embeds; exits and releases RSS to the OS
        |
        v
  [Knowledge Base]      SQLite (WAL mode) for metadata
        |               ChromaDB sidecar (HTTP) for vector embeddings
        |
        v
  [MCP Server]          MCPServer, stateless streamable HTTP. Long-running,
        |               isolated from ingestion's memory + GIL pressure.
        |
        v
  AI Agent (nanoclaw)   Queries docs via MCP tools
```

### Docker Compose services

`docker compose up -d` brings up three containers:

| Service                | Image                                         | Purpose                                                                                     |
| ---------------------- | --------------------------------------------- | ------------------------------------------------------------------------------------------- |
| `chroma`               | `chromadb/chroma:1.5.8`                       | Owns `/chroma-data` exclusively. Serves vector queries on port 8000 over HTTP.              |
| `docserver`            | `ghcr.io/johnmathews/unified-documentation-server:latest` | The MCP server. Connects to `chroma` via `HttpClient`. Spawns the ingestion worker per tick. |
| `documentation-webapp` | `ghcr.io/johnmathews/unified-documentation-webapp:latest` | Optional web UI. Waits for `docserver` to become `healthy` before starting.                 |

The chroma sidecar is required, not optional: `chromadb >= 1.5.x` corrupts its store when two `PersistentClient`
instances open the same on-disk path, so the long-running server and the per-cycle ingestion worker need a single
process owning the database. The HTTP server fills that role.

## MCP Tools

The server exposes seven tools at `/mcp` over streamable HTTP. The transport is **stateless**: the server issues no
`mcp-session-id`, and each POST stands alone, so a client needs no session handling and a restart drops nothing.
Chat and MCP share one implementation of each tool (`src/docserver/tools.py`); they differ only in how much each may
return (`MCP_CAPS` here, the smaller `CHAT_CAPS` for the chat agent).

Each tool carries a title and MCP annotations. The six read tools are `readOnlyHint=true`, `openWorldHint=false`.
`reindex` is `readOnlyHint=false`, `destructiveHint=false`, `idempotentHint=true`, `openWorldHint=true`: it changes
the index from the sources' git remotes and is safe to repeat.

### `search_docs` -- Hybrid search with reranking

Find documentation relevant to a natural language question. Two-stage hybrid
pipeline: BM25 (SQLite FTS5) + dense vector (ChromaDB) candidates fused with
Reciprocal Rank Fusion, then reranked by a cross-encoder for final ordering.
Returns the best chunk per parent document.

| Parameter       | Type  | Default | Description                                                                    |
| --------------- | ----- | ------- | ------------------------------------------------------------------------------ |
| `query`         | `str` | --      | Natural language search query (required).                                      |
| `num_results`   | `int` | `10`    | Maximum number of results, clamped to 1--50 and to `DOCSERVER_RERANK_CANDIDATES` (default 40). |
| `source`        | `str` | `""`    | Optional source name to restrict results to one repo.                          |
| `exclude_types` | `str` | `""`    | Comma-separated doc types to leave out, e.g. `journal,not-docs`. Known types: `documentation`, `journal`, `prompt`, `not-docs`. |

Each result is one block, separated by a blank line:

```
[1] Title — source:path/to/file.md § Section > Subsection
doc_id: source:path/to/file.md | chunk: source:path/to/file.md#chunk3 | score: 7.12
The chunk's full text...
```

`doc_id` is the parent document, ready for `get_document`. `score` is the reranker's logit (higher is better). With no
match the tool returns `No matching documents found.`

When a pipeline stage failed, the first line says so, for example
`Note: search degraded — rerank failed; these results come from the stages that worked.` The stages are `embed`,
`dense`, `bm25` and `rerank`. `/health` → `search` records the same failure.

### `query_docs` -- Structured metadata query

Query parent-document metadata by source, path, title, date range or type. Useful for questions like "list all docs in
source Y" or "what changed after date Z". Returns a JSON list.

| Parameter            | Type  | Default     | Description                                                      |
| -------------------- | ----- | ----------- | ---------------------------------------------------------------- |
| `source`             | `str` | `""`        | Filter by source name.                                           |
| `file_path_contains` | `str` | `""`        | Text the file path contains: literal (`_` and `%` are not wildcards), ASCII case-insensitive. |
| `title_contains`     | `str` | `""`        | Text the title contains, matched the same way.                   |
| `created_after`      | `str` | `""`        | ISO 8601 date or timestamp, e.g. `"2024-01-01"`.                 |
| `created_before`     | `str` | `""`        | ISO 8601 date or timestamp.                                      |
| `modified_after`     | `str` | `""`        | ISO 8601 date or timestamp.                                      |
| `modified_before`    | `str` | `""`        | ISO 8601 date or timestamp.                                      |
| `order_by`           | `str` | `"indexed"` | `indexed`, `modified` or `created` (newest first), or `path` (A-Z). |
| `limit`              | `int` | `20`        | Maximum number of results, clamped to 1--100.                    |
| `exclude_types`      | `str` | `""`        | Comma-separated doc types to leave out.                          |

Dates must be extended ISO 8601: `YYYY-MM-DD`, optionally followed by `THH:MM`, seconds, fractions and `Z` or
`±HH:MM`. Anything else is an error, including `"yesterday"`, the basic form (`20261201`), week dates (`2026-W49`) and
a space instead of `T`; so is an unknown `order_by`. Every stored timestamp is UTC (`+00:00`); a bound with an offset
or `Z` is converted to UTC first, and a bare date or naive time is read as UTC. Date bounds then compare as strings with
the stored timestamps. A
bare date includes its whole day in `*_after` and excludes it in `*_before`, so `created_after="2026-12-01",
created_before="2026-12-08"` is that week. A full timestamp bound is inclusive.
`created_at` comes from git history (the author date, stored in UTC); `modified_at` is the file's mtime in the server's
clone, so it moves when a pull rewrites the file, not only when someone edits it.

### `get_document` -- Retrieve by ID, one page at a time

Retrieve a document or chunk by its ID: `source_name:relative/path` for a parent document, or
`source_name:relative/path#chunkN` for a chunk. Search results give both.

| Parameter   | Type  | Default | Description                                         |
| ----------- | ----- | ------- | --------------------------------------------------- |
| `doc_id`    | `str` | --      | The document ID to retrieve (required).             |
| `offset`    | `int` | `0`     | Character offset to start the page at.              |
| `max_chars` | `int` | `20000` | Characters per page, clamped to 1--100000.          |

Returns JSON: the document's metadata plus `total_chars`, `offset`, `returned_chars`, `next_offset` and `content`.
When `next_offset` is not null, a `note` says the page is truncated; call again with `offset=next_offset` for the next
page. A parent whose stored row has no text is rebuilt from its chunks; a PDF has no chunks, so its `content` is empty. An unknown ID is an error result.

### `list_sources` -- List sources and counts

List the indexed sources with file counts, chunk counts and last indexed time, as JSON. Takes no parameters.

### `ingestion_status` -- Indexing state

Report which configured sources are indexed (`configured_sources`, `indexed_sources`, `missing_sources`,
`fully_indexed`, totals) and the state of the ingestion cycle: `ingestion_running`, `current_progress`,
`last_ingestion` and `last_ingestion_failure`. Takes no parameters. Poll it after `reindex`.

### `reindex` -- Start a re-index

Start an ingestion cycle in the background and return at once.

| Parameter | Type   | Default | Description                                                        |
| --------- | ------ | ------- | ------------------------------------------------------------------ |
| `source`  | `str`  | `""`    | Source to re-index. Empty means all sources. An unknown name is an error. |
| `force`   | `bool` | `false` | Re-embed every file, even unchanged ones.                          |

Returns `{"status": "started", "force": ..., "sources": ...}`, or `{"status": "already_running"}` when a cycle is
already in flight. A cycle takes minutes: poll `ingestion_status` for its progress and outcome.

### `get_bookmarks` -- Bookmarked documents

Return the user's bookmarked documents with title, source and path, as JSON.

| Parameter | Type  | Default     | Description |
| --------- | ----- | ----------- | ----------- |
| `user_id` | `str` | `"default"` | User ID.    |

## Health Endpoint

`GET /health` returns the current status of the knowledge base, the most recent ingestion cycle, and the chat model
configuration.

**200 OK** — server is reachable. The body is a structured snapshot:

```json
{
  "status": "healthy",
  "total_sources": 3,
  "total_chunks": 542,
  "poll_interval_seconds": 1800,
  "sources": [ /* per-source health */ ],
  "last_ingestion": {
    "completed_at": "2026-04-29T17:25:00+00:00",
    "duration_s": 4.2,
    "rss_at_end_mb": 240.0,
    "flush_count": 3
  },
  "last_ingestion_failure": null,
  "chroma_alive": true,
  "chat_model_valid": true,
  "chat_model_error": null,
  "chat_available": true,
  "search": {"searches": 412, "degraded_searches": 1, "last_search_degraded": false /* ... */ }
}
```

Notable fields:

- `last_ingestion` — duration and peak-RSS metrics from the most recent worker cycle. Populated only after the first
  cycle has run; null on a freshly started container.
- `last_ingestion_failure` — set when the most recent worker subprocess exited non-zero, did not emit a metrics line,
  or was killed by the watchdog for running past `DOCSERVER_INGEST_TIMEOUT` or printing nothing for
  `DOCSERVER_INGEST_STALL_TIMEOUT`. Its `reason` names which.
- `ingestion_running` / `current_progress` — whether a cycle is in flight, and how far it has got.
- `chat_model_valid` / `chat_model_error` — set by a startup probe that calls `models.retrieve(DOCSERVER_CHAT_MODEL)`
  on the Anthropic API. An unknown model (404) or a refused key (401/403) sets it false, and `/api/chat` and
  `/api/chat/stream` then answer HTTP 503 instead of failing at the API call. Other API errors count as transient.
  The server starts either way.
- `chat_available` — `chat_model_valid` and a key is set; the webapp hides chat when it is false.
- `chroma_alive` — whether a live ping to the Chroma sidecar succeeded.
- `search` — search counters and the last degraded search (its time, failed stages and errors). A degraded search in
  the last 15 minutes turns a `healthy` status into `degraded`.

**503 Service Unavailable** — knowledge base is unreachable or errored:

```json
{"status": "error"}
```

This endpoint is used by the Docker health check configured in `docker-compose.yml` and by the webapp's
`depends_on: condition: service_healthy` gate. `docs/operations.md` → *Health Endpoint* lists every field.

## Access and the session endpoint

Every request, REST and `/mcp` alike, gets a scope from the first identity that checks out: a Cloudflare Access JWT
in `Cf-Access-Jwt-Assertion` (RS256, exact `iss`, an allowed `aud`; a user's or a service token's), then an
`Authorization: Bearer` token listed in `DOCSERVER_SERVICE_TOKENS`, then a loopback peer (`docker exec ... curl
localhost` inside the container). Any of these is **private**; anything else is **public** (anonymous).
`DOCSERVER_ACCESS_MODE` decides what that means (see the table below); each request logs one `access_decision`
event with a label (`user`, `service`, the token's name, `loopback`, `anonymous`), never a token or an email.

The loopback rule trusts the socket peer only (uvicorn runs with `proxy_headers=False`). Behind the webapp or
cloudflared the peer is another container or host, so it is never loopback in production. In local dev everything is
loopback, which is fine because local dev runs with `DOCSERVER_ACCESS_MODE=off`.

`GET /api/session` returns `{"scope": "private"}` or `{"scope": "public"}` for the caller.

Public scope is the public demo. It sees only the sources marked `public: true` in `sources.yaml`, and a private
source or doc ID gets the same 404 as a missing one. It cannot rescan, reindex, or read or write bookmarks and stored
conversations (403, or an error result over MCP). Its chat stores nothing and is rate-limited. The details, the
rollout order and the rollback (`DOCSERVER_ACCESS_MODE=log`) are in `docs/operations.md` → *Access*, and the reasons
in [ADR 0005](docs/adr/0005-access-model-and-public-scope.md).

## Quick Start

Run these from `server/` in [`johnmathews/documentation`](https://github.com/johnmathews/documentation).

### 1. Configure sources

```bash
cp config/sources.example.yaml config/sources.yaml
# Edit config/sources.yaml to add your documentation repos

# Optional: doc-type classifier rules. Without this file every doc is
# classified by the built-in defaults.
cp config/document-types.example.yml config/document-types.yml
```

If `config/document-types.yml` is an empty directory (left by Docker under the old single-file mount), remove it with
`rmdir config/document-types.yml` first. Until then the server logs `doc_types_config_is_directory` and uses the
defaults. A `document-types.yaml` works too: when the `.yml` file is missing the server uses its `.yaml` sibling.

### 2. Set secrets

The chat agent calls the Anthropic API. Either export `ANTHROPIC_API_KEY` in your shell before running compose, or
write it into a local `.env` file (Docker Compose auto-loads `.env` from the project root):

```bash
echo "ANTHROPIC_API_KEY=sk-ant-..." >> .env
```

If you do not need chat, leave `ANTHROPIC_API_KEY` empty or set any placeholder. Search, the web UI and the MCP tools
work without a real key. The server always starts: with no key the chat endpoints answer 503 "ANTHROPIC_API_KEY not
configured on server", and with a key the API refuses (401/403) the startup probe turns chat off and `/health` reports
`chat_available: false`.

### 3. Run with Docker Compose

`docker-compose.yml` is the canonical deploy file and it works out of the box: it brings up the three services with
named volumes only, no host-specific bind mounts. If you want to index a directory that lives on the host filesystem,
uncomment the example bind-mount stanza in the `docserver` service's `volumes:` block and add a matching `sources:`
entry in `config/sources.yaml` whose `path:` points at the container-side mount.

```bash
docker compose up -d
```

This brings up three containers — `chroma`, `docserver`, and `documentation-webapp` — and two named volumes
(`chroma-data`, `docserver-data`). The webapp waits for the docserver's `/health` to be green before starting; the
docserver waits for the chroma sidecar to be reachable. Chroma has no auth, so it sits only on the internal `chroma`
network, which only the docserver joins.

Host ports (per `docker-compose.yml`):

| Service                | Host | Container | Notes                            |
| ---------------------- | ---- | --------- | -------------------------------- |
| `docserver`            | 8085 | 8080      | MCP and REST endpoints           |
| `documentation-webapp` | 3002 | 3000      | Browser UI                       |
| `chroma`               | —    | 8000      | Internal `chroma` network only   |

### 4. Connect from an MCP client

Add to your MCP client configuration (e.g., `.mcp.json`):

```json
{
 "mcpServers": {
  "documentation": {
   "url": "http://localhost:8085/mcp"
  }
 }
}
```

This is the local compose stack, which runs with `DOCSERVER_ACCESS_MODE=off`, so the client sees every source. Against
a server in `enforce`, a client needs a credential (`docs/operations.md` → *Access*) or it gets public scope.

### Updating to a new release

CI overwrites each image's `latest` tag on every push to `main` that changes that part's code, and adds a `sha-*`
tag for rollback. To pull a fresh build:

```bash
docker compose pull              # pulls all 3 images
docker compose up -d             # recreates containers using the new images
```

The persistent volumes (`docserver-data`, `chroma-data`) are preserved across this — no re-ingestion is needed unless
the sidecar's storage format has changed in a major Chroma upgrade. Roll back with `docker compose pull --policy never`
plus an explicit older tag if a release is broken. Production on the infra VM deploys each green build through
What's Up Docker (home-server PR #601, live since 2026-12-11): see `docs/operations.md` → *Production
deploy*.

### Persistent volumes

| Volume           | Mounted at         | What it holds                                             |
| ---------------- | ------------------ | --------------------------------------------------------- |
| `docserver-data` | `/data` in docserver | SQLite (`documents.db`), git clones (`/data/clones/`), cached ONNX models (`/data/models/`) |
| `chroma-data`    | `/chroma-data` in chroma | ChromaDB vector store (chunks + embeddings)         |

The `config/` folder is bind-mounted read-only at `/config` in the docserver container — edit `sources.yaml` on the
host and run `docker compose restart docserver` to pick up changes (see `docs/operations.md` § Configuration Changes).

## Configuration

### sources.yaml

```yaml
sources:
 - name: "my-docs"
   path: "/repos/my-docs" # Local path (mount in docker-compose)
   branch: "main"
   patterns:
    - "**/*.md"

 - name: "remote-docs"
   path: "https://github.com/user/repo.git"
   branch: "main"

poll_interval: 1800 # Seconds between index cycles (default: 1800 = 30 min)
data_dir: "/data" # Persistent storage path
```

### Environment Variables

| Variable                          | Default                | Description                                                                                        |
| --------------------------------- | ---------------------- | -------------------------------------------------------------------------------------------------- |
| `DOCSERVER_CONFIG`                | `/config/sources.yaml` | Path to config file                                                                                |
| `DOCSERVER_DATA_DIR`              | `/data`                | Persistent storage directory                                                                       |
| `DOCSERVER_POLL_INTERVAL`         | `1800`                 | Seconds between ingestion cycles (default 30 min). A remote source skips its file walk when its HEAD is the last fully indexed commit. `0` disables polling. |
| `DOCSERVER_HOST`                  | `0.0.0.0`              | Server bind address                                                                                |
| `DOCSERVER_PORT`                  | `8080`                 | Server port                                                                                        |
| `DOCSERVER_LOG_FORMAT`            | `json`                 | Log format (`json` or `text`)                                                                      |
| `DOCSERVER_LOG_LEVEL`             | `INFO`                 | Log level                                                                                          |
| `DOCSERVER_CHAT_MODEL`            | `claude-opus-4-7`      | Anthropic model ID for the chat agent. Use a version-aliased ID; Anthropic does not publish a `-latest` alias for Opus 4. |
| `DOCSERVER_CHROMA_HOST`           | unset (compose: `chroma`) | Hostname of the Chroma sidecar. **Required in production**; tests fall back to `PersistentClient` when unset. |
| `DOCSERVER_CHROMA_PORT`           | `8000`                 | Port the Chroma sidecar listens on.                                                                |
| `DOCSERVER_INGEST_NICE`           | `10` (set by supervisor) | Nice offset applied to each ingestion worker subprocess. Lower priority than the docserver process. |
| `DOCSERVER_EMBEDDING_BATCH_SIZE`  | `8`                    | Chunks per ONNX inference call. Per-call activation memory scales with this — larger batches peak higher. Raise to 16/32 on hosts with more headroom. |
| `DOCSERVER_RERANK_CANDIDATES`     | `40`                   | Chunks the cross-encoder reranks per search (the top of the RRF list). Fewer is faster but drops good matches that L1 ranked low; it also caps `search_docs` `num_results` and `/api/search` `limit`. `50` restores the pre-2026-12-11 behaviour. YAML `rerank_candidates`. |
| `DOCSERVER_CHAT_RERANK_CANDIDATES` | `30`                   | Chunks the cross-encoder reranks for the chat agent's own searches. Never fewer than the results asked for, never more than `DOCSERVER_RERANK_CANDIDATES`; MCP and `/api/search` keep that. `40` restores the old behaviour. YAML `chat_rerank_candidates`. |
| `DOCSERVER_RERANK_MAX_TOKENS`     | `256`                  | Tokens per (query, chunk) pair the cross-encoder reads; longer chunks are cut. 1 to 512. `512` restores the old behaviour. YAML `rerank_max_tokens`. |
| `DOCSERVER_QUERY_PAD_TOKENS`      | `128`                  | Length a search query is padded to before it is embedded. 1 to 384. Below 128 the int8 model returns a slightly different vector (ADR 0004); `384` restores the old behaviour. Chunk embedding at ingestion is unchanged (384). YAML `query_pad_tokens`. |
| `DOCSERVER_ORT_THREADS`           | unset                  | ONNX Runtime intra-op threads for the server's query embedder and reranker. Unset keeps ONNX Runtime's default (one per physical core). The ingestion worker ignores it. YAML `ort_threads`. |
| `DOCSERVER_INGEST_ON_START`       | `true`                 | Run a cycle at startup. `0` skips it.                                                                |
| `DOCSERVER_INGEST_TIMEOUT`        | `3600`                 | Total seconds one ingestion worker may run before it is killed. `0` disables.                        |
| `DOCSERVER_INGEST_STALL_TIMEOUT`  | `300`                  | Seconds a worker may print nothing (outside its git sync) before it is killed. `0` disables.         |
| `DOCSERVER_DOCUMENT_TYPES_CONFIG` | `/config/document-types.yml` | Doc-type classifier rules. Optional; without the file built-in rules apply (journal/, prompts/, lock files) and the rest is `documentation`. |
| `DOCSERVER_MAX_CONVERSATIONS`     | `1000`                 | Chat conversations kept; older ones are pruned.                                                    |
| `DOCSERVER_MODEL_DIR`             | `/data/models/all-mpnet-base-v2` | Embedding model directory.                                                               |
| `DOCSERVER_RERANKER_MODEL_DIR`    | `/data/models/ms-marco-MiniLM-L6-v2` | Reranker model directory.                                                            |
| `DOCSERVER_ACCESS_MODE`           | `enforce`              | `off` (everyone private; local dev), `log` (verify and log each request's would-be scope, grant private), or `enforce` (a request without a valid identity gets the read-only public scope). `log` and `enforce` refuse to start without the two settings below. YAML `access_mode`. |
| `DOCSERVER_ACCESS_TEAM_DOMAIN`    | unset                  | Cloudflare Access team domain, e.g. `myteam.cloudflareaccess.com` (bare host). Keys come from `https://<domain>/cdn-cgi/access/certs`. YAML `access_team_domain`. |
| `DOCSERVER_ACCESS_AUDS`           | unset                  | Comma-separated Access application AUD tags a `Cf-Access-Jwt-Assertion` may carry. YAML `access_auds` (a list). |
| `DOCSERVER_SERVICE_TOKENS`        | unset                  | LAN callers' bearer tokens, `name:sha256hex,...` (SHA-256 of the token, 64 hex characters). `Authorization: Bearer <token>` with a match is private, logged as `name`. YAML `service_tokens` (a name → hash map). |
| `DOCSERVER_PROXY_SECRET`          | unset                  | Shared secret with the webapp. Only a request whose `X-Docs-Proxy-Secret` matches has its `X-Docs-Client-IP` trusted as the client IP (for rate limits); otherwise the socket peer is used. YAML `proxy_secret`. |
| `DOCSERVER_PUBLIC_CHAT_PER_HOUR`  | `10`                   | Public-scope chats one visitor (client IP) may send in any rolling hour; more get 429. In memory, reset on restart. Private chat is never limited. YAML `public_chat_per_hour`. |
| `DOCSERVER_PUBLIC_CHAT_PER_DAY`   | `200`                  | Public-scope chats all visitors together may send per UTC day; more get 429 until midnight UTC. YAML `public_chat_per_day`. |
| `DOCSERVER_PUBLIC_CHAT_MODEL`     | `claude-haiku-5-5`     | Anthropic model ID for public-scope chat (at most 3 tool rounds, 2,000-character messages, sent with `x-llm-user: demo`). Private chat uses `DOCSERVER_CHAT_MODEL`. YAML `public_chat_model`. |

See `docs/operations.md` for the full table, and *Ingestion limits* there for how the two timeouts behave.

## Development

```bash
uv sync --group dev
uv run pytest tests/ -v                                   # coverage is opt-in: add --cov
uv run ruff check src tests && uv run ruff format --check src tests
```

## How It Works

1. **Ingestion runs as a separate process.** An `IngesterSupervisor` in the docserver process owns an APScheduler timer.
   On each tick (and on every `POST /rescan`), it spawns `python -m docserver.ingestion_worker` as a subprocess. The
   worker loads the embedding model, runs one cycle, and exits — its peak RSS is fully released to the OS, so the
   long-running docserver process stays at its small steady-state working set even when a cycle peaks high. If the
   worker OOMs or crashes, the docserver keeps serving requests. A watchdog kills a worker that runs too long or goes
   silent, and the next cycle resumes where the last one stopped.

2. **Sync.** For remote repos, the worker clones on first run, then fetches and hard-resets to the remote branch.
   Local sources (mounted as volumes) are read as plain directories: no git command ever runs on them.

3. **Parsing.** Markdown files are parsed to extract titles (first `#` heading), creation dates (from git history), and
   modification times. Documents are split into ~400-character chunks at section and paragraph boundaries, with each
   chunk prefixed by its heading hierarchy (e.g. `[Setup > Ports]`) and ~100 chars of overlap between chunks. Lists and
   code fences are kept intact.

4. **Storage.** Parent document metadata goes into SQLite (in WAL mode so the docserver can read while the worker
   writes). Each chunk lands in three places: the SQLite `documents` table (raw content + metadata), the
   `chunks_fts` FTS5 virtual table (BM25 inverted index over content + title), and the ChromaDB sidecar (dense
   embeddings). Only pre-computed vectors cross the wire to Chroma, so the sidecar stays small (~256 MB).

5. **Search.** Two-stage hybrid pipeline. **L1**: SQLite FTS5 BM25 and ChromaDB cosine each return their top-100
   candidates; results are merged with Reciprocal Rank Fusion (k=60) and the top 40 chunks
   (`DOCSERVER_RERANK_CANDIDATES`) pass to L2, or 30 for the chat agent's own searches
   (`DOCSERVER_CHAT_RERANK_CANDIDATES`). **L2**: a cross-encoder (`ms-marco-MiniLM-L6-v2`, ONNX int8) reranks
   the candidates with full query–passage attention, each pair cut to 256 tokens and batched in order of length,
   then dedup-to-parent picks the best chunk per parent. The query is padded to 128 tokens before it is embedded. Both models are pre-baked into the Docker image so cold
   start avoids any network download.

6. **Serving.** The MCP server (the mcp SDK's `MCPServer`, served by uvicorn) exposes seven tools over stateless streamable HTTP. Agents can search
   hybrid-style, query by metadata, or retrieve specific documents a page at a time. A `/health` endpoint returns indexing status (including the most recent
   worker cycle's RSS / duration) for container orchestration and operator visibility.
