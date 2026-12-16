# Operations

## Monitoring

### Health Endpoint

`GET /health` on port `8080` inside the docserver container returns JSON with the overall status, a per-source
breakdown and the state of the ingestion cycle. Read it from inside the container, where the request comes from
loopback and so gets private scope (see *Access*):

```bash
docker exec documentation-server curl -s localhost:8080/health          # production, on the infra VM
docker exec unified-documentation-server curl -s localhost:8080/health  # the local compose stack
```

A request from anywhere else without a credential gets the public form: `status`, `chat_available` and `sources`
with each public source's `source`, `repo_url` and `branch` only. Abridged, the private form:

```json
{
  "status": "healthy",
  "total_sources": 2,
  "total_chunks": 150,
  "poll_interval_seconds": 1800,
  "sources": [
    {
      "source": "home-server-docs",
      "source_status": "healthy",
      "file_count": 12,
      "chunk_count": 85,
      "last_indexed": "2026-03-23T10:00:00",
      "last_checked": "2026-03-30T12:05:00+00:00",
      "last_error": null,
      "last_error_at": null,
      "consecutive_failures": 0,
      "repo_url": "https://github.com/user/home-server",
      "branch": "main"
    }
  ],
  "chroma_alive": true,
  "chroma_error": null,
  "last_ingestion": {"completed_at": "2026-03-30T12:05:00+00:00", "duration_s": 4.2},
  "last_ingestion_failure": null,
  "last_stats": {"home-server-docs": {"files": 12, "new": 0, "modified": 1, "skipped": 11}},
  "ingestion_running": false,
  "current_progress": null,
  "chat_model_valid": true,
  "chat_model_error": null,
  "chat_available": true,
  "search": {
    "searches": 412,
    "degraded_searches": 1,
    "last_search_at": "2026-03-30T12:04:10+00:00",
    "last_search_degraded": false,
    "last_degraded_at": "2026-03-29T08:00:02+00:00",
    "last_degraded_stages": ["rerank"],
    "last_errors": {"rerank": "..."}
  }
}
```

`status` is `healthy`, `degraded` (Chroma is unreachable, any source is in `warning` or `error`, or the last search
was degraded within the past 15 minutes) or `error` (every source is in `error` or `unknown`). A degraded search only
moves `healthy` to `degraded`; it never hides an `error`.

Each source entry includes:

- `source` -- source name from `sources.yaml`
- `source_status` -- `healthy`, `warning` (one failed sync, or no check for over 2 poll intervals), `error` (two or more
  failed syncs in a row, or no check for over 5 poll intervals) or `unknown` (never checked)
- `file_count` -- number of parent documents (markdown files)
- `chunk_count` -- number of indexed chunks
- `last_indexed` -- timestamp of the most recent content change that triggered re-indexing
- `last_checked` -- timestamp of the most recent successful sync check (updates every poll cycle, even when no content changed)
- `last_error`, `last_error_at`, `consecutive_failures` -- the most recent sync failure, and how many cycles in a row
  have failed
- `repo_url`, `branch` -- where the source comes from

The top-level response also includes:

- `chroma_alive` / `chroma_error` -- the result of a live ping to the Chroma sidecar.
- `last_ingestion` -- diagnostic metrics from the most recent successful ingestion cycle, populated only after the first cycle completes. Fields: `completed_at` (ISO timestamp), `duration_s` (total cycle wall time), `rss_at_start_mb` / `rss_at_end_mb` (process peak RSS observed at cycle boundaries; monotonically non-decreasing because `ru_maxrss` is a lifetime peak), `rss_growth_mb` (delta), `flush_count`, `flush_total_s`, `flush_max_s` (per-batch upsert+embed timing).
- `last_ingestion_failure` -- set when the most recent worker exited non-zero, printed no metrics line, or was killed by
  the watchdog. Fields: `completed_at`, `exit_code` and `reason`. A watchdog kill has a `reason` that names the limit:
  "exceeded the …s total timeout" or "stalled: no output for …s" (see *Ingestion limits* below).
- `last_stats` -- per-source counts from the last cycle.
- `ingestion_running` -- whether a cycle is in flight now.
- `current_progress` -- live progress for the in-flight ingestion cycle, or `null` when no cycle is running. The webapp polls this to render the "Scan Now" banner. Possible shapes:
  - `{"phase": "starting"}` -- worker subprocess is spawning.
  - `{"phase": "syncing"}` -- syncing all sources (git fetch/pull).
  - `{"phase": "discovery_done", "total_docs": N, "sources_changed": M, "sources_total": K}` -- the discovery pass has finished walking files and computing hashes; `N` is the number of documents that need re-embedding.
  - `{"phase": "processing", "current": X, "total": N, "source": "...", "doc": "..."}` -- emitted before each individual file is parsed, chunked, and upserted. `current` advances 1..N across all sources.
- `chat_model_valid` -- `false` if the startup probe was refused: the configured `DOCSERVER_CHAT_MODEL` does not exist (404), or the API key is invalid or lacks permission (401/403). When `false`, both `/api/chat` and `/api/chat/stream` short-circuit with HTTP 503. Other API errors and network errors count as transient and leave it `true`. The probe is skipped if `ANTHROPIC_API_KEY` is unset, leaving this field `true`. A bad key never stops the server from starting.
- `chat_model_error` -- the Anthropic error message that caused the probe to fail, or `null`.
- `chat_available` -- `chat_model_valid` and a non-empty `ANTHROPIC_API_KEY`. The webapp uses it to turn its chat UI off.
- `search` -- search health since the process started: `searches` and `degraded_searches` counters,
  `last_search_at`, `last_search_degraded`, and the most recent degraded search's `last_degraded_at`,
  `last_degraded_stages` (`embed`, `dense`, `bm25`, `rerank`) and `last_errors` (stage → message). The
  `last_degraded_*` fields outlive a later healthy search.

Returns **503** with `{"status": "error"}` if the knowledge base is unreachable.

The `ingestion_status` MCP tool reports the same ingestion fields (`ingestion_running`, `last_ingestion`,
`last_ingestion_failure`, `current_progress`) next to per-source counts.

### Rescan Endpoint

`POST /rescan` (port `8080` inside the docserver container) starts an ingestion cycle in the background without
waiting for the next poll interval, and returns at once. It needs private scope, so run it from inside the container.
Optional query parameters:

- `?source=name` -- rescan one source.
- `?force=true` -- re-embed every file, even unchanged ones.

```bash
# Rescan all sources (production container name. Locally: unified-documentation-server)
docker exec documentation-server curl -s -X POST localhost:8080/rescan

# Rescan a single source, re-embedding every file
docker exec documentation-server curl -s -X POST "localhost:8080/rescan?source=SRE%20documentation&force=true"
```

Responses:

- **200** `{"status": "started", "force": false, "sources": "all"}` (`sources` is a list when `?source` is set).
  `/rescan` does not check the name: an unknown `?source` starts a cycle that indexes nothing. The `reindex` tool
  rejects an unknown name.
- **409** `{"status": "already_running"}` when a cycle is already in flight, whoever started it.
- **403** `{"error": "Rescanning sources is not available in the public demo: ..."}` in public scope.
- **500** `{"status": "error"}` when the cycle could not be started.

The cycle's result lands in `/health` (`last_ingestion`, `last_ingestion_failure`, `last_stats`), and the `rescan` log
event carries `duration_ms` and `stats` once the cycle ends. The `reindex` MCP tool uses the same path.

### Docker Health Check

The Dockerfile configures a health check against `/health`:

- Interval: 30s
- Timeout: 10s
- Start period: 60s (the embedding model is now baked into the image at build time so cold start no longer downloads it)
- Retries: 3

### Logging

Logs are structured JSON to stdout by default, suitable for Docker log collection. Each line includes `timestamp`, `level`, `logger`, `message`, and optional structured fields.

Configure with environment variables:

- `DOCSERVER_LOG_FORMAT` -- `json` (default) or `text`
- `DOCSERVER_LOG_LEVEL` -- `INFO` (default), `DEBUG`, `WARNING`, etc.

Key log events (filter with `grep '"event":'`):

| Event | Extra Fields | Description |
|-------|-------------|-------------|
| `config` | `source` | Config file loaded, each source configured |
| `kb_init` | -- | SQLite and ChromaDB initialization |
| `created_at_utc_backfill` / `created_at_utc_unparseable` | `updated`, `unparseable` | At init, `created_at` values not yet UTC were converted to `+00:00` (INFO when any row was a candidate, DEBUG otherwise). The warning names up to ten rows whose value is not ISO 8601; they are left as they are |
| `doc_types_config_missing` / `doc_types_config_is_directory` / `doc_types_config_alt_extension` | `path` | No `document-types.yml` (defaults apply), a directory in its place (defaults apply), or the `.yaml` sibling used instead |
| `doc_types_chroma_dirty` | -- | The doc-type sync to Chroma failed during a backfill. The server set the `meta` flag `doc_types_chroma_dirty=1` and did not record the rules hash, so the next start reconciles |
| `doc_types_chroma_sync_failed` | -- | A batch of Chroma type updates failed (traceback attached) |
| `doc_types_chroma_reconciled` | `fixed` | The startup reconcile paged through Chroma and fixed `fixed` chunks whose `type` differed from SQLite |
| `doc_types_chroma_reconcile_failed` | -- | The reconcile failed; the flag stays set and the next start tries again |
| `chat_model_probe_ok` / `chat_model_probe_skipped` | `model` | The startup chat probe passed, or was skipped because `ANTHROPIC_API_KEY` is empty |
| `chat_model_probe_failed` | `model` | The chat model does not exist (404); chat is off |
| `chat_model_probe_auth_failed` | `model`, `status_code` | The key was refused (401/403); chat is off |
| `chat_model_probe_api_error` / `chat_model_probe_network_error` | `model` | Another API error or no connection; treated as transient, chat stays on |
| `startup` | -- | Server started with poll interval and data dir |
| `model_cached` | -- | Embedding model loaded from persistent cache |
| `model_download_start/done` | -- | Embedding model being downloaded |
| `ingestion_start` | `sources` | Ingestion cycle beginning |
| `sync_start` / `sync_done` | `source`, `changed` | Git sync per source |
| `sync_unchanged` | `source`, `head` | Sync found no new commits (logs HEAD sha for diagnosis) |
| `skip_unchanged` | `source`, `head` | Remote source's HEAD equals the last fully indexed commit (the resume marker) and the source has documents, so the file walk was skipped. Local sources never emit this event. |
| `indexed_head_recorded` | `source`, `head` | A remote source's walk finished with no write errors, so the ingester recorded its HEAD as fully indexed (see *Resuming an interrupted cycle*) |
| `fetch_info` | `source` | Per-ref fetch results with flags (HEAD_UPTODATE, FAST_FORWARD, etc.) |
| `origin_url_update` | `source` | Clone's origin URL was updated to match current config (e.g., after token rotation) |
| `clone_start` / `clone_done` | `source` | First-time clone of remote repo |
| `clone_error` | `source`, `branch`, `path` (not after a re-clone) | Clone failed (URL, auth, branch, network, or disk issue) |
| `sync_error` | `source` | A source's sync failed in an unexpected way; the other sources continue |
| `parse_error` | `source` | A file could not be parsed; it is skipped (a read error keeps its old copy) |
| `ingestion_error` | `source` | A source failed during ingestion; the other sources continue |
| `repo_path_missing` | `source`, `path` | Repo directory does not exist (mount missing or clone failed) |
| `repo_path_not_dir` | `source`, `path` | Repo path exists but is not a directory |
| `local_path_missing` | `source`, `path`, `parent_exists` | Local source path not found, with parent dir check |
| `local_path_not_dir` | `source`, `path` | Local source path is not a directory |
| `invalid_clone` | `source`, `path` | Clone directory exists but is not a valid git repo. The ingester deletes it and clones again in the same cycle |
| `unsafe_clone_path` | `source` | The clone path does not sit directly inside `<data_dir>/clones/`, so the ingester refuses to touch it. Config loading rejects such names first (see *Source names*) |
| `remote_head_unreadable` | `source` | A remote clone synced but its HEAD cannot be read. The source is skipped for this cycle and counted as an error; its documents stay in the index |
| `fetch_error` | `source`, `branch`, `path` | Fetch or reset failed (network, auth, branch, or corruption) |
| `corrupt_head` | `source`, `path` | HEAD unreadable due to corrupt refs — clone will be deleted and re-cloned |
| `no_files_matched` | `source`, `path`, `patterns`, `top_level_contents`, `found_doc_dirs` | Detailed diagnostics when glob patterns match nothing |
| `files_excluded` | `source`, `excluded_count` | Files removed by `exclude_patterns` |
| `files_found` | `source`, `file_count` | Files matched by glob patterns |
| `indexing_file` | `source`, `doc_id`, `change_type`, `chunks`, `progress` | Per-file progress: `[3/24] Indexing new file 'docs/setup.md' (5 chunks)` |
| `skip_summary` | `source`, `processed`, `skipped` | Summary after file loop: how many processed vs skipped |
| `ingestion_source_done` | `source`, `stats` | Per-source completion with new/modified/skipped/deleted/error counts |
| `rename_detected` | `old_name`, `new_name` | Source rename detected via URL matching |
| `rename_clone_dir` | `old_path`, `new_path` | Clone directory renamed for migrated source |
| `orphan_cleanup` | `source`, `deleted` | Orphaned source removed from KB (source removed from config) |
| `orphan_cleanup_dir` | `path` | Orphaned clone directory removed |
| `ingestion_done` | `stats` | Full cycle completion |
| `search` | `duration_ms`, `embed_ms`, `dense_ms`, `bm25_ms`, `fuse_ms`, `rerank_ms`, `slot_wait_ms`, `total_ms`, `dense_n`, `bm25_n`, `l1_n`, `embed_cold`, `rerank_cold`, `degraded`, `ingestion_running`, `rss_mb`, `swap_mb`, `caller` | One search from the `search_docs` MCP tool (`caller="mcp"`) or the chat agent's tool (`caller="chat"`). Count MCP searches with `caller="mcp"`. `*_ms` time each stage, `*_n` count each leg's candidates, `*_cold` mark a model loaded by this search, and `degraded` lists stages that failed. `slot_wait_ms` is the time the query embedding and the rerank waited for `INFERENCE_SLOT`, summed, without the work itself. `embed_ms` and `rerank_ms` still include that wait, so their compute is `embed_ms + rerank_ms - slot_wait_ms`. `l1_n` is the chunks reranked: 30 for `caller="chat"` by default (`DOCSERVER_CHAT_RERANK_CANDIDATES`), 40 for MCP. `rss_mb` and `swap_mb` come from `/proc/self/status` and are null off Linux |
| `api_search` | same as `search` | One `/api/search` request (the webapp's search box), with `caller="api"` |
| `search_abandoned` | `stage`, `where`, `duration_ms`, `slot_wait_ms` | An `/api/search` whose client disconnected stopped at `stage`, before any more model work: `gate` (just admitted by the public search gate), `embed` (before the query embedding), `embed_slot` (on getting `INFERENCE_SLOT` for it), `rerank` (before the rerank) or `rerank_slot` (on getting the slot for it). It returns no results, logs no `api_search` line and is not counted in `/health` → `search`. `duration_ms` runs from the request to the stop |
| `disconnect_watch_failed` | -- | `/api/search` could not ask the server whether its client is still connected (traceback attached). That search runs to the end |
| `embed_failed` / `dense_search_failed` / `bm25_search_failed` / `reranker_failed` | -- | One search stage failed; the search continues without it and lists the stage in `degraded` |
| `mcp_tool_call` | `tool`, `duration_ms`, `ok`, `error_type` | One MCP tool call. INFO on success, WARNING on failure. A call the client cancels logs `ok=false`, `error_type=CancelledError` |
| `reindex` / `rescan` | `duration_ms`, `stats` | A cycle started by the `reindex` MCP tool or `POST /rescan` finished. Logged when the background cycle ends, not when the call returns |
| `reindex_noop_already_running` / `rescan_noop_already_running` | `force`, `sources` | The trigger found a cycle already in flight and started nothing |
| `reindex_skipped_overlap` / `rescan_skipped_overlap` | -- | Another cycle started between the pre-check and the spawn; this trigger did nothing |
| `reindex_timeout` / `rescan_timeout` | -- | The triggered cycle's worker was killed by the watchdog |
| `reindex_failed` / `rescan_failed` | -- | The triggered cycle failed for another reason (traceback attached) |
| `supervisor_start` | `interval`, `timeout_s`, `stall_s` | The supervisor's schedule at startup, with the active ingestion limits (`0` = off) |
| `supervisor_disabled` | -- | `DOCSERVER_POLL_INTERVAL=0` and `DOCSERVER_INGEST_ON_START=0`: no automatic cycles; `/rescan` and `reindex` still work |
| `ingest_stalled` | `stall_s` | The watchdog killed a worker that printed nothing for `DOCSERVER_INGEST_STALL_TIMEOUT` seconds |
| `supervisor_kill_worker` | -- | `stop()` killed a running worker at shutdown |
| `ingestion_cycle_metrics` | -- | The worker's per-cycle duration, RSS and flush timings, copied into `/health` → `last_ingestion` |
| `supervisor_timeout` | -- | The watchdog killed a worker at the total limit. With `cycle_completed: true` the cycle had already finished and counts as a success |
| `chat_request` | `conversation_id`, `model`, `history_len` | Chat endpoint called (includes user message preview) |
| `chat_complete` | `conversation_id`, `iterations`, `tool_call_count`, `reply_len`, `stop_reason`, `duration_ms` | Chat request finished |
| `chat_stream_request` | `conversation_id`, `model`, `history_len` | SSE streaming chat started |
| `chat_stream_complete` | `conversation_id`, `iterations`, `tool_call_count`, `reply_len`, `stop_reason`, `duration_ms` | SSE streaming chat finished |
| `chat_tool_call` | `tool`, `duration_ms`, `result_len` | Individual tool execution during chat (includes timing) |
| `chat_round_cap` | `iterations`, `max_tool_iterations`, `stream` | The model's last allowed tool round ran, so the next call was made with `tool_choice` `none` and a text block asking for the answer |
| `chat_token_usage` | `iteration` | Token counts per Anthropic API call (input, output, cache) |
| `chat_rate_limit` | -- | Anthropic rate limit hit during chat |
| `chat_rejected_misconfigured` | -- | A chat request got 503 because the startup probe turned chat off |
| `conversation_create` | `conversation_id` | New conversation persisted |
| `config_invalid` | -- | A setting cannot work, for example `enforce` without a team domain. The server exits. The message names the setting and the fix |
| `access_config` | `access_mode` | At startup: the mode, the team domain, the number of AUDs, the service-token names, whether the proxy secret is set and the number of public sources |
| `access_decision` | `mode`, `kind`, `label`, `reason`, `would_be_scope`, `granted_scope`, `path`, `method`, `peer`, `client_ip` | One per request. `kind` is `user_jwt`, `service_jwt`, `bearer`, `loopback`, `anonymous`, `invalid_jwt`, `invalid_bearer` or `unchecked` (`off` mode). `label` is `user`, `service`, a service-token name, `loopback`, `anonymous` or `off`. INFO, but DEBUG for `/health` and in `off` mode. Never holds a token, an email or the proxy secret |
| `access_jwks_failed` | `reason` | The Access signing keys could not be fetched. JWTs fail (public scope under `enforce`) until a fetch succeeds, retried at most once a minute |
| `access_verify_error` | -- | JWT verification raised an unexpected error. The request counts as unverified |
| `public_chat_limited` | `reason`, `client_ip`, `retry_after_seconds` | A public chat got 429: `visitor_hourly` or `daily_total` |
| `public_search_busy` | `where` | A public search got 429 (REST) or an error result (MCP) because the public search gate was full |
| `public_chat_model_probe_ok` / `_skipped` / `_failed` / `_error` | `model` | The startup probe of `DOCSERVER_PUBLIC_CHAT_MODEL`, run when it differs from `DOCSERVER_CHAT_MODEL`. A failure is a warning: private chat stays on, public chats fail until the model is fixed |

Credentials in source URLs are redacted in all log output (`https://<redacted>@...`).

Docker log rotation is configured in `docker-compose.yml`: 3 files, 10MB max each.

## Source Sync Model

The server is a **read-only observer** — it never modifies source files.

Sources are classified as **remote** or **local** automatically based on the path. Git URLs (`https://`, `git@`, `ssh://`, `git://`, or paths ending in `.git`) are remote; everything else is local.

### Remote sources

Remote repos are cloned into `<data_dir>/clones/<source_name>` — a disposable copy owned by the server. On each poll cycle the server runs `git fetch` + `git reset --hard origin/<branch>` on this clone to guarantee it matches the remote exactly. This is safe because the clone is never used as a working directory.

### Local sources

Local sources are read directly from the configured path. **No git commands are ever run on local sources** — no fetch, no reset, no checkout. The server treats the directory as a plain filesystem tree regardless of whether it contains a `.git` directory.

Change detection for local sources relies entirely on content-hash comparison during ingestion: each file's SHA-256 hash is compared against the previously indexed hash, and only files with changed content are re-indexed.

This design ensures the server can never destroy uncommitted work in a local repository.

### Resuming an interrupted cycle

Each remote clone records the last commit it indexed in full, in `<data_dir>/clones/<source>/.git/docserver-indexed-head`.
The ingester writes it only after a walk that had no write errors. On the next cycle a remote source skips its file
walk (`skip_unchanged`) only when its HEAD equals that commit and the index holds documents for it. Otherwise it walks
again, which is cheap: unchanged files are only hashed, not re-embedded.

So a cycle that dies part-way (a watchdog kill, an OOM, a restart) resumes on the next cycle with no new push needed. A
clone without the file, such as one made before this existed, walks once and then records it. Deleting the file is safe.

Within a walk, the ingester writes a file's chunks before its parent row, and holds back a parent whose chunks failed.
The parent's content hash is what lets the next cycle skip a file, so a file is never marked done without its chunks.

### Ingestion limits

The supervisor runs each cycle in a worker subprocess and kills it when either limit fires:

| Variable | YAML key | Default | Limit |
| --- | --- | --- | --- |
| `DOCSERVER_INGEST_TIMEOUT` | `ingest_timeout` | `3600` | Total seconds one worker may run |
| `DOCSERVER_INGEST_STALL_TIMEOUT` | `ingest_stall_timeout` | `300` | Seconds a worker may print no output line |

- The env var wins over the YAML key, and an empty env var counts as unset. A value must be a finite number `>= 0`;
  anything else stops the server at startup with an error that names the setting. `0` disables that limit.
- The stall clock pauses while the worker syncs (git clone or fetch print nothing for a long time on a large repo), and
  restarts once the worker reports discovery. The total limit always applies.
- A kill takes the worker's whole process group, including any `git` child.
- A killed cycle sets `last_ingestion_failure` in `/health`; the reason names the limit. A stall also logs
  `ingest_stalled`. A worker killed after it had already reported its result counts as a success.
- The next cycle resumes the work (see above), so a long first load finishes over several cycles even when one cycle
  cannot hold it.

### Source names

A source name becomes a directory under `<data_dir>/clones/`, so config loading rejects any name that is empty, `.`,
`..`, or contains `/` or `\`. The server does not start with such a name in `sources.yaml`.

## Troubleshooting

### Failed ingestion

Check logs for these messages:

- `"Failed to parse"` -- A markdown file could not be parsed. The file is skipped but other files continue.
- `"Failed to fetch"` -- A git fetch or reset failed for a remote source. The log includes the redacted URL, branch, and clone directory, plus a list of possible causes (network, auth, branch deleted, etc.). Remote clones use `fetch` + `reset --hard` (not `pull`) so the clone always matches the remote exactly. **Local sources are never modified** — the server reads local files as-is without running any git commands.
- `"Failed to clone"` -- Initial clone of a remote repo failed. The empty clone directory is automatically removed so the next ingestion cycle retries. The log lists possible causes: bad URL, expired credentials, nonexistent branch, network issues, disk space.
- `"Unexpected error syncing"` -- Catch-all for other sync failures. Includes the source path, remote flag, and branch.

Each source is ingested independently. One source failing does not block others.

### Remote repo not cloning

If a clone directory exists but is not a valid git repository (an interrupted clone, say), the ingester logs
`invalid_clone`, deletes the directory and clones again in the same cycle. A failed clone removes its directory, so the
next cycle retries. If a clone keeps failing, the `clone_error` event names the cause; to start from scratch by hand:

```bash
docker exec unified-documentation-server rm -rf "/data/clones/<source name>"
```

### No files found for a source

If a source syncs successfully but finds no matching files, the logs provide detailed diagnostics:

- The exact directory that was searched
- Which glob patterns were tried and how many files each matched
- A listing of the top-level directory contents (so you can see what's actually there)
- Whether common documentation directories (`docs/`, `doc/`, `wiki/`, etc.) exist
- Suggested fixes (e.g., updating patterns to `docs/**/*.md` if a `docs/` directory was found)

Common causes:

- **Wrong glob patterns:** The default pattern `**/*.md` searches the repo root recursively. If docs are in a subdirectory, use `docs/**/*.md` instead.
- **Mount not working:** For local sources, the directory may not be mounted into the container. The log checks whether the parent directory exists to help distinguish "wrong path" from "mount missing entirely".
- **Empty repo:** The repo was cloned but contains no markdown files.

### Changes not being picked up from remote repos

If you push changes to a source repo but the docserver logs keep showing `"All N file(s) unchanged"`, check these things in order:

1. **Check the `fetch_info` log.** After each sync, the server now logs per-ref fetch results. Look for:
   - `HEAD_UPTODATE` -- the remote truly has no new commits (your push may not have landed yet, or you pushed to a different branch than the one configured in `sources.yaml`)
   - `FAST_FORWARD` -- new commits were fetched and the clone was updated. If you see this but files are still "unchanged", the content hash comparison is working correctly and the file content hasn't changed.
   - No `fetch_info` log at all -- the fetch returned no info, which can indicate a connectivity or authentication issue that didn't raise an exception.

2. **Check the HEAD sha.** The `sync_unchanged` event now logs `HEAD=<sha>`. Compare this against the latest commit on your remote branch. If they don't match, the fetch isn't picking up your changes.

3. **Check the `origin_url_update` event.** If you rotated a token or changed a source URL in `sources.yaml`, the server now automatically updates the clone's origin URL. Look for this log to confirm the URL was updated. Without this fix, clones on the Docker volume would keep using the stale URL from the original clone.

4. **Check the branch name.** Ensure the `branch` field in `sources.yaml` matches the branch you're pushing to. The default is `main`. If your repo uses `master` or another default branch, you need to specify it explicitly.

5. **Force a fresh clone.** If the clone on the Docker volume is in a bad state, delete it and let the next cycle re-clone:
   ```bash
   docker exec unified-documentation-server rm -rf "/data/clones/<source-name>"
   ```
   The next ingestion cycle (within 30 minutes by default — see `DOCSERVER_POLL_INTERVAL`) will re-clone and re-index.

### Search returns no results

1. Hit the health endpoint and check `total_chunks`. If 0, no documents have been indexed.
2. Verify `config/sources.yaml` has sources configured and paths are correct.
3. The first ingestion runs on startup (unless `DOCSERVER_INGEST_ON_START=0`) -- if the container just started, wait for the start period (up to 60s) and check again.
4. Check logs for ingestion errors on the source you expect results from.
5. Look for `no_files_matched` events which include directory contents and pattern diagnostics.
6. **Top result doesn't contain the literal query string?** That's not necessarily a bug. The hybrid search pipeline runs BM25 and dense in parallel, fused with RRF, then reranked. If the source you filtered by has zero chunks containing the literal token, BM25 contributes nothing and the dense leg returns its nearest semantic neighbours — none of which need to contain the literal string. Check directly with: `docker exec unified-documentation-server python3 -c 'import sqlite3; print(sqlite3.connect("/data/documents.db").execute("SELECT COUNT(*) FROM chunks_fts WHERE source=? AND chunks_fts MATCH ?", ("SOURCE_NAME", "TOKEN")).fetchone()[0])'`. If the count is 0, the source genuinely lacks that term.

### Search reports degraded

`/health` → `search.last_degraded_stages` names the failed stages and `search.last_errors` the errors; `search_docs`
says the same in its first line, and `/api/search` in `X-Search-Degraded`. Grep the logs for the matching event:

- `embed` → `embed_failed`: the query embedder could not load or run (check memory and `DOCSERVER_MODEL_DIR`).
- `dense` → `dense_search_failed`: the Chroma lookup failed (check `chroma_alive` and the sidecar's logs).
- `bm25` → `bm25_search_failed`: the FTS5 query failed (check the SQLite volume).
- `rerank` → `reranker_failed`: the cross-encoder could not load or run; results fall back to the L1 order.

The status returns to `healthy` 15 minutes after the last degraded search, or sooner once a search succeeds.

### Container OOM during search

If `docker events --filter event=oom` shows OOM kills coinciding with `/api/search` requests:

1. Confirm `mem_limit` is **at least 1024 MB** in both `docker-compose.yml` *and* the prod compose at `/srv/infra/docker-compose.yml` on infra. Both ONNX models (mpnet ~110 MB + reranker ~85 MB) plus their transient activation tensors need more than 768 MB.
2. If memory is at 1024 MB and OOMs persist: reduce `_RERANK_BATCH_SIZE` in `src/docserver/reranker.py` (default 8). Smaller batch = lower transient activation memory.
3. If the ingestion subprocess is running concurrently with a search, peak memory can exceed the cgroup. Adjust `DOCSERVER_POLL_INTERVAL` to make this collision rarer if you cannot raise the cap.
4. The `search` and `api_search` log lines carry `rss_mb`, `swap_mb` and `ingestion_running`, so a grep for the last
   searches before the kill shows whether a cycle was running and how large the process had grown.

### Container shows as unhealthy

The Docker health check calls `GET /health`. A 503 response or connection failure triggers unhealthy status.

Common causes:

- The `/data` volume is not mounted or not writable. Verify the `docserver-data` volume exists and the container user (UID 1000) has write access.
- The server failed to start. Check container logs with `docker logs unified-documentation-server`.
- The server is still booting. The start period is 60s to allow Python init, KB open, and the first MCP server bind.

### Large files skipped

Files over 5MB are skipped during ingestion. A warning is logged with the file path and size. This is intentional to avoid excessive memory usage during parsing and embedding.

## Backup and Restore

Persistent data is split across **two** Docker volumes since the chroma sidecar split (WU6):

| Volume           | Mounted at                       | Contents                                                                                                                                                                                 |
| ---------------- | -------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `docserver-data` | `/data` in docserver             | `documents.db` (SQLite metadata, WAL mode, rebuildable), `conversations.db` and `bookmarks.db` (irreplaceable), `clones/` (git working trees), `models/` (cached ONNX model, ~110 MB) |
| `chroma-data`    | `/chroma-data` in chroma sidecar | ChromaDB vector store (chunk text + embeddings)                                                                                                                                          |

A complete backup needs both volumes — backing up only `docserver-data` will leave you without the embeddings on
restore, forcing a full re-index of every document. `conversations.db` and `bookmarks.db` cannot be rebuilt at all, so
back them up before any deploy that migrates or rewrites rows.

### Backup

```bash
docker cp unified-documentation-server:/data /backup/docserver-data
docker cp unified-documentation-chroma:/chroma-data /backup/chroma-data
```

`docker cp` of a running server can catch a database mid-write. Stop the stack first (`docker compose stop`), or copy
the databases with SQLite's online backup API, which gives a consistent copy while the server runs. In production, on
the infra VM:

```bash
D=~/backups/docserver-$(date -u +%Y%m%dT%H%M%SZ); mkdir -p "$D"
docker exec documentation-server python -c '
import os, sqlite3
from contextlib import closing
os.makedirs("/tmp/bk", exist_ok=True)
for n in ("conversations.db", "bookmarks.db", "documents.db"):
    with closing(sqlite3.connect(f"/data/{n}")) as src, closing(sqlite3.connect(f"/tmp/bk/{n}")) as dst:
        src.backup(dst)
        print(n, dst.execute("PRAGMA integrity_check").fetchone()[0])
'
docker cp documentation-server:/tmp/bk/. "$D"/ && docker exec documentation-server rm -rf /tmp/bk
```

Each database should print `ok`. The copies land in `~/backups/` on the VM; delete them once the deploy has settled.

### Restore

Stop the stack, restore both volumes, then start. Compose prefixes volume names with the project name, which is the
folder name (`server`) unless `COMPOSE_PROJECT_NAME` is set; `docker volume ls` shows the real names.

```bash
docker compose down
docker run --rm -v server_docserver-data:/data \
  -v /backup/docserver-data:/backup busybox sh -c 'cp -a /backup/. /data/'
docker run --rm -v server_chroma-data:/chroma-data \
  -v /backup/chroma-data:/backup busybox sh -c 'cp -a /backup/. /chroma-data/'
docker compose up -d
```

### Full rebuild

All data is rebuildable from source repositories. Deleting both volumes and restarting will re-clone every source and
re-index every document from scratch. Takes longer than restoring a backup but needs no backup files.

```bash
docker compose down -v   # removes both volumes
docker compose up -d     # rebuilds from source repos on the next ingestion cycle
```

If only the chroma store is corrupted (e.g. after a Chroma major upgrade with an incompatible on-disk format), you can
nuke just that volume and the SQLite metadata will tell the worker to re-embed every chunk:

```bash
docker compose down
docker volume rm server_chroma-data
docker compose up -d
```

## Resource Usage

Split across the three compose services since WU6:

| Service     | Typical RSS                                   | `mem_limit` | Notes                                                 |
|-------------|-----------------------------------------------|-------------|-------------------------------------------------------|
| `docserver` | ~50–80 MB before the first search; both ONNX models (~200 MB) once searches run | 1024 MB | Spawns the ingestion worker per cycle. Loads the query embedder and the reranker on first search. |
| ingestion worker (transient subprocess of docserver) | typically ~350 MB; can spike past 1 GB on large content cycles, 0 between | shares the docserver container's cgroup | Loads the ONNX model on every cycle, exits when done — RSS returns to the OS. When the cgroup limit fires, Docker's OOM killer picks the worker (highest RSS) cleanly, leaving the server process alive. |
| `chroma`    | ~50–100 MB depending on index size            | 256 MB      | Stateless above its `/chroma-data` volume.            |
| `documentation-webapp` | ~50 MB                              | 192 MB      | Stateless SvelteKit proxy; per-request only.          |

Disk: ~100 MB per 10K documents (mostly embeddings in `chroma-data`).

CPU: low at idle; spikes during ingestion (embedding generation in the worker subprocess). The worker runs at `nice
+10` by default (`DOCSERVER_INGEST_NICE`) so it yields to the docserver's request handlers on a contended core.

Log rotation: 3 files of 10 MB max for the docserver, 3 × 5 MB for chroma + webapp (configured per service in
`docker-compose.yml`).

### Concurrency and memory

- MCP tool bodies and the blocking REST routes (`/health`, `/api/search`, `/api/tree`, ...) run on worker threads
  (`asyncio.to_thread`), so one slow search does not stall other requests or `/health`.
- `INFERENCE_SLOT` (`embedding.py`) lets one ONNX forward pass run at a time across both models, the query embedder and
  the reranker. Concurrent searches queue for it, so activation memory never stacks up.
- `/api/search` asks about every 100 ms whether its client is still connected. A search whose client has gone (a
  superseded type-ahead search the webapp aborted, or a caller that timed out) stops at its next check and runs no more
  model work, so it gives up its place at the public gate and in the `INFERENCE_SLOT` queue. The checks sit after the
  public gate admits the search, before the query embedding, on getting the slot for it, before the rerank and on
  getting the slot for it. It logs `search_abandoned`. MCP and chat searches have no such check.
- Each model has its own load lock, so two first searches load a model once.
- A client that drops a slow MCP call cancels the handler, but the worker thread runs its body to the end. The
  `mcp_tool_call` event logs it with `ok=false` and `error_type=CancelledError`.

### Memory reclaim

Before WU6 the docserver process ran ingestion on a thread, so it accumulated glibc-arena pages over hours.
`Ingester._run_once_safe` ran `gc.collect()` and `libc.malloc_trim(0)` after each cycle to flush the arenas back to
the kernel, and that path still exists for tests that exercise the in-process `Ingester` directly.

In production it is mostly redundant: the ingestion worker is a fresh subprocess per cycle, so its entire heap is
returned to the OS on exit. The docserver itself does not allocate at ingestion-cycle scale, so its RSS stays close to
its tens-of-megabytes steady state without help.

If you ever see the **docserver** RSS climb unbounded over hours, that is now a regression rather than expected — open
a bug.

## Configuration Changes

### Changing sources

Compose mounts the whole `config/` folder read-only at `/config`. It holds `sources.yaml` (required; start from
`config/sources.example.yaml`) and, optionally, `document-types.yml` (start from `config/document-types.example.yml`).
Mounting the folder means a missing `document-types.yml` stays missing. A single-file bind mount of a missing file
made Docker create a directory in its place; if `config/document-types.yml` is an empty directory from that time,
remove it with `rmdir`.

Edit `config/sources.yaml` and restart the container:

```bash
docker compose restart docserver
```

The `reindex` MCP tool and `/rescan` only see sources that were loaded at startup, and `reindex` returns an error for a
name that is not configured. Adding a new source requires a restart so the config is reloaded. Editing
`document-types.yml` and restarting reclassifies every existing doc once.

Unchanged files are skipped during ingestion (compared by SHA-256 content hash), so restarts and re-indexes are fast when nothing has changed — even after a fresh clone where filesystem mtimes are reset.

When a source is removed from the config, the next full ingestion cycle automatically cleans up the old source's KB entries and clone directory. When a source is **renamed** (same repo URL, different name), the ingester detects this via URL matching and migrates the data in-place — preserving existing embeddings, clone directories, and content hashes — so no re-cloning or re-embedding is needed.

### Private repositories

Source paths in `sources.yaml` support `${VAR}` environment variable expansion. Use this to authenticate with private repos without hardcoding tokens:

```yaml
sources:
  - name: "private-repo"
    path: "https://${GITHUB_TOKEN}@github.com/user/repo.git"
    branch: "main"
```

Pass the token to the container via `docker-compose.yml`:

```yaml
environment:
  - GITHUB_TOKEN=${GITHUB_TOKEN}
```

And set the actual value in your `.env` file. The token needs **Contents: Read-only** permission on the target repository (use a fine-grained GitHub PAT).

If a referenced environment variable is not set, the server will raise an error at startup.

### Environment variables

Set in `docker-compose.yml` under `environment`, or in a `.env` file alongside `docker-compose.yml`.

| Variable | Default | Description |
|----------|---------|-------------|
| `DOCSERVER_POLL_INTERVAL` | `1800` | How often (in seconds) the server polls sources for changes. Each cycle syncs remote repos (git fetch) and checks local directories for modified files. Remote sources whose HEAD did not advance skip the file walk entirely (logged as `skip_unchanged`), so idle cycles are cheap. Default is 1800 (30 minutes). **Set to `0` (or any value ≤ 0) to disable recurring polling entirely** — combine with `DOCSERVER_INGEST_ON_START=0` for a no-ingest "serve the persisted corpus" mode (see *Fast local development* below). |
| `DOCSERVER_INGEST_ON_START` | `true` | Whether to run an ingestion cycle immediately on server startup. Default `true` (production behaviour). Set to `0`/`false`/`no`/`off` to skip the boot cycle; the server then serves whatever is already in the persisted store and only ingests when polled (or never, if `DOCSERVER_POLL_INTERVAL=0`). `/rescan` always works regardless of this setting. |
| `DOCSERVER_DATA_DIR` | `/data` | Root directory for all persistent data: SQLite database, ChromaDB vector store, git clones of remote repos, and cached embedding model. Mount a Docker volume here. |
| `DOCSERVER_CONFIG` | `/config/sources.yaml` | Path to the YAML config file that defines which repositories to index. Mount your config file to this path. |
| `DOCSERVER_HOST` | `0.0.0.0` | Server bind address. Default binds to all interfaces inside the container. |
| `DOCSERVER_PORT` | `8080` | Server listen port (inside the container). Map to a host port in `docker-compose.yml`. |
| `DOCSERVER_LOG_FORMAT` | `json` | Log output format: `json` for structured Docker log collection, `text` for human-readable local development. |
| `DOCSERVER_LOG_LEVEL` | `INFO` | Python log level. Set to `DEBUG` for verbose ingestion diagnostics, `WARNING` to reduce noise. |
| `DOCSERVER_CHAT_MODEL` | `claude-opus-4-7` | Anthropic model ID for the chat agent. Defaults to the current latest Opus alias. Anthropic does not publish a `-latest` alias for the Opus 4 family — set this to a specific version-aliased ID (e.g. `claude-opus-4-7`, `claude-opus-4-6`) or a pinned snapshot (e.g. `claude-opus-4-1-20250805`). To switch to a cheaper model, use `claude-sonnet-4-6` or `claude-haiku-4-5`. |
| `DOCSERVER_CHROMA_HOST` | `chroma` (in compose) | Hostname of the Chroma sidecar service. When set, the docserver and ingestion worker connect via `chromadb.HttpClient` instead of opening a `PersistentClient` directly. **Required in production** — two `PersistentClient` instances on the same on-disk path corrupt the store in Chroma 1.5.x. Leave unset for tests, which use `PersistentClient` against a tmp dir. |
| `DOCSERVER_CHROMA_PORT` | `8000` | Port the Chroma sidecar listens on. Matches the `--port` argument to `chroma run`. |
| `DOCSERVER_INGEST_NICE` | `10` (in supervisor) | Nice offset applied at the start of each ingestion worker subprocess. Lower CPU priority than the docserver process, so the request handlers stay responsive on a contended core. Set to `0` to disable. |
| `DOCSERVER_EMBEDDING_BATCH_SIZE` | `8` | Chunks per ONNX forward pass. The transient activation tensor during inference is roughly proportional to `batch_size × seq_len × hidden_dim × num_layers × bytes_per_value`; on the infra VM (Linux x86-64, int8 quantised AVX2 model) we measured peaks of ~430 MB at batch=4, ~580 MB at batch=8, ~750 MB at batch=16, and ~810 MB at batch=32. The default of 8 was sized for the old 768 MB container `mem_limit` (now 1024 MB); raise on hosts with more headroom. Per-chunk inference time is roughly equal across batch=4..16. |
| `DOCSERVER_INGEST_TIMEOUT` | `3600` | Total seconds one ingestion worker may run before the supervisor kills it. YAML key `ingest_timeout`. `0` disables. See *Ingestion limits*. |
| `DOCSERVER_INGEST_STALL_TIMEOUT` | `300` | Seconds a worker may print no output (outside its git sync) before the supervisor kills it. YAML key `ingest_stall_timeout`. `0` disables. See *Ingestion limits*. |
| `DOCSERVER_DOCUMENT_TYPES_CONFIG` | `/config/document-types.yml` | Doc-type classifier rules. When the `.yml` file is missing the server tries its `.yaml` sibling; when neither exists the built-in rules apply (`**/journal/**` → `journal`, `**/prompts/**` → `prompt`, `*.lock` and `.DS_Store` → `not-docs`) and every other doc is `documentation`. A directory at that path (left by an old single-file mount) logs `doc_types_config_is_directory` and falls back to the defaults. |
| `DOCSERVER_MAX_CONVERSATIONS` | `1000` | Chat conversations kept in `conversations.db`; the oldest beyond this are pruned. Invalid values log `conversations_max_invalid` and use the default. |
| `DOCSERVER_MODEL_DIR` | `/data/models/all-mpnet-base-v2` in Docker | Where the query/ingestion embedding model (all-mpnet-base-v2, ONNX) lives. Seeded from the image (`/app/models-cache`) on first start. Local dev falls back to `~/.cache/docserver/onnx_models/all-mpnet-base-v2`. |
| `DOCSERVER_RERANKER_MODEL_DIR` | `/data/models/ms-marco-MiniLM-L6-v2` in Docker | Where the reranker model lives. Seeded from the image (`/app/reranker-cache`) when empty. Local dev falls back to `~/.cache/docserver/onnx_models/ms-marco-MiniLM-L6-v2`. |
| `DOCSERVER_ACCESS_MODE` | `enforce` (`off` in this repo's `docker-compose.yml`) | `off`, `log` or `enforce`. See *Access*. YAML `access_mode`. |
| `DOCSERVER_ACCESS_TEAM_DOMAIN` | unset | The Cloudflare Access team domain, a bare host ending in `.cloudflareaccess.com`. Required by `log` and `enforce`. YAML `access_team_domain`. |
| `DOCSERVER_ACCESS_AUDS` | unset | Comma-separated AUD tags of the Access applications in front of the server. At least one is required by `log` and `enforce`. YAML `access_auds` (a list). |
| `DOCSERVER_SERVICE_TOKENS` | unset | `name:sha256hex,...`: one entry per bearer-token caller, the SHA-256 of its token. YAML `service_tokens` (a name → hash map). |
| `DOCSERVER_PROXY_SECRET` | unset | Shared with the webapp's `DOCS_PROXY_SECRET`. A request carrying it in `X-Docs-Proxy-Secret` has its `X-Docs-Client-IP` used as the client IP. YAML `proxy_secret`. |
| `DOCSERVER_PUBLIC_CHAT_PER_HOUR` | `10` | Public chats one client IP may send in any rolling hour. A whole number of 1 or more. YAML `public_chat_per_hour`. |
| `DOCSERVER_PUBLIC_CHAT_PER_DAY` | `200` | Public chats all visitors together may send per UTC day. A whole number of 1 or more. YAML `public_chat_per_day`. |
| `DOCSERVER_PUBLIC_CHAT_MODEL` | `claude-haiku-5-5` | Anthropic model for public chat. Probed at startup when it differs from `DOCSERVER_CHAT_MODEL`. YAML `public_chat_model`. |
| `DOCSERVER_CHAT_RERANK_CANDIDATES` | `30` | Fused L1 chunks the cross-encoder reranks for the chat agent's `search_docs`. Never fewer than the results the chat asks for, never more than `DOCSERVER_RERANK_CANDIDATES` (40), which MCP and `/api/search` keep. A whole number of 1 or more; `40` restores the old behaviour (ADR 0004, note of 2026-12-16). YAML `chat_rerank_candidates`. |

For each access and public-chat variable the env var wins over the YAML key, and an empty value counts as unset. A
value that cannot work stops the server at startup with `config_invalid`.

Changes to environment variables require a container restart to take effect.

### Fast local development

The default startup behaviour (immediate ingestion cycle, then poll every 30
minutes) is correct for production but expensive for local UI/iteration work:
every `uv run python -m docserver` start loads the ONNX embedding model,
git-fetches every configured remote repo, walks and hashes every doc, and
re-embeds anything whose upstream HEAD moved — repeated on every poll. On a
laptop this spins up the fans for no benefit when you only want to look at the
already-indexed corpus.

Because `DOCSERVER_DATA_DIR` persists across runs, the corpus is already built.
To serve it as-is and skip all automatic ingestion:

```bash
DOCSERVER_DATA_DIR=./local-data \
DOCSERVER_CONFIG=./config/sources.local.yaml \
DOCSERVER_POLL_INTERVAL=0 \
DOCSERVER_INGEST_ON_START=0 \
DOCSERVER_ACCESS_MODE=off \
uv run python -m docserver
```

The server boots immediately and stays cool. When you actually want fresh
docs, POST `/rescan` (see *Rescan Endpoint*) — it runs a one-off cycle
regardless of these settings. The mode the supervisor chose is logged at
startup (`supervisor_disabled` / `supervisor_start`), and the active
`DOCSERVER_INGEST_ON_START` value appears in the startup environment log.

`DOCSERVER_ACCESS_MODE=off` is needed for any local run without Cloudflare Access, the first ingesting run included.
The default, `enforce`, refuses to start without a team domain and an AUD (`config_invalid`). To see the public demo
locally, see *Access* → *Trying public scope locally*.

## Access

Every request, REST and `/mcp` alike, gets one scope, decided by `AccessMiddleware` (`src/docserver/access.py`). Why
it works this way: [ADR 0005](adr/0005-access-model-and-public-scope.md).

### How a request gets its scope

The first identity that checks out wins:

1. **Cloudflare Access JWT** in `Cf-Access-Jwt-Assertion`. RS256 only, signed by a key from
   `https://<team domain>/cdn-cgi/access/certs` (cached an hour, refetched at most once a minute on an unknown key),
   `iss` exactly `https://<team domain>`, `aud` one of `DOCSERVER_ACCESS_AUDS`, and `exp`, `iat`, `nbf` within 60 s.
   A user's token (`email`) logs as `user`, a Cloudflare service token's (`common_name`) as `service`.
2. **Bearer token** in `Authorization: Bearer <token>`, whose SHA-256 matches an entry of `DOCSERVER_SERVICE_TOKENS`.
   Logs as the entry's name.
3. **Loopback peer**, `127.0.0.0/8` or `::1`. Only the socket peer counts (uvicorn runs with `proxy_headers=False`),
   so this is `docker exec ... curl localhost:8080` inside the container. Behind the webapp or cloudflared the peer is
   another host.
4. **Anything else** is `anonymous`. So is a JWT or bearer token that fails, logged with the reason.

The first three get **private** scope: every source, and every write. Anonymous gets **public** scope: only the
sources marked `public: true` in `sources.yaml`, read-only (*Public demo* below). The webapp reads the result from
`GET /api/session`, which returns `{"scope": "private"}` or `{"scope": "public"}`.

### Modes

| `DOCSERVER_ACCESS_MODE` | Checks | Grants | Use |
| --- | --- | --- | --- |
| `off` | nothing | private to everyone | local development. This repo's `docker-compose.yml` defaults to it |
| `log` | every request | private to everyone, and logs the scope each request would get (`would_be_scope`) | the rollout, and rollback |
| `enforce` (default) | every request | what the check says | production |

`log` and `enforce` refuse to start unless `DOCSERVER_ACCESS_TEAM_DOMAIN` and at least one AUD are set. The team
domain is shown in Cloudflare Zero Trust under Settings, and each Access application's AUD tag on its overview page.
List the AUD of every Access application in front of the server: the one for the MCP host and the one for the
webapp's host, whose JWT the webapp forwards.

### Service tokens

LAN callers that cannot get a Cloudflare JWT send a bearer token. The server stores only its SHA-256.

1. Create a token: `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
2. Hash it: `printf %s "$TOKEN" | sha256sum` (`shasum -a 256` on macOS).
3. Add `name:hash` to `DOCSERVER_SERVICE_TOKENS`, comma-separated from the other entries, and restart the server.
   A name is 1 to 64 letters, digits, `.`, `_` or `-`, and labels the caller in `access_decision`.
4. Give the caller the raw token, sent as `Authorization: Bearer <token>`.

**Rotating a token:** replace the hash and restart, then give the caller the new token. Under `enforce` the caller
is public in between. To avoid the gap, add the new hash under a second name, move the caller over, then remove the
old entry.

**Rotating the proxy secret:** change `DOCSERVER_PROXY_SECRET` and the webapp's `DOCS_PROXY_SECRET` together. While
they differ, scope is unaffected, but the server keys public chat limits on the webapp container's address, so every
demo visitor shares one hourly allowance.

In production these values come from the home-server repo (`proxmox-setup`, `documentation/docserver.md` →
*Access*), which also lists each caller and its credential.

### Finding unidentified callers

Every request logs `access_decision`. In `log` mode, a known caller whose line has `"would_be_scope": "public"` would
lose its private sources under `enforce`. On the infra VM:

```bash
docker logs --since 1h documentation-server 2>&1 \
  | grep '"event": "access_decision"' | grep '"would_be_scope": "public"'
```

`peer` names the socket address and `path` the route. `/health` decisions are logged at DEBUG, so they don't show.

### Rollout and rollback

Roll out in this order. Nothing public exists before step 3 is done.

1. Set the server's access settings with `DOCSERVER_ACCESS_MODE=log`, plus the webapp's `DOCS_PROXY_SECRET`, before
   the new image arrives. An image from before this change ignores them. The new one refuses to start without them.
2. Deploy the new image. Watch `access_decision` until every real caller shows `would_be_scope: private` under its
   own label.
3. Switch to `enforce` and firewall the docs ports, so only the tunnel and the listed hosts reach them.
4. Add the public demo route last.

**Rollback:** set `DOCSERVER_ACCESS_MODE=log` and restart the server. Every request is private again, and the log
keeps showing what `enforce` would do.

### Trying public scope locally

A webapp and server on one machine talk over loopback, which is private. To see public scope, run the server in
`enforce` with placeholder Access settings, then call it on the machine's LAN address:

```bash
DOCSERVER_DATA_DIR=./local-data DOCSERVER_CONFIG=./config/sources.local.yaml \
  DOCSERVER_POLL_INTERVAL=0 DOCSERVER_INGEST_ON_START=0 \
  DOCSERVER_ACCESS_MODE=enforce DOCSERVER_ACCESS_TEAM_DOMAIN=placeholder.cloudflareaccess.com \
  DOCSERVER_ACCESS_AUDS=placeholder \
  uv run python -m docserver
```

`curl -s http://<LAN address>:8080/api/session` then returns `{"scope":"public"}`, and `localhost` still returns
`{"scope":"private"}`. Mark a source `public: true` in `sources.local.yaml` to see it in public scope. For the webapp,
set `API_URL=http://<LAN address>:8080` in `webapp/.env`.

### Public demo

Public scope is the demo. With no source marked `public: true` it sees nothing. What it gets:

| Route or tool | In public scope |
| --- | --- |
| `/api/sources/tree`, `/api/sources/{name}/tree`, `/api/tree`, `/api/search`, `/api/documents/…`, `/api/files/…` | public sources only. A private source or doc ID gets the same 404 as one that does not exist |
| MCP `search_docs`, `query_docs`, `get_document`, `list_sources` | the same filter. The MCP `instructions` name no source |
| `/health` | `status`, `chat_available` and each public source's `source`, `repo_url`, `branch` |
| `/rescan`, `/api/bookmarks…`, `/api/conversations…` | 403, "… is not available in the public demo: the demo is read-only and shows only public documentation." |
| MCP `ingestion_status`, `reindex`, `get_bookmarks` | an error result with the same message |
| `/api/chat`, `/api/chat/stream` | the demo chat, below |

The demo chat:

- reads and writes no conversation, and ignores a `conversation_id`
- uses `DOCSERVER_PUBLIC_CHAT_MODEL`, at most 3 tool rounds, no `get_bookmarks` tool, and sends `x-llm-user: demo`
- refuses with 400 a message over 2,000 characters or history over 20,000 characters of text
- allows `DOCSERVER_PUBLIC_CHAT_PER_HOUR` chats per client IP in any rolling hour and `DOCSERVER_PUBLIC_CHAT_PER_DAY`
  across all visitors per UTC day, then answers 429 with `Retry-After` and "The demo chat has reached its limit for
  now: …". The counters live in memory and reset on restart.

Public searches, from any route, tool or the chat, pass a gate before the models: one runs and two wait. A fourth
gets 429 with `Retry-After: 5` on `/api/search`, and an error result from MCP. Private searches skip the gate, so
they queue behind one public search at most.

The client IP is `X-Docs-Client-IP` when the request carries the right `X-Docs-Proxy-Secret`, else the socket peer.
The webapp sets both from `CF-Connecting-IP` (`webapp/docs/architecture.md` → *Identity forwarding*).

## CI/CD

`.github/workflows/server.yml` at the repo root tests and publishes the server image. It runs on pushes and pull
requests to `main` that change `server/**`, `webapp/src/lib/api.ts` (read by the web contract test) or the workflow
itself. Changes to `server/docs/**`, `server/journal/**` or any `*.md` file alone start nothing.

1. **`test`:** `uv sync --group dev --frozen`, `ruff check`, `ruff format --check`, then `pytest -v --cov`.
2. **`publish`** (after `test`, pushes to `main` only): builds the image and pushes it to
   `ghcr.io/johnmathews/unified-documentation-server`, tagged:
   - `latest` -- the most recent build from `main`
   - `sha-<short>` -- the commit, for rollback

The workflow authenticates to `ghcr.io` with the built-in `GITHUB_TOKEN`. The package must grant this repository write
access (package settings, *Manage Actions access*), or the push fails with `permission_denied: write_package`.

Locally, coverage is opt-in: `uv run pytest --cov --cov-report=term-missing`.

## Production deploy

Production runs on the infra VM from a compose file that Ansible renders in the home-server repo:

- **Compose file:** `/srv/infra/docker-compose.yml`, rendered from
  `proxmox-setup/roles/infra_vm/templates/docker-compose.yml.j2`. That template holds the production env vars; change
  or add them there, not by hand on the VM. It does not set `DOCSERVER_INGEST_TIMEOUT` or
  `DOCSERVER_INGEST_STALL_TIMEOUT`, so production runs on the defaults (3600 s and 300 s); add them to the template to
  change either.
- **Services:** `documentation-server` (`unified-documentation-server`), `documentation-webapp`
  (`unified-documentation-webapp`) and `documentation-chroma`. Both docs images run `latest` by default. Neither sets
  a `pull_policy`.
- **Access settings:** since home-server PR #602 (2026-12-11) the server's access variables live in
  `/srv/infra/docserver-access.env`, read only by `documentation-server`, and the webapp's `DOCS_PROXY_SECRET` in
  `/srv/infra/docs-webapp.env`. Its `documentation/docserver.md` → *Access* lists the values' sources and callers.
  Production runs `enforce` since 2026-12-11 (home-server #603), with `:8085` and `:3003` admitting only cloudflared,
  Gatus and Traefik. The public demo is `docs-demo.itsa-pizza.com` (home-server #605): Traefik strips the identity
  headers there, so every demo request is anonymous.
- **Chroma's network:** Chroma 1.x has no auth, so `documentation-chroma` sits only on the internal
  `documentation-chroma` network, which only `documentation-server` shares. The server is also on `infra_default`,
  where the webapp, cloudflared and the SRE tools reach it (#24). Compose prefixes the project name, so on the VM the
  network is `infra_documentation-chroma`, and `docker network inspect` shows it `Internal: true`. The local
  `docker-compose.yml` does the same with a network named `chroma`.
- **Pulls:** the Ansible compose handlers run with `pull: never`. What's Up Docker (WUD) pulls new docs images
  (home-server PR #601, live since 2026-12-11; *Deploying* below).
- **Memory:** production `documentation-server` has `mem_limit: 2048m` and `mem_reservation: 512m` (raised from 1024m
  on 2026-12-10, home-server PR #593, issue #23). The local `docker-compose.yml` keeps 1024m.
- **Sources:** production indexes this repo as two sources, split by folder: `unified-documentation-server` reads
  `server/**/*.md`, root `*.md`, `docs/` and `journal/`; `unified-documentation-web-app` reads `webapp/**/*.md`. The
  document-types file is mounted at `/config/document-types.yml`.

### Deploying

**With WUD (home-server PR #601, live since 2026-12-11):** a merge to `main` deploys. CI publishes `latest` for a part only after its
tests pass and only when its code changed. WUD on infra sees the new digest, pulls it, recreates that one service and
sends a Pushover notice. `documentation-chroma` is never auto-updated. Each server redeploy runs an ingestion cycle on
boot and loads the models cold, so the first searches after a merge are slow.

**To force a deploy** (WUD paused or slow): on the infra VM,

```bash
cd /srv/infra
docker compose pull documentation-server      # or documentation-webapp
docker compose up -d documentation-server
```

**Pin a version** (roll back, or hold a release): each publish also pushes `sha-<short>`. Set
`infra_vm_documentation_server_version` or `infra_vm_documentation_webapp_version` (default `latest`) in
`roles/infra_vm/defaults/main.yml` to that tag, pull it on infra, then converge the role. A `sha-*` digest never moves,
so WUD leaves a pinned service alone. The steps are in the home-server repo's `documentation/docserver.md` →
*Deploying*.

After a deploy, check that the container runs the new image: compare the running image digest with the `sha-*` tag of
the latest green `main` run of `server.yml` (or `webapp.yml`), and read `/health` with `docker exec` (*Health
Endpoint*). The `docserver-data` and Chroma volumes survive the recreate, so no re-ingest is needed.
