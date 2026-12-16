# The chat's searches rerank 30 candidates

> Purpose
>
> Records why the chat agent's `search_docs` now reranks 30 L1 candidates instead of 40, how the count was measured,
> why the first bar was replaced, and how the count reaches the knowledge base. Fixes F2 of run
> `manual-20261216T091407Z` (unit W2, issue #48).

## 1. The defect

The chat asks `search_docs` for 3 chunks by default and 10 at most (`CHAT_CAPS`), but every search reranked
`DOCSERVER_RERANK_CANDIDATES` (40) chunks. Lone chat searches on 2026-12-14 and 2026-12-15 logged `rerank_ms`
1422–2932 with `l1_n: 40`, and an Ask answer runs 1–4 searches. ADR 0004 had already rejected 20 candidates for
`/api/search`, whose webapp shows up to 20 parents, but that measurement did not cover the chat's 3–10 results.

## 2. The measurement

The latency harness of run `manual-20261210T221208Z` predates the 2026-12-11 tuning: it patched module constants
that are now constructor settings. A copy adapted to today's code drove `search_detailed(n_results=10)` exactly as
the chat does. Its baseline was the shipped config (40 candidates, 256 tokens, query pad 128, batches sorted by
length) and a variant changed only the candidate count. The run used 51 queries (31 from production, 20 local) with
two repeats, on a copy of the local corpus on an M2 Max. Agreement was measured on chunks, because the chat returns
chunks and does not deduplicate them to parents.

| Candidates | rerank p50 | total p50 | top-1 | overlap@3 | overlap@5 | overlap@10 | top-1 / overlap@5, pairs scored alone |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 15 | 76.3 ms (0.44x) | 109.3 ms | 0.804 | 0.725 | 0.725 | 0.673 | 0.824 / 0.745 |
| 20 | 90.8 ms (0.52x) | 124.2 ms | 0.784 | 0.804 | 0.788 | 0.757 | 0.863 / 0.820 |
| 25 | 115.5 ms (0.67x) | 149.0 ms | 0.882 | 0.889 | 0.863 | 0.825 | 0.941 / 0.898 |
| 30 | 131.8 ms (0.76x) | 167.4 ms | 0.882 | 0.941 | 0.910 | 0.902 | 0.961 / 0.957 |
| 40 | 173.4 ms | 205.9 ms | 1 | 1 | 1 | 1 | 1 / 1 |

The noise floor, 40 against 40:

| Comparison | top-1 | overlap@3 | overlap@5 | overlap@10 |
| --- | ---: | ---: | ---: | ---: |
| Second repeat against the first | 1.000 | 1.000 | 1.000 | 1.000 |
| Batch boundaries shifted by four pairs | 0.902 | 0.954 | 0.937 | 0.969 |
| Each pair scored alone (batch size 1) | 0.941 | 0.961 | 0.945 | 0.959 |

## 3. The decision

- The plan's bar was the smallest count with top-1 ≥ 0.95 and overlap@5 ≥ 0.90. Under production batching no count
  meets it, and 40 does not meet it against itself once the batch boundaries move: the int8 model's scores depend a
  little on a pair's batch neighbours, and fewer candidates always changes the neighbours.
- Scoring every pair alone removes that noise, so the only differences left come from chunks cut at L1. On that
  measure 30 passes (top-1 0.961, overlap@5 0.957) and 25 fails both. John chose 30 on 2026-12-16.
- Of the 6 queries whose top result changes at 30 under production batching, 2 lost their top chunk at L1 (it ranked
  35 and 40) and 4 are batch noise. Three of those four also change when 40 is scored with shifted batches.
- Projected effect in production: rerank about 0.76x, so a lone chat search spends roughly 1.1–2.2 s in rerank
  instead of 1.4–2.9 s. This is a projection: the check is `rerank_ms` with `l1_n: 30` on `caller="chat"` lines in
  Loki after the deploy.

## 4. The change

- `config.py`: `DOCSERVER_CHAT_RERANK_CANDIDATES` (YAML `chat_rerank_candidates`, default 30), a whole number of 1 or
  more, read like `DOCSERVER_RERANK_CANDIDATES`.
- `knowledge_base.py`: `search_detailed` and `search_documents_detailed` take a keyword-only `rerank_candidates`.
  None (the default) keeps the knowledge base's own count. A number below 1 raises `ValueError`, and a number above
  `rerank_candidates` is cut to it.
- `tools.py`: `run_search_docs` takes a keyword `rerank_candidates` and passes the larger of it and the results asked
  for, so the chat never reranks fewer chunks than it returns. MCP passes None.
- `server.py`: the chat's tool executor passes the configured count. The MCP tool and `/api/search` do not.
- `l1_n` in the `search` log line already counts the chunks reranked, so Loki shows 30 for chat searches and 40 for
  MCP with no new field.
- Rollback: `DOCSERVER_CHAT_RERANK_CANDIDATES=40`.
