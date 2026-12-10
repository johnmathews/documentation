# Search correctness: OR keyword query, quoting, doc_id in results (W5)

> Purpose: record why the BM25 query changed shape, what it is now, and what search_docs output gained.

Run `manual-20261209T221649Z`, lane a, unit W5 (findings F3, F17 search part).

## 1. Why

- **Implicit AND.** `_sanitize_fts_query` joined tokens with spaces, which FTS5 reads as AND. Its docstring said the
  opposite. A natural question ("how is prometheus configured") then needed every word in one chunk, so BM25
  returned almost nothing: in W4's local run it gave `bm25_n=1` while the dense leg gave 100.
- **Syntax errors.** Only `" ' * ( ) - : ^` were stripped. `?`, `.`, `/` and the keywords `NOT`, `AND`, `OR`,
  `NEAR` reached FTS5 as syntax. In production, 8 of 27 searches in 30 days logged `bm25_search_failed` (counted in
  Loki during planning), and each of those ran on the dense leg alone.
- **`File: ?`.** A BM25 hit's metadata carried only `source`, `title` and `type`. A chunk found only by BM25
  showed `File: ?` in `search_docs` output, and there was no ID to pass to `get_document`.

## 2. What changed

- `_sanitize_fts_query` now:
  1. splits on whitespace, removes `"` and punctuation at either end of a token, and drops tokens left with no word
     character;
  2. drops 43 English stop-words, unless every token is one;
  3. keeps at most 16 tokens;
  4. quotes each token and joins them with ` OR `.

  Quoting makes FTS5 read every token as text: `infra.vm` becomes the phrase "infra vm", and `NOT` is a word. BM25
  still ranks chunks that match more of the words higher (`test_bm25_or_semantics_ranks_more_matches_first`).
- The BM25 SELECT reads `file_path`, `section_path`, `chunk_index` and `total_chunks` from `documents`, so a BM25 hit
  carries the same metadata keys as a dense hit.
- `search_docs` output adds one line per result: `doc_id: <parent> | chunk: <chunk_id> | section: <section_path>`
  (`-` when a chunk has no section). The `num_results` cap drops from 100 to 50, the L1 output size; the reranker
  never returned more than 50.
- `knowledge_base.parent_doc_id` replaces the private `_parent_of`, so the server and the knowledge base share one
  rule.

## 3. Verification

- Red first: `3912dea` holds the 12 new tests alone, all failing on W4's tree. Green after the change.
- Full server suite (confirmed): 575 passed, coverage 87%; ruff check and format clean.
- Local corpus (confirmed), `kb.search_detailed` against a copy of the dev corpus:

  | query                          | bm25_n before (W4 run) | bm25_n after | degraded |
  |--------------------------------|------------------------|--------------|----------|
  | how is prometheus configured   | 1                      | 100          | none     |
  | what port does grafana use?    | not measured           | 100          | none     |
  | infra.vm                       | not measured           | 93           | none     |
  | NOT backups                    | not measured           | 100          | none     |

- The existing tests named by the plan (`test_bm25_query_sanitization_no_syntax_error`, `test_bm25_title_match`,
  `test_search_clamps_num_results_high`) pass; only the last one's docstring changed.

## 4. What is deliberately not done

- No stemming. The FTS5 table keeps `unicode61` so proper nouns match their surface form; "configured" still does not
  match "configuration".
- No change to the chat tool's compact output format. It gains file paths for BM25-only hits through the metadata
  fix, but no `doc_id` line, to keep the chat prompt small.
- The replay of the 27 historical production queries belongs to W22, after deployment.

## 5. Folded in from the W4 gate review

The W4 review flagged that `search()` (used by `search_docs` and the chat agent) never got W3's rule that SQLite's
`type` decides `exclude_types`. A chunk with no Chroma `type` key passed `$nin` and came back even when its parent's
type was excluded (confirmed with a red test, `test_search_excludes_chunk_with_no_chroma_type`). `_l1_candidates` now
drops dense hits whose parent's SQLite type is excluded, before fusion, so both search paths share the check.
`dense_n` counts the hits after that filter. Chunks with no parent row are kept; `search_documents` still drops them
when it builds parent rows.

## 6. After the gate

Two small changes the coordinator suggested after PASS, both test-first:

- A NUL byte in a query is treated as a space. FTS5 rejects NUL even inside a quoted token, so it was the last input
  that still logged `bm25_search_failed` (red: `test_bm25_nul_byte_does_not_fail`).
- `test_search_clamps_num_results_high` now asserts that `search_detailed` receives `n_results=50`.

The `/done` documentation audit found `server/README.md` still saying `search_docs` takes 1 to 100 results, and
`server/docs/operations.md` listing only `duration_ms` for the `search` event. Those files belong to the docs-refresh
unit W19 (lane b), so the findings went to the coordinator, not into this branch.

