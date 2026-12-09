# 2026-12-09 — Cross-lane seams: search filters, tree fields, doc-types path

## 1. Why

Three later lanes build on these interfaces, so they land first, in U0 (contracts C1, C2 and C3 of the run's
contract register). They also fix three evaluation findings:

- **F1, F11.** The webapp sends `exclude_type` to `/api/search`, but the endpoint ignored it, so "not docs" rows
  showed up anyway, and rows had no `type` field to filter on. Each result also loaded its parent with
  `get_document`, which reads the parent's full content.
- **F11.** The tree endpoints returned no `created_at`, so the webapp's Created column was empty.
- **F10, F15.** Docker creates a directory when a single-file bind mount points at a missing host file. With no
  `config/document-types.yml`, `/config/document-types.yml` became a directory and both `init_app` and the
  ingestion worker raised `IsADirectoryError`.

## 2. What

- **C1, search.** `KnowledgeBase.search_documents(query, n_results=20, source_filter=None, exclude_types=None)` passes
  `exclude_types` to the dense and BM25 legs and returns `type` per row. Parent metadata comes from one
  metadata-only `SELECT ... WHERE doc_id IN (...)` (`_get_parent_metadata`). `GET /api/search` accepts
  `exclude_types` (comma-separated) and repeated `exclude_type`, merged, trimmed and de-duplicated
  (`_parse_exclude_types`). A non-integer `limit` returns 400. Rows are
  `doc_id, source, file_path, title, created_at, modified_at, score, snippet, type`.
- **C2, tree.** `get_source_files` returns `doc_id, source, file_path, title, created_at, modified_at, size_bytes,
  type, line_count`. Both tree endpoints pass the rows through.
- **C3, doc-types path.** `config.resolve_doc_types_path(path=None)` returns a file as is, returns None for a
  directory (`doc_types_config_is_directory`), falls back from `.yml` to `.yaml` and back
  (`doc_types_config_alt_extension`), and otherwise returns None with the existing `doc_types_config_missing`
  warning. `load_doc_types_config_and_path` returns the config with that path; `load_doc_types_config` wraps it, so
  the worker needed no change. `init_app` uses the resolved path for both classification and the backfill hash.
- `docker-compose.yml` mounts `./config:/config:ro` instead of two single files, and the README Quick Start has the
  optional `cp config/document-types.example.yml config/document-types.yml` step.

## 3. Verification

- Reproduce first: commit `fd670c8` adds the tests alone. On W2's code they gave 22 failed, 524 passed (missing
  `exclude_types`, no `type`, `get_document` called, 500 on `limit=abc`, missing tree fields, `IsADirectoryError`,
  no resolver). After the fix: 546 passed, coverage 87%.
- Local server on a copy of `local-data`, with `DOCSERVER_DOCUMENT_TYPES_CONFIG` set to a directory: it started and
  logged `doc_types_config_is_directory`. `/api/search?q=journal ingestion` returned 12 journal and 8 documentation
  rows; with `exclude_types=journal`, 15 documentation rows only, each with `type`. The repeated form gave the same.
  `limit=abc` returned 400. The tree endpoints returned all nine C2 fields for every file (545 files in the bulk
  tree), with `created_at` set.

## 4. Gate round 2

- **Dense-leg leak.** Chroma 1.5.9 `$nin` keeps records with no `type` key. Chunks embedded before type sync have
  none when their type resolves to `documentation`, because the backfill writes Chroma only when the SQLite type
  changes. So `exclude_types=documentation` still let such a chunk through the dense leg. `search_documents` now
  checks the parent's SQLite `type` against `exclude_types` before returning a row, which makes SQLite the authority.
  `test_search_documents_excludes_chunk_with_no_chroma_type` rewrites a chunk's Chroma record without `type`
  (keeping its embedding), confirms the dense leg still returns it, and checks the row is dropped.
- `/api/search` clamps `limit` to 1..100 explicitly; a non-positive value already returned one row. Type names are
  exact and case-sensitive, and the docstrings say so. A null `type` is reported as `documentation`, as on the BM25
  leg.
- **Hosts upgrading from the single-file mounts** may still have an empty `config/document-types.yml/` directory that
  Docker created. The server warns and uses the defaults; `rmdir` it to use a real file (README Quick Start).

## 5. Left for others

- `docs/architecture.md:311` still shows the old single-file `sources.yaml` mount. Docs belong to the docs refresh
  (W19).
