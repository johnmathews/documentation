# Search stage telemetry (W4)

> Purpose: record why the search log line now breaks a search into stages, what each new field means, and what a
> local run showed.

Run `manual-20261209T221649Z`, lane a, unit W4 (findings F5, F12 search part).

## 1. Why

Before W4, `search_docs` logged one number: `duration_ms`. When production searches were slow (F5), the log did
not say whether the time went to embedding, Chroma, BM25, the cross-encoder, a cold model load, or swap pressure
while ingestion ran. W6 to W9 change those stages, and they need a before/after that each stage can be read from.

## 2. What changed

- **One L1 code path.** `search()` and `search_documents()` had copied the dense + BM25 + RRF block. Both now call
  `KnowledgeBase._l1_candidates`, and both rerank through `_rerank_stage`.
- **Detailed results.** `search_detailed` and `search_documents_detailed` return a `SearchOutcome`: `results`,
  `timings` (a `SearchTimings`) and `degraded`. `search` and `search_documents` are wrappers that return
  `.results`, so their callers and return values are unchanged (`test_search_wrapper_unchanged`).
- **`SearchTimings`:** `embed_ms, dense_ms, bm25_ms, fuse_ms, rerank_ms, total_ms` (floats, ms),
  `dense_n, bm25_n, l1_n` (candidate counts), `embed_cold, rerank_cold` (the model loaded its ONNX session
  during this call).
- **`degraded`** names the stages that failed and were skipped: `embed`, `dense`, `bm25`, `rerank`. Each failure
  was already logged and swallowed; now the caller can see it. The reranker gained `rerank_detailed`, which returns
  `(results, ok)`; `rerank` wraps it.
- **Embedding timed apart from Chroma.** `_dense_search` embeds the query itself and passes `query_embeddings=`,
  instead of `query_texts=`, which hid the embedding inside the Chroma call. Results are unchanged:
  `test_search_exclude_types_dense` and `test_upsert_chunk_and_search` pass as before.
- **`is_loaded`** on `OnnxEmbeddingFunction` and `OnnxCrossEncoder`: True once the ONNX session is in memory.
- **Log lines.** The message text is unchanged (`search_docs query=%r results=%d duration_ms=%d`), so existing Loki
  queries still match. The record adds every `SearchTimings` field plus `degraded`, `ingestion_running`, `rss_mb`,
  `swap_mb` and `caller`:
  - `caller=mcp`: the MCP `search_docs` tool (event `search`).
  - `caller=chat`: the chat agent's `search_docs` tool, which did not log searches before (event `search`).
  - `caller=api`: `GET /api/search` (new event `api_search`).
- `rss_mb` and `swap_mb` come from `VmRSS` / `VmSwap` in `/proc/self/status`. Off Linux they are None, and the
  JSON formatter drops None fields, so a macOS log line does not show them.

## 3. Verification

- Red first: `58bcfc1` holds the new tests alone; all 13 failed (missing API). Green after the change.
- Full server suite (confirmed): 563 passed, coverage 87%; ruff check and format clean. pyright shows the same 19
  errors as `origin/main` on the four changed modules, none new (pyright is not in CI).
- `tests/test_chat_prompt.py` changed too: its fake knowledge base gained `search_detailed`, because the chat tool
  now calls it to log the search.
- Local run (confirmed), the dev corpus served by this branch on macOS, two MCP `search_docs` calls and one
  `/api/search`:

  | call                                       | duration_ms | embed | dense | bm25 | fuse | rerank | cold        | bm25_n |
  |--------------------------------------------|-------------|-------|-------|------|------|--------|-------------|--------|
  | mcp "how is prometheus configured" (first) | 1292        | 216   | 369   | 2.6  | 0.06 | 704    | both        | 1      |
  | mcp "grafana dashboards"                   | 729         | 62    | 12.5  | 1.2  | 0.06 | 654    | neither     | 29     |
  | api "backup"                               | 747         | 59    | 17.6  | 1.3  | 0.07 | 669    | neither     | 72     |

  The five stages add up to 100% of `duration_ms` on all three (the target was at least 90%). Warm, the reranker
  is about 90% of a search on this laptop. `bm25_n=1` for "how is prometheus configured" is F3, which W5 fixes.
- Linux (confirmed), `uv:python3.13-bookworm-slim` container (amd64, emulated): the 5 telemetry tests pass, and one
  `search_docs` call formatted by `JSONFormatter` carries every field, including `rss_mb: 473.0` and
  `swap_mb: 0.0`. In that run `embed_cold` was false (the seeding upsert had loaded the model), yet the first query
  embedding took 1687 ms of 1982 ms. `is_loaded` covers the session load and not the first-inference warm-up; read
  `embed_ms` itself on the first search after a restart.

## 4. What is deliberately not done

- No change to relevance or result shape. W5 changes the BM25 query; this unit only measures.
- No metrics endpoint or Prometheus histograms. The log line is the interface; Loki already collects it.
- The JSON formatter (`logging_config.py`, outside this lane) still drops None fields. Changing that would alter
  every log line in the service, for two fields that are None only off Linux.
- `/api/search` keeps `time.monotonic` for `duration_ms` (integer ms, as before); the stage fields use
  `perf_counter` with two decimals.

## 5. Gate round 2

The coordinator's round-1 review found one defect (confirmed with a red test, `8527e46`):

- **The cold-start check built the reranker outside its fallback.** `_rerank_stage` called `get_reranker()` to read
  `is_loaded`, which is the first call that constructs the reranker. A constructor that raises (a read-only or full
  `/data/models` during the cache copy, a missing `onnxruntime`) then made every search raise instead of falling back
  to the L1 order. `reranker_is_loaded()` now reads the singleton without building it, so construction happens only
  inside `rerank_detailed`'s `try`. `test_search_survives_reranker_constructor_failure` checks that both search paths
  return the L1 order with `rerank` in `degraded`.
- `_process_memory_mb` catches any exception, not only `OSError` (a decode error escaped before), so a log field
  cannot fail a search.
- **Log queries.** The chat agent's searches now emit the same `search_docs query=...` message as MCP calls, with
  `caller=chat`. A Loki count of MCP searches must filter `caller="mcp"`; a count on the message text alone now
  includes chat searches.
