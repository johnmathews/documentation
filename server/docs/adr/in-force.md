# Decisions in force

> Purpose
>
> What the server's ADRs decide today, by topic. Read this first, then open only the ADRs it names. The ADRs win on
> why, and `architecture.md` and `operations.md` win on what the system does now; where this digest disagrees with
> either, fix the digest.

## 1. Storage

- ChromaDB runs as a sidecar container that owns `/chroma-data`. The docserver and the ingestion worker are HTTP
  clients (`DOCSERVER_CHROMA_HOST`). Tests fall back to an in-process `PersistentClient`. (0001)

- **In force:** 0001

## 2. Ingestion

- Each cycle runs in a fresh `python -m docserver.ingestion_worker` subprocess spawned by `IngesterSupervisor`, so the
  worker's peak memory returns to the OS when it exits. At most one cycle runs at a time. (0002)
- A watchdog kills a worker that runs too long. The limit is configurable, as 0002 says: `DOCSERVER_INGEST_TIMEOUT`
  (default 3600 s since 2026-12-10, 600 s before) plus a stall limit, `DOCSERVER_INGEST_STALL_TIMEOUT` (default
  300 s), both in `operations.md` → *Ingestion limits*. (0002)
- The worker runs at `nice +10` (`DOCSERVER_INGEST_NICE`); memory is bounded by the container's cgroup `mem_limit`,
  not by an rlimit. (0002)

- **In force:** 0002

## 3. Chat

- At startup the server probes the configured chat model with `models.retrieve`. A rejected model marks chat
  unavailable (`chat_model_valid=false` in `/health`, 503 from the chat endpoints) and the server keeps serving search
  and documents. No key skips the probe. (0003)
- A refused key (401/403) turns chat off the same way, and other API errors count as transient; the server starts
  either way. (Extends 0003 as of 2026-12-10, W9; no ADR of its own.)
- Anthropic errors map to HTTP: `RateLimitError` → 429, `NotFoundError`/`BadRequestError` → 500,
  `APIConnectionError`/`InternalServerError` → 502. (0003)

- **In force:** 0003

## 4. Search

- Search is two stages. L1: SQLite FTS5 BM25 (title weighted 2×) and ChromaDB cosine each return 100 chunks, fused
  with RRF (k=60) into 40 (`DOCSERVER_RERANK_CANDIDATES`; 50 before 2026-12-11). L2: the `ms-marco-MiniLM-L6-v2`
  cross-encoder reranks them, and results are deduplicated to the best chunk per parent. (0004)
- Rerank is the cost of search, not 80–150 ms as 0004 first said: 6.1 s of a 6.9 s production p50 before 2026-12-11.
  Pairs are cut to 256 tokens and batched by length, and the query pads to 128 tokens; every setting restores the old
  value by env var. (0004, note of 2026-12-11)
- The chat's own searches rerank 30 candidates (`DOCSERVER_CHAT_RERANK_CANDIDATES`), never fewer than the results
  they ask for and never more than `DOCSERVER_RERANK_CANDIDATES`. MCP and `/api/search` keep 40. (0004, note of
  2026-12-16)
- `score` is the rerank logit: higher is better. A failed rerank returns the L1 order instead of an error. (0004)

- **In force:** 0004

## 5. Access

- The server decides each request's scope in `AccessMiddleware`, for REST and `/mcp` alike. A verified Cloudflare
  Access JWT, a bearer token listed in `DOCSERVER_SERVICE_TOKENS` or a loopback peer gets private scope. Anything
  else gets public scope. (0005)
- `DOCSERVER_ACCESS_MODE` is `off`, `log` or `enforce` (default). `log` and `enforce` refuse to start without a team
  domain and an AUD. Rollback is `log`. (0005)
- Public scope sees only sources marked `public: true`, filtered inside both search legs, and cannot write or read
  the owner's data. Public chat stores nothing and is rate-limited. Login decides scope, the hostname does not. (0005)

- **In force:** 0005
