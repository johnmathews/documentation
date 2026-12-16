# ADR 0004 — Hybrid search pipeline (BM25 + dense + cross-encoder rerank)

**Status:** Accepted (2026-05-10)

## Context

Until this ADR, `KnowledgeBase.search_documents()` ran pure ChromaDB cosine
similarity over chunk embeddings, optionally complemented by a content-blind
SQLite `LIKE`-on-title-and-path keyword fallback. The keyword fallback assigned
a synthetic score of 0.5 so its results "sort after strong semantic matches but
before weak ones".

Reproduced on prod (`infra:8085`) on 2026-05-10:

```
GET /api/search?q=strava&source=journal-insights-webapp&limit=10
→ Top result: journal-insights-webapp:CLAUDE.md
  score 0.7465, snippet: "Vue 3 frontend for the Journal Analysis Tool…"
  Literal occurrences of "strava" in document body: 0
```

The query ranks docs that never mention "strava" above journal entries that
mention it repeatedly. This is a textbook failure mode of pure dense retrieval
on rare named entities: `all-mpnet-base-v2` has no isolating training signal
for the token "strava" — its embedding sits in the broader fitness/journal
neighbourhood, and any chunk dominated by general journal-app content scores
close to it. A purely lexical signal (BM25, TF-IDF, even substring count)
would flip this trivially.

The keyword fallback didn't help because it only matches `title` and
`file_path`. Documents that mention "strava" only in their content (not the
title) are invisible to it. And the synthetic 0.5 score collides with the
cosine-distance scale — title hits land mid-ranking by accident, not by merit.

## Decision

Replace the pipeline with two stages:

**L1 (retrieval).** Two parallel candidate generators, fused with Reciprocal
Rank Fusion:

- **BM25** via SQLite FTS5. A new `chunks_fts` virtual table mirrors chunk
  content + title. `bm25(chunks_fts, 2.0, 1.0)` weights the title 2× the
  body so title-only matches still surface. Tokenizer:
  `unicode61 remove_diacritics 2` — no stemming, so proper-noun queries
  match the surface form.
- **Dense** via the existing ChromaDB cosine search.
- Each leg returns its top 100 chunks. Results are fused with RRF
  (k=60, the standard default). Top 50 chunks pass to L2.

**L2 (reranking).** A cross-encoder (`cross-encoder/ms-marco-MiniLM-L6-v2`,
ONNX int8, ~23 MB on disk, ~85 MB resident) scores `(query, chunk)` pairs
with full cross-attention. Output replaces the L1 RRF score with a
relevance logit; results are dedup'd to parent docs and the top-N are
returned.

**Removed.** `_keyword_search_title_path` and the synthetic 0.5 score are
deleted entirely. FTS5 with the title column subsumes their intent.
**Score field semantics flip** from "lower = better cosine distance" to
"higher = better rerank logit". Webapp unaffected (no score-based sort).

**Container memory limit** raised from 768 MB to 1024 MB; reservation from
256 MB to 320 MB to accommodate the additional model.

No feature flag. Both `search()` (chat agent) and `search_documents()`
(REST) adopt the new pipeline together.

## Consequences

**Update (2026-05-10, post-deploy):** the initial release shipped with
`_RERANK_BATCH_SIZE = 50`, which spiked transient activation memory past
the 1024 MB cgroup ceiling on every search and caused immediate OOM kills
on `infra:8085`. Dropped to 8 (matches the embedding model's batch size,
~5–10 ms throughput cost at 50 L1 candidates). See journal entry
`260510-hybrid-search-pipeline.md` for the full post-mortem. The
`_RERANK_BATCH_SIZE` knob is now documented in
`docs/architecture.md`.

Good:

- Top result for `q=strava` becomes a doc that actually mentions "strava".
  The acceptance test (`test_search_documents_strava_reproduction`) is the
  smoking-gun proof.
- The score-scale hack is gone. Score field has consistent semantics.
- No new Python dependencies — FTS5 is bundled in CPython's SQLite, and
  `tokenizers` / `huggingface-hub` / `onnxruntime` were already deps for
  the embedding model.
- Both retrieval legs run independently; failure of either degrades
  gracefully (RRF with one empty list still ranks the other). Reranker
  failure falls back to L1 order via a `try/except` wrapper.
- The chat agent benefits from the same retrieval improvement without
  extra integration work.

Bad / accepted:

- +85 MB resident once the reranker loads. Container memory limit raised
  to 1024 MB; cgroup-OOM-before-global-OOM design intent preserved.
- +23 MB on the Docker image (pre-baked reranker). One-time storage cost.
- Search latency increases by ~80–150 ms on warm calls (50-pair scoring
  on CPU). Well within the 1 s target the operator stipulated.
  **Wrong; see the note of 2026-12-11 below.** Rerank measured 6.1 s p50
  in production.
- FTS5 backfill on first deploy: a one-shot
  `INSERT INTO chunks_fts SELECT … FROM documents` runs once on init when
  `chunks_fts` is empty. Idempotent and fast for current corpus size.
- Score field semantics changed. Anything downstream that assumed
  ascending-score ordering would break. The webapp does not.

**Note added 2026-12-11 (issue 23): the measured cost, and the tuning.**
The 80–150 ms estimate above was never measured. Production on 2026-12-10
(journal `261210-search-latency-prod.md`): search p50 6853 ms, of which rerank
6125 ms, query embedding 558 ms, BM25 108 ms and dense 57 ms. The infra VM is
about 11.7x slower than an M2 Max laptop on rerank and 9.8x on embedding.

Two costs were padding. Rerank batches of 8 were padded to the longest pair in
candidate order, and every query was padded to 384 tokens. Four changes ship,
each an env var whose old value restores the old behaviour:

| Setting | Was | Now |
| --- | --- | --- |
| Pairs batched by token length, scores put back in candidate order | candidate order | sorted |
| `DOCSERVER_QUERY_PAD_TOKENS` | 384 | 128 |
| `DOCSERVER_RERANK_MAX_TOKENS` | 512 | 256 |
| `DOCSERVER_RERANK_CANDIDATES` (also caps MCP `num_results` and `/api/search` `limit`) | 50 | 40 |

`DOCSERVER_ORT_THREADS` (unset: ONNX Runtime's default) sets both sessions'
intra-op threads, for the VM if it turns out to run inference on fewer threads
than it has.

Measured with the run's latency harness (51 queries: 31 real production
queries and 20 local ones; the server's own L1 and L2 calls; median of two
repeats per query) on a 10,186-row copy of the local corpus, M2 Max, two
back-to-back runs of the old code and the new:

| | embed p50 | rerank p50 | total p50 | total p95 |
| --- | ---: | ---: | ---: | ---: |
| before (run 1 / run 2) | 61.8 / 62.0 ms | 496.1 / 514.3 ms | 574.4 / 593.8 ms | 784.6 / 780.5 ms |
| after (run 1 / run 2) | 23.2 / 23.2 ms | 175.2 / 174.5 ms | 211.6 / 208.7 ms | 237.5 / 248.8 ms |
| after / before | 0.37x | 0.35x / 0.34x | 0.37x / 0.35x | |

Projected production p50, scaling each production stage by its laptop ratio:
about 2.5 s (rerank about 2.1 s, embed 0.21 s, BM25 and dense 0.17 s), down
from 6.9 s. A projection, not a measurement: the production figure comes from
the deploy that follows.

The ranking cost, measured as agreement with the old top-10 (there are no
relevance labels): overlap@10 0.84, top-1 0.88, mean parents in a 20-result
`/api/search` 15.3 instead of 16.6. The floor is not 1.00: the models are int8
with dynamic quantization, so a pair's score depends a little on its batch
neighbours, and sorting alone already scores overlap@10 0.95 and top-1 0.92.
Padding the query to 128 gives the same vector as 384 (cosine 1.0000 on all
51 queries; below 128 it moves), so the corpus needs no re-embed. The issue's
own proposal, 20 candidates of 256 tokens, was rejected: overlap@10 0.68, and
the webapp would show about half as many results (8.7 parents), because 28% of
the old top-10 came from RRF ranks 21 to 50. Smaller cross-encoders (L4, L2,
TinyBERT-L2) disagreed with L6 more than these settings do (top-1 0.59 to
0.65), so L6 stays.

**Note added 2026-12-16 (issue 48): the chat reranks 30.** The chat's
`search_docs` returns 3 chunks by default and 10 at most, yet reranked 40:
1.4–2.9 s of `rerank_ms` per lone chat search in production.
`DOCSERVER_CHAT_RERANK_CANDIDATES` (default 30) now sets the chat's count. It
never goes below the results asked for or above `DOCSERVER_RERANK_CANDIDATES`.
MCP and `/api/search` keep 40, for the reasons above. Measured with the same 51
queries and corpus (M2 Max, two repeats) on the chunks the chat returns,
compared with 40:

| Candidates | rerank p50 | top-1 | overlap@3 | overlap@5 | top-1 / overlap@5, pairs scored alone |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 15 | 76 ms (0.44x) | 0.80 | 0.73 | 0.73 | 0.824 / 0.745 |
| 20 | 91 ms (0.52x) | 0.78 | 0.80 | 0.79 | 0.863 / 0.820 |
| 25 | 116 ms (0.67x) | 0.88 | 0.89 | 0.86 | 0.941 / 0.898 |
| 30 | 132 ms (0.76x) | 0.88 | 0.94 | 0.91 | 0.961 / 0.957 |
| 40 | 173 ms | 1 | 1 | 1 | 1 / 1 |

The first bar, top-1 ≥ 0.95 and overlap@5 ≥ 0.90 under production batching,
cannot be met: 40 against 40 repeats exactly, but shifting the batch boundaries
by four pairs scores top-1 0.90 and overlap@5 0.94, because the int8 scores
move with their batch neighbours. John decided on 2026-12-16 to judge the bar
with each pair scored alone (batch size 1, last column), where only chunks
cut at L1 can change the result. 30 passes that bar and 25 does not. At 30 in
production batching, 6 top results change: 2 because the chunk ranked 35 and 40
in L1, and 4 from batch noise. Projected production rerank: 0.76x. Rollback:
`DOCSERVER_CHAT_RERANK_CANDIDATES=40`.

## Alternatives considered

- **Pure BM25 (drop dense entirely).** Would fix the strava bug but lose
  the paraphrase / conceptual recall that dense provides. Both legs are
  cheap; running both is strictly better.
- **Weighted-sum fusion** instead of RRF. Requires tuning `α` and re-tuning
  whenever the embedding model changes. RRF needs no normalisation.
- **`rank_bm25` Python library** instead of FTS5. Rebuilds the index on
  every restart, adds a Python dep, no `bm25()` ranking function. FTS5
  is the obvious choice.
- **LLM-as-reranker** (Anthropic API call per search). Highest possible
  quality ceiling but ~300–800 ms per call and external API dependency on
  every typed-search-box request. Reasonable for the chat-agent path
  (already LLM-bound) but overkill for the REST path.
- **Larger reranker** (`MiniLM-L12-v2`, `bge-reranker-base`). Marginal
  quality gain at 2× the latency or 2-10× the size. Revisit only if
  L6 quality is observed to be insufficient.
- **Feature flag for rollback.** Rejected. Both code paths would need
  test coverage and operational surface; rollback via `git revert` is
  simpler.
