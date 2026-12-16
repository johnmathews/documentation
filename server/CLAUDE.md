# Unified Documentation Server

This is the `server/` part of the `johnmathews/documentation` monorepo. Read the root `../CLAUDE.md` first: it covers
how the server and webapp connect, the three databases, and how changes ship.

## Project Structure

- `src/docserver/` - Main package
  - `config.py` - YAML + env var configuration
  - `ingestion.py` - Git repo syncing, markdown parsing, chunking, the resume marker
  - `ingestion_supervisor.py` - Spawns one worker subprocess per cycle; scheduler, watchdog (total + stall timeouts)
  - `ingestion_worker.py` - The subprocess entry point: runs one `Ingester` cycle and exits
  - `knowledge_base.py` - SQLite (incl. FTS5) + ChromaDB storage and hybrid search
  - `embedding.py` - ONNX bi-encoder (all-mpnet-base-v2): embeds chunks at ingestion and the query for the dense leg of L1; owns `INFERENCE_SLOT`
  - `reranker.py` - ONNX cross-encoder for L2 reranking
  - `tools.py` - The tool logic, shared by MCP and the chat agent; `MCP_CAPS` / `CHAT_CAPS` set what each may return
  - `server.py` - MCPServer wiring of the seven tools, REST routes, agentic chat endpoint; `build_app()` returns the one ASGI app (`/mcp` + REST) that `run_server()` serves with uvicorn
  - `conversations.py` - Server-side conversation persistence (SQLite)
  - `bookmarks.py` - Document bookmarks/favourites persistence (SQLite)
  - `logging_config.py` - Structured JSON logging for Docker
  - `__main__.py` - Entry point
- `tests/` - pytest test suite
- `config/` - Configuration, mounted as a folder at `/config` in Docker: `sources.yaml` (from `sources.example.yaml`), optional `document-types.yml` (from `document-types.example.yml`)
- `docs/` - Project documentation. Decisions: read `docs/adr/in-force.md` first, then the ADRs it names
- `journal/` - Development journal

## Key Commands

- `uv sync --group dev` - Install dependencies
- `uv run pytest tests/ -v` - Run tests (coverage is opt-in: add `--cov --cov-report=term-missing`, as CI does). A
  leaked SQLite connection fails the suite (`filterwarnings` in `pyproject.toml`): open connections only through the
  `_connect()` context managers in `knowledge_base.py`, `conversations.py` and `bookmarks.py`, and in tests use
  `with closing(sqlite3.connect(p)) as conn, conn:`
- `uv run ruff check src tests && uv run ruff format --check src tests` - Lint and format, as CI
- `git config blame.ignoreRevsFile .git-blame-ignore-revs` - Once per clone, so blame skips the ruff-format baseline
- `DOCSERVER_ACCESS_MODE=off uv run python -m docserver` - Run server locally (without an access mode the server
  defaults to `enforce`, which refuses to start with no Cloudflare team domain and AUD; fast path: root `CLAUDE.md`)
- `docker compose up -d` - Run containerized

## Backend must run whenever a frontend does

If you start a local webapp instance — for Playwright, UI change checks, screenshots, or manual verification — you **must** also start this backend (`DOCSERVER_ACCESS_MODE=off uv run python -m docserver`, or the fast path in the root `CLAUDE.md`, or `docker compose up -d` for the full stack). The webapp has no mock data layer and proxies every route to the docserver; without it the UI shows empty / error states that don't reflect real behaviour.

## Architecture Decisions

- **uv** for dependency and environment management
- **Hybrid search pipeline (L1 + L2)**:
  - L1 retrieval: SQLite FTS5 BM25 (over chunk content + title, title-weighted 2x;
    the query becomes quoted tokens joined by OR, stop-words dropped)
    + ChromaDB cosine (all-mpnet-base-v2, 768 dims), fused with Reciprocal Rank
    Fusion (k=60). Top 40 chunks (`DOCSERVER_RERANK_CANDIDATES`) pass to L2, 30
    for the chat agent's own searches (`DOCSERVER_CHAT_RERANK_CANDIDATES`); the
    query pads to 128 tokens, pairs are cut to 256 and batched by length (ADR 0004
    note of 2026-12-11). A failed stage is reported in
    `SearchOutcome.degraded`, not raised.
  - L2 reranking: cross-encoder/ms-marco-MiniLM-L6-v2 (ONNX int8, ~23MB on disk,
    ~85MB resident). Reorders L1 candidates with full query–passage attention,
    then dedup-to-parent picks the best chunk per parent.
  - Both models lazy-loaded on first search; pre-baked into the Docker image so
    production never downloads on cold start.
  - The legacy synthetic-0.5 title-keyword fallback was deleted — FTS5 with the
    title column subsumes it without the score-scale hack. Score field
    semantics are "higher = better" (was: lower=better cosine distance).
- **SQLite** for structured metadata queries (dates, paths, sources)
- Documents are chunked at ~400 chars on section/paragraph boundaries with 100-char overlap; parent doc metadata stored separately for structured queries
- Doc IDs follow pattern: `{source}:{path}` (parent) and `{source}:{path}#chunk{N}` (chunks)
- Chunks go into ChromaDB (vectors), the FTS5 `chunks_fts` virtual table (BM25), and the SQLite `documents` table (raw content). Parent docs live only in `documents`.
- Ingestion runs in a subprocess per cycle (ADR 0002): `IngesterSupervisor` owns the APScheduler timer and spawns `ingestion_worker`. Default: a cycle on startup then every `DOCSERVER_POLL_INTERVAL`s. A watchdog kills a worker past `DOCSERVER_INGEST_TIMEOUT` (3600 s) or silent for `DOCSERVER_INGEST_STALL_TIMEOUT` (300 s); a killed cycle resumes next time via the clone's indexed-head marker. `reindex` and `/rescan` start a cycle and return at once. For fast local dev, `DOCSERVER_POLL_INTERVAL=0` + `DOCSERVER_INGEST_ON_START=0` makes the supervisor serve the persisted corpus and never auto-ingest (`/rescan` still works); see `docs/operations.md` → *Fast local development*
- MCP transport: stateless streamable HTTP on port 8080 (no `mcp-session-id`; each POST stands alone)
- Tool bodies and blocking routes run on worker threads; `INFERENCE_SLOT` allows one ONNX forward pass at a time across both models
- Chat agent uses Claude API tool-use loop (not single-shot RAG) with search_docs, query_docs, get_document, list_sources, get_bookmarks. Chat and MCP share `tools.py`; only the caps differ
- `tests/test_web_contract.py` reads `webapp/src/lib/api.ts` and checks the hand-written TS types against real server responses (field names, not types). `server.yml` runs when `api.ts` changes
- Chat conversations persisted in `conversations.db` (separate from documents.db) for review and resumption
- Bookmarks persisted in `bookmarks.db` with user_id column for future multi-user support
