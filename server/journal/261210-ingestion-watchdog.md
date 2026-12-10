# 2026-12-10 — Stall watchdog and configurable ingestion timeout

## 1. Why

The evaluation (F13) found one fixed limit on an ingestion worker: 600 s of total run time, hard-coded in
`IngesterSupervisor`. That is the wrong shape for a first load on CPU embedding, at about 3.5 s per file: a large new
source cannot finish in one run however healthy the worker is. A worker that hangs, on the other hand, holds its slot
for the full 600 s. A second gap turned up while planning: a timeout raised `IngestionTimeout` without setting
`last_failure`, so `/health` never showed it.

## 2. What

- **Two limits, both configurable.** `Config` gains `ingest_timeout_seconds` (default 3600, see section 3) and
  `ingest_stall_seconds` (default 300). They are set with `DOCSERVER_INGEST_TIMEOUT` and
  `DOCSERVER_INGEST_STALL_TIMEOUT`, or the YAML keys `ingest_timeout` and `ingest_stall_timeout`. The env var wins.
  `0` disables a limit; a negative, non-finite (`nan`, `inf`) or non-numeric value fails `load_config` with a
  `ValueError` that names the setting. An empty env var (compose's `${VAR:-}`) counts as unset.
- **Watchdog.** `_spawn_and_stream` replaces the one-shot killer thread with a loop that ticks (once a second at the
  default limits) and SIGKILLs the worker when it has run past the total timeout, or has printed no output line for
  the stall limit. A stall logs `ingest_stalled`. With both limits at 0 no watchdog thread starts.
- **Sync is exempt from the stall clock.** `git clone` and `git fetch` print nothing, so a large first clone would
  look stalled. The worker already reports `scan_progress` phase `syncing` before the git work and `discovery_done`
  after it; the stall clock is paused while the last phase is `syncing`. The total timeout still applies. The
  discovery pass, which hashes every file without printing, also runs before `discovery_done`, so it is exempt too.
- **Kills reach git children.** The worker runs in its own session (`start_new_session=True`), and every signal goes
  to its process group (`os.killpg`), in the watchdog and in `stop()`. Before this, a killed worker's `git` child
  kept running, kept writing into the clone directory, and held the stdout pipe open, so the supervisor's read loop
  waited for it to exit.
- **A finished cycle is a success.** If a limit fires after the worker printed its `ingestion_cycle_complete`
  payload (in teardown, say), the writes are committed: the supervisor logs `supervisor_timeout` with
  `cycle_completed: true` and treats the cycle as a success.
- **`IngestionTimeout`** gains `kind` (`"total"` or `"stall"`) and `exit_code`. Its message says "exceeded" for a
  total timeout and "stalled" for a stall.
- **`/health` sees timeouts.** `run_subprocess_cycle` sets `last_failure` (`completed_at`, `exit_code`, `reason`)
  before it re-raises.
- **`supervisor_start`** logs both limits, in the message and as `timeout_s` and `stall_s` fields.
- The supervisor's constructor takes `timeout_seconds` and `stall_seconds`, each `None` by default, meaning "take it
  from `Config`". `server.py` passes neither, so production reads the config. Nothing `server.py` reads changed
  (contract C4).

## 3. Why the default total was first kept at 600 s

The plan's 3600 s default assumed W6 had made the `reindex` MCP tool non-blocking. W6 had not merged when this
landed: `reindex` still waits for the cycle, so a longer default would let one MCP call hang for up to an hour.
Production raises the limit through `DOCSERVER_INGEST_TIMEOUT` in W20, and the stall limit is what now catches a
wedged worker early. Once W6 merges, the default can move to 3600 s.

Update, same day: W6 merged before this branch was pushed, and the default is now 3600 s (section 6).

## 4. Gate round 1

The coordinator's gate returned two bugs, both fixed above with tests: a cycle killed in teardown after printing its
payload was reported as a timeout, and a silent clone or fetch was killed as stalled, leaving its `git` child
orphaned. Writing the children test exposed the blocked read loop: with the old spawn, the cycle took 60 s to return
because the orphan held the pipe.

## 5. Verification

- New tests: `test_stall_watchdog_kills_silent_worker`, `test_stall_watchdog_spares_chatty_worker`,
  `test_total_timeout_kills_chatty_worker`, `test_timeout_sets_last_failure`, `test_limits_default_from_config`,
  `test_zero_disables_limits`, `test_supervisor_start_logs_both_limits` and `test_forced_stall_reported_in_health`.
  The last one runs a silent fake worker through the real `init_app` supervisor and reads `/health`:
  `last_ingestion_failure.reason` contains "stalled". In `test_config.py`: `test_ingest_timeouts_env_and_yaml`,
  `test_ingest_timeouts_defaults` and `test_ingest_timeouts_reject_negative`.
- Round 2 adds `test_completed_cycle_killed_in_teardown_is_success`, `test_stall_clock_paused_while_syncing`,
  `test_stall_clock_resumes_after_syncing`, `test_total_timeout_applies_while_syncing`,
  `test_watchdog_kill_takes_worker_children`, `test_ingest_timeouts_reject_non_finite` and
  `test_ingest_timeouts_empty_env_means_unset`. After the round-2 PASS, `test_stop_kills_worker_children` covers
  `stop()` (it fails if `stop()` signals the worker alone), and `_signal_worker` tolerates `PermissionError` and a
  reaped worker.
- The existing timeout, progress-clearing and stop tests pass unchanged. Full suite: 600 passed. `ruff check` and
  `ruff format --check` are clean.

## 6. Merged with main

Lanes a and c landed first (main `b135411`). Merging it needed no hand edits. At the merged head `78a4527` the full
suite is 666 passed, and `ruff check` and `ruff format --check` are clean. The coordinator's integration check in a
scratch clone agreed.

Lane a's W6 then landed (main `bcb9750`) before this branch was pushed, which made `reindex` and `/rescan` return at
once. Section 3's reason for 600 s no longer held, so the default moved to the plan's 3600 s (gate round 3). The test
went red first: `test_ingest_timeouts_defaults` and `test_ingest_timeouts_empty_env_means_unset` failed with
`600.0 == 3600`. The merge with `bcb9750` needed no hand edits.

## 7. What is deliberately not done

- The production values are set by W20, not here.
- `DOCSERVER_INGEST_TIMEOUT`, `DOCSERVER_INGEST_STALL_TIMEOUT` and the `ingest_stalled` event are not yet in
  `docs/operations.md`. W19, the docs refresh, adds them.
- Once the worker is reaped and its process group is empty, `killpg(proc.pid)` could reach an unrelated group that
  reused the PID. The window is tiny, and the container runs only this process tree. The integration gate recorded it
  as a non-blocking candidate for later work.
