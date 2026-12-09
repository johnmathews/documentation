# 2026-12-10 — Stall watchdog and configurable ingestion timeout

## 1. Why

The evaluation (F13) found one fixed limit on an ingestion worker: 600 s of total run time, hard-coded in
`IngesterSupervisor`. That is the wrong shape for a first load on CPU embedding, at about 3.5 s per file: a large new
source cannot finish in one run however healthy the worker is. A worker that hangs, on the other hand, holds its slot
for the full 600 s. A second gap turned up while planning: a timeout raised `IngestionTimeout` without setting
`last_failure`, so `/health` never showed it.

## 2. What

- **Two limits, both configurable.** `Config` gains `ingest_timeout_seconds` (default 600) and
  `ingest_stall_seconds` (default 300). They are set with `DOCSERVER_INGEST_TIMEOUT` and
  `DOCSERVER_INGEST_STALL_TIMEOUT`, or the YAML keys `ingest_timeout` and `ingest_stall_timeout`. The env var wins.
  `0` disables a limit; a negative or non-numeric value fails `load_config` with a `ValueError` that names the
  setting.
- **Watchdog.** `_spawn_and_stream` replaces the one-shot killer thread with a loop that ticks (once a second at the
  default limits) and SIGKILLs the worker when it has run past the total timeout, or has printed no output line for
  the stall limit. A stall logs `ingest_stalled`. With both limits at 0 no watchdog thread starts.
- **`IngestionTimeout`** gains `kind` (`"total"` or `"stall"`) and `exit_code`. Its message says "exceeded" for a
  total timeout and "stalled" for a stall.
- **`/health` sees timeouts.** `run_subprocess_cycle` sets `last_failure` (`completed_at`, `exit_code`, `reason`)
  before it re-raises.
- **`supervisor_start`** logs both limits, in the message and as `timeout_s` and `stall_s` fields.
- The supervisor's constructor takes `timeout_seconds` and `stall_seconds`, each `None` by default, meaning "take it
  from `Config`". `server.py` passes neither, so production reads the config. Nothing `server.py` reads changed
  (contract C4).

## 3. Why the default total stays at 600 s

The plan's 3600 s default assumed W6 had made the `reindex` MCP tool non-blocking. W6 had not merged when this
landed: `reindex` still waits for the cycle, so a longer default would let one MCP call hang for up to an hour.
Production raises the limit through `DOCSERVER_INGEST_TIMEOUT` in W20, and the stall limit is what now catches a
wedged worker early. Once W6 merges, the default can move to 3600 s.

One case the stall limit can catch by mistake: a `git clone` of a very large repo prints nothing between
`clone_start` and `clone_done`. A clone longer than 300 s would be killed and retried on the next cycle. No current
source comes near that.

## 4. Verification

- New tests: `test_stall_watchdog_kills_silent_worker`, `test_stall_watchdog_spares_chatty_worker`,
  `test_total_timeout_kills_chatty_worker`, `test_timeout_sets_last_failure`, `test_limits_default_from_config`,
  `test_zero_disables_limits`, `test_supervisor_start_logs_both_limits` and `test_forced_stall_reported_in_health`.
  The last one runs a silent fake worker through the real `init_app` supervisor and reads `/health`:
  `last_ingestion_failure.reason` contains "stalled". In `test_config.py`: `test_ingest_timeouts_env_and_yaml`,
  `test_ingest_timeouts_defaults` and `test_ingest_timeouts_reject_negative`.
- The existing timeout, progress-clearing and stop tests pass unchanged. Full suite: 575 passed. `ruff check` and
  `ruff format --check` are clean.
