# Search latency: sorted rerank batches, shorter padding, fewer candidates (#23)

Production search took about 6.9 s at p50 (issue #23). Phase 1 of run `manual-20261210T221208Z` measured where the
time went on a copy of the production corpus: almost all of it is the cross-encoder, which scored 50 candidates in
batches padded to the longest pair of the whole list, at up to 512 tokens. The query embedding was padded to 384 tokens.

## 1. What changed

- **Rerank batches are sorted by length** before batching, and each batch pads only to its own longest pair. Scores
  are put back in candidate order afterwards (a test with the un-sort removed fails).
- **Rerank pairs are cut at 256 tokens** (`DOCSERVER_RERANK_MAX_TOKENS`, was 512).
- **Query padding is 128 tokens** (`DOCSERVER_QUERY_PAD_TOKENS`, was 384). With the int8 model, 128 gives the same
  vector as 384 within 1e-4; 64 does not (5.5e-2), and padding to the longest query in a batch does not either.
- **40 candidates reach the reranker** (`DOCSERVER_RERANK_CANDIDATES`, was 50). MCP `num_results` and `/api/search`
  `limit` are capped at the same number.
- `DOCSERVER_ORT_THREADS` sets ONNX Runtime's intra-op threads for the server's two models. It is unset by default.
- `/health` caches its per-source summary until the next successful ingestion cycle, and a covering index on
  `documents` cut that query from 4.3 ms to 1.0 ms. Public `/health` filters the cached summary per scope.

Setting 50 / 512 / 384 restores the old behaviour.

## 2. Measured

Laptop, same 10,186-row corpus and 51 queries, two back-to-back runs each:

| | embed p50 | rerank p50 | total p50 | ov@10 vs old |
| --- | ---: | ---: | ---: | ---: |
| before | 62 ms | 496–514 ms | 574–594 ms | 1.00 |
| after | 23 ms | 175 ms | 209–212 ms (0.36x) | 0.84 |

ov@10 is the share of the old top 10 still in the new top 10; top-1 agreement is 0.88. The production projection
from these ratios is about 2.5 s p50. W11 checks that against the stage timings in Loki after the deploy.

## 3. Left open

- The summary cache, like the chat inventory cache, clears only after a successful cycle; a failed cycle that wrote
  some sources leaves counts stale until the next success.
- `idx_documents_source` is now redundant with the covering index; it stays until a schema clean-up.
