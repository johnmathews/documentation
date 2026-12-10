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

## 3. Gate round 1

The coordinator's gate found two bugs, both fixed with tests:

- **Stale chunks after a shortened file.** A push shortens a file, the walk rewrites its chunks and parent, and the
  worker is killed before the end-of-walk prune. The next walk found the hash unchanged and marked every ID with the
  file's prefix as seen, so the extra chunks survived and the marker was written over them. The hash-skip now keeps
  only the parent and `#chunk0` to `#chunk{total_chunks-1}`, read from the parent row, so the prune removes the rest.
  Matching on the exact `#chunk` suffix also stops `a.md` from claiming `a.mdx`'s IDs.
- **A source name could aim `_reclone` at the data directory.** A remote source named `..`, `.`, `""` or `/srv`
  resolved its clone path onto or outside `<data_dir>/clones`. That path is not a git repo, so the new re-clone
  would `rmtree` it, taking `documents.db`, `conversations.db` and `bookmarks.db` with it. `config._parse_sources` now
  rejects any name that is not one plain path segment, and `RepoManager` refuses to clone, sync or re-clone a path
  that is not a direct child of the clones directory (event `unsafe_clone_path`).

Also from the gate's notes: a transient `OSError` while reading a file now keeps the indexed copy and withholds the
marker, so the next cycle reads the file again. Other parse errors still drop the file and let the marker be written,
because they repeat every cycle. `test_marker_not_written_when_upserts_fail` gained a control run, since it passed
on the old code.

Two notes were left as they are. The marker records only HEAD, so a glob-pattern change still waits for the next
commit, as it did before. And `_should_walk` loads a source's doc IDs to test for emptiness, because a cheaper
existence query would need a change to `knowledge_base.py`, which belongs to the other lane.

## 4. Verification

- Reproduced first. On `main` at 3450da6, `test_killed_walk_resumes_without_new_commit` failed with `files == 0`: a
  progress callback raised a `BaseException` at the second file, and a fresh `Ingester` then skipped the source.
- 12 new tests in `TestRemoteSyncIntegration`, all against real bare repos. Besides the plan's list, they add the
  production shape (an indexed source, a push, a killed walk over the new commit),
  `test_parent_withheld_when_its_chunks_fail` and `test_unreadable_clone_does_not_prune_source`. Reverting the
  parent hold-back makes `test_parent_withheld_when_its_chunks_fail` fail.
- Round 2 adds `test_shrunk_file_killed_before_prune_is_repaired`,
  `test_unchanged_file_does_not_shield_sibling_prefix`, `test_transient_read_error_keeps_old_copy_and_withholds_marker`,
  `test_reclone_refuses_path_outside_clone_dir` (for `..`, `.`, `""` and `/abs`) and, in `test_config.py`,
  `test_source_name_rejects_path_like_names`. Each was red before its fix.
- The existing short-circuit, force-bypass, local-source, rename and batch tests pass unchanged. Full suite at the
  end of round 2: 599 passed. `ruff check` and `ruff format --check` are clean.

## 5. After deploy

The first cycle after this ships walks every remote source once, because no markers exist yet. Unchanged files are
only hashed, not re-embedded. The acceptance check for production runs after W21: `family-finances` reaches its
`git ls-tree` file count with no new push (`list_sources` against `git ls-tree -r --name-only origin/main`).

## 6. Merged with main

Lanes a and c landed first (main `b135411`). Merging it into this branch needed no hand edits. At the merged head
`78a4527` the full suite is 666 passed, `ruff check` and `ruff format --check` are clean, and the coordinator's
integration check in a scratch clone gave the same result.

## 7. What is deliberately not done

- `docs/operations.md` and `README.md` do not yet describe the marker, the new log events (`indexed_head_recorded`,
  `invalid_clone`, `remote_head_unreadable`, `unsafe_clone_path`) or the source-name rule. Those files belong to
  W19, the docs refresh, which lands after W9.
- A remote whose HEAD cannot be read is skipped and counted as an error, not re-cloned. Re-cloning on that signal
  could delete a clone that is only briefly locked.
