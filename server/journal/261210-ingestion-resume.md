# 2026-12-10 — Resume-safe ingestion

## 1. Why

The evaluation (F2) found that an ingestion pass killed part-way is never finished. The sync fetches and resets the
clone before the file walk starts, so after a kill the clone's HEAD already equals `origin/<branch>`. The next cycle
saw "HEAD unchanged", logged `skip_unchanged` and skipped the source until its repo got a new push. In production,
`family-finances` sat at 231 of 328 files after the 600 s supervisor timeout killed its first load.

A second hole turned up while planning. `upsert_documents_batch` writes every SQLite row, parent content hashes
included, before it embeds the chunks into Chroma. A kill during embedding left a parent hash with no chunks behind it,
and the per-file hash check then skipped that file for good.

## 2. What

- **Resume marker.** After a walk that finishes with no write errors, the walked HEAD is written to
  `<data_dir>/clones/<source>/.git/docserver-indexed-head`, atomically (temp file, then `os.replace`). The log event
  is `indexed_head_recorded`. `RepoManager` gains `head_sha()`, `read_indexed_head()` and `write_indexed_head()`.
  The marker lives inside the clone, so it disappears with it, and only remote sources get one: local sources are
  never written to.
- **When a walk is skipped.** `Ingester._should_walk` replaces both skip checks (the discovery pass and the main
  loop). It skips only when all of these hold: not `force`, the source is remote, the sync did not fail, HEAD equals
  the marker, and the KB holds documents for the source. `skip_unchanged` now carries a `head` field.
- **What counts as a write error.** A failed chunk or parent upsert, a failed stale-doc delete, or a failed doc-ID
  lookup before the stale cleanup. A parse error does not block the marker: that file would fail the same way on every
  cycle and would otherwise keep the whole source walking each poll.
- **Chunks before parents.** `_flush_batch` now writes a batch's chunks in one call and its parents in a later one,
  so a parent's content hash lands only after its chunks are in Chroma. A parent whose chunks failed to write is held
  back, so the next walk retries the file. A batch always holds whole files, because it is flushed only after a file's
  last chunk.
- **Invalid clone directory.** A clone directory that is not a git repository is now deleted and re-cloned (event
  `invalid_clone`, then `clone_done`). Before, it logged an error every cycle and asked for a manual delete. The
  corrupt-HEAD path shares the same `_reclone` helper.
- **No readable clone.** A remote source whose clone has no readable HEAD (clone or re-clone failed) is now counted as
  an error and skipped with event `remote_head_unreadable`. Walking it would find no files and prune every document
  the source has.
- `ScanStats` keys are unchanged (contract C4). The `total_upserted` local was dropped: it always equalled
  `source_stats["upserted"]`, which the `batch_flush` log now reads.

## 3. Verification

- Reproduced first. On `main` at 3450da6, `test_killed_walk_resumes_without_new_commit` failed with `files == 0`: a
  progress callback raised a `BaseException` at the second file, and a fresh `Ingester` then skipped the source.
- 12 new tests in `TestRemoteSyncIntegration`, all against real bare repos. Besides the plan's list, they add the
  production shape (an indexed source, a push, a killed walk over the new commit),
  `test_parent_withheld_when_its_chunks_fail` and `test_unreadable_clone_does_not_prune_source`. Reverting the
  parent hold-back makes `test_parent_withheld_when_its_chunks_fail` fail.
- The existing short-circuit, force-bypass, local-source, rename and batch tests pass unchanged. Full suite: 562
  passed. `ruff check` and `ruff format --check` are clean.

## 4. After deploy

The first cycle after this ships walks every remote source once, because no markers exist yet. Unchanged files are
only hashed, not re-embedded. The acceptance check for production runs after W21: `family-finances` reaches its
`git ls-tree` file count with no new push (`list_sources` against `git ls-tree -r --name-only origin/main`).
