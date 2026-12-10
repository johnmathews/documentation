"""Supervises the ingestion worker subprocess.

Replaces the in-process scheduled ingestion path. Owns the APScheduler
timer in the server's process, but each tick spawns a fresh
``python -m docserver.ingestion_worker`` and waits for it to exit. The
worker's RSS is fully released to the OS on exit, so the long-running
server stays at its small steady-state working set even if a cycle peaks
high. If the worker crashes or is OOM-killed, the server's process is
unaffected — only the cycle is lost.

The worker writes its results directly to the shared SQLite + ChromaDB
sidecar; the supervisor's job is purely:

  1. Spawn the subprocess at the right time (on schedule or on
     ``/rescan``).
  2. Stream the worker's stdout into the container's log stream so the
     operator sees a single coherent log.
  3. Parse the worker's final ``ingestion_cycle_complete`` JSON line into
     ``self._last_ingestion`` so ``/health`` can surface it.
  4. Enforce two limits so a runaway or wedged worker is killed rather
     than pinning resources forever: a total run time, and a stall limit
     (no output line for N seconds). Both come from ``Config`` and 0
     disables either.
  5. Refuse a concurrent cycle (one worker at a time per supervisor).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from apscheduler.schedulers.background import BackgroundScheduler

if TYPE_CHECKING:
    from collections.abc import Callable

    from docserver.config import Config

logger = logging.getLogger(__name__)


# Sentinel used to spot the worker's final metrics line in stdout.
_WORKER_FINAL_EVENT = '"ingestion_cycle_complete"'
# Sentinel used to spot per-cycle progress events emitted by the worker.
_WORKER_PROGRESS_EVENT = '"scan_progress"'


def _signal_worker(proc: subprocess.Popen[str], sig: int) -> None:
    """Send *sig* to the worker's whole process group.

    The worker runs in its own session (``start_new_session=True``), so its
    process group holds the worker and every child it spawned, such as a
    ``git clone``. Signalling the group stops those children too: a surviving
    child would keep writing into a clone directory that the next cycle may
    delete, and would hold the stdout pipe open, blocking the read loop.
    """
    try:
        leads_group = os.getpgid(proc.pid) == proc.pid
    except ProcessLookupError:
        # The worker is already reaped, but its children may still hold the
        # group, which keeps the worker's PID as its ID.
        leads_group = True
    try:
        if leads_group:
            os.killpg(proc.pid, sig)
        else:
            # Not spawned in its own session: signal the process alone rather
            # than the group it shares (with this server, for example).
            proc.send_signal(sig)
    except (ProcessLookupError, PermissionError):
        # No such group left, or (macOS) a group holding only zombies.
        pass


class IngestionAlreadyRunning(RuntimeError):
    """Raised when a second cycle is requested while one is in flight."""


class IngestionTimeout(RuntimeError):
    """Raised when the supervisor kills the worker for exceeding a limit.

    ``kind`` is ``"total"`` (ran longer than the total timeout) or
    ``"stall"`` (printed no output line for the stall limit).
    """

    def __init__(self, message: str, *, kind: str = "total") -> None:
        super().__init__(message)
        self.kind = kind
        # The killed worker's exit code, set once it has been reaped.
        self.exit_code: int | None = None


class IngesterSupervisor:
    """Schedules subprocess ingestion cycles and tracks their results."""

    def __init__(
        self,
        config: Config,
        *,
        worker_module: str = "docserver.ingestion_worker",
        timeout_seconds: float | None = None,
        stall_seconds: float | None = None,
        on_cycle_success: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self._worker_module = worker_module
        # None means "take it from config". 0 disables the limit.
        self._timeout = (
            config.ingest_timeout_seconds if timeout_seconds is None else timeout_seconds
        )
        self._stall = config.ingest_stall_seconds if stall_seconds is None else stall_seconds
        self._on_cycle_success = on_cycle_success
        self._scheduler = BackgroundScheduler()
        self._proc_lock = threading.Lock()
        self._current_proc: subprocess.Popen[str] | None = None
        # Most recent successful cycle's metrics, surfaced via /health.
        self._last_ingestion: dict[str, str | int | float] | None = None
        # Most recent successful cycle's per-source stats (shape matches
        # Ingester.run_once's return value). Used by manual triggers
        # (/rescan, reindex MCP tool) that want to report which sources
        # changed.
        self._last_stats: dict[str, dict[str, int]] | None = None
        # Most recent failure (timeout, crash, non-zero exit). Cleared on
        # next success. Surfaced via /health for operator visibility.
        self._last_failure: dict[str, str] | None = None
        # Live progress for the in-flight cycle. Updated as the worker
        # emits "scan_progress" events on stdout, and cleared back to None
        # once the worker exits. Surfaced via /health so the webapp banner
        # can show "Processing X/N: …" instead of just "Scanning…".
        self._progress_lock = threading.Lock()
        self._current_progress: dict[str, str | int] | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _ingestion_mode(self) -> tuple[str, bool]:
        """Decide how ingestion should be scheduled.

        Returns ``(mode, immediate)`` where ``mode`` is one of:

        - ``"interval"`` — recurring poll every ``poll_interval_seconds``.
          ``immediate`` reflects ``config.ingest_on_start`` (run a cycle on
          boot, then keep polling).
        - ``"once"`` — ``poll_interval_seconds <= 0`` but
          ``ingest_on_start`` is True: ingest a single time on boot, then
          never poll.
        - ``"disabled"`` — ``poll_interval_seconds <= 0`` and
          ``ingest_on_start`` is False: never auto-ingest. The persisted
          corpus is served as-is; ``/rescan`` still works on demand. This is
          the fast local-dev path.
        """
        interval = self.config.poll_interval_seconds
        ingest_on_start = self.config.ingest_on_start
        if interval <= 0 and not ingest_on_start:
            return ("disabled", False)
        if interval <= 0:
            return ("once", True)
        return ("interval", ingest_on_start)

    def start(self) -> None:
        """Begin scheduled ingestion per the configured mode.

        Default (production): immediate cycle then recurring poll. Local dev
        can opt out via ``DOCSERVER_POLL_INTERVAL=0`` and/or
        ``DOCSERVER_INGEST_ON_START=0``.
        """
        mode, immediate = self._ingestion_mode()
        interval = self.config.poll_interval_seconds

        if mode == "disabled":
            logger.info(
                "Ingestion supervisor disabled "
                "(poll_interval<=0, ingest_on_start=False); serving the "
                "persisted corpus as-is. Refresh on demand via /rescan.",
                extra={"event": "supervisor_disabled"},
            )
            return

        self._log_start(mode, interval=interval, immediate=immediate)

        if mode == "once":
            _ = self._scheduler.add_job(
                self._run_cycle_safe,
                trigger="date",
                run_date=datetime.now(UTC),
                max_instances=1,
                coalesce=True,
            )
            self._scheduler.start()
            return

        # mode == "interval"
        job_kwargs: dict[str, object] = {
            "trigger": "interval",
            "seconds": interval,
            "max_instances": 1,
            "coalesce": True,
        }
        if immediate:
            job_kwargs["next_run_time"] = datetime.now(UTC)
        _ = self._scheduler.add_job(self._run_cycle_safe, **job_kwargs)
        self._scheduler.start()

    def _log_start(self, mode: str, *, interval: int, immediate: bool) -> None:
        """Log ``supervisor_start`` with the schedule and both worker limits."""
        limits = f"timeout={self._timeout:g}s, stall={self._stall:g}s (0 = off)"
        if mode == "once":
            message = "Starting ingestion supervisor (one-shot: single boot cycle, no recurring poll; %s)."
            args: tuple[object, ...] = (limits,)
            interval = 0
        else:
            message = "Starting ingestion supervisor (interval=%ds, immediate=%s, %s)."
            args = (interval, immediate, limits)
        logger.info(
            message,
            *args,
            extra={
                "event": "supervisor_start",
                "interval": interval,
                "timeout_s": self._timeout,
                "stall_s": self._stall,
            },
        )

    def stop(self, *, terminate_timeout: float = 30.0) -> None:
        """Cancel future cycles and stop any running worker."""
        logger.info("Stopping ingestion supervisor.", extra={"event": "supervisor_stop"})
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)
        with self._proc_lock:
            proc = self._current_proc
        if proc is None or proc.poll() is not None:
            return
        _signal_worker(proc, signal.SIGTERM)
        try:
            _ = proc.wait(timeout=terminate_timeout)
        except subprocess.TimeoutExpired:
            logger.warning(
                "Ingestion worker did not exit within %.0fs of SIGTERM; sending SIGKILL.",
                terminate_timeout,
                extra={"event": "supervisor_kill_worker"},
            )
            _signal_worker(proc, signal.SIGKILL)
            _ = proc.wait(timeout=5)

    # ------------------------------------------------------------------
    # Public cycle entry points
    # ------------------------------------------------------------------

    def run_subprocess_cycle(
        self,
        sources: list[str] | None = None,
        *,
        force: bool = False,
    ) -> dict[str, dict[str, int]] | None:
        """Run one cycle synchronously. Returns the per-source stats on success.

        The returned shape matches ``Ingester.run_once``: a dict keyed by
        source name with per-source ingestion counters. Cycle-level metrics
        (duration, RSS, flush counts) are stored separately on
        ``self._last_ingestion`` for ``/health``.

        Raises ``IngestionAlreadyRunning`` if another cycle is in flight,
        and ``IngestionTimeout`` if the worker exceeds the total timeout or
        stalls; the timeout is recorded in ``_last_failure`` first, so
        ``/health`` shows it. Other crashes return ``None`` and set
        ``_last_failure``.
        """
        argv = list(self._build_worker_argv(sources=sources, force=force))
        with self._progress_lock:
            self._current_progress = {"phase": "starting"}
        try:
            rc, payload = self._spawn_and_stream(argv, timeout=self._timeout, stall=self._stall)
        except IngestionTimeout as exc:
            self._last_failure = {
                "completed_at": datetime.now(UTC).isoformat(),
                "exit_code": str(exc.exit_code),
                "reason": str(exc),
            }
            raise
        finally:
            with self._progress_lock:
                self._current_progress = None
        if rc == 0 and payload is not None:
            cycle_metrics = payload.get("metrics")
            stats = payload.get("stats")
            self._last_ingestion = cycle_metrics if isinstance(cycle_metrics, dict) else None
            self._last_stats = stats if isinstance(stats, dict) else None
            self._last_failure = None
            if self._on_cycle_success is not None:
                try:
                    self._on_cycle_success()
                except Exception:
                    logger.exception(
                        "on_cycle_success callback raised; ignoring.",
                        extra={"event": "supervisor_callback_error"},
                    )
            return self._last_stats
        # Non-zero exit or no metrics line — treat as failure but don't raise
        # for the scheduler path. Caller (run_subprocess_cycle's user) decides.
        self._last_failure = {
            "completed_at": datetime.now(UTC).isoformat(),
            "exit_code": str(rc),
            "reason": "worker exited non-zero" if rc != 0 else "no metrics line on stdout",
        }
        return None

    # ------------------------------------------------------------------
    # Read-side accessors used by /health
    # ------------------------------------------------------------------

    @property
    def last_ingestion(self) -> dict[str, str | int | float] | None:
        return self._last_ingestion

    @property
    def last_stats(self) -> dict[str, dict[str, int]] | None:
        return self._last_stats

    @property
    def last_failure(self) -> dict[str, str] | None:
        return self._last_failure

    @property
    def current_progress(self) -> dict[str, str | int] | None:
        """Latest scan_progress event from the in-flight worker, or None.

        Returns None when no cycle is running. While a cycle is in flight,
        returns the most recent payload — e.g.
        ``{"phase": "processing", "current": 7, "total": 42, ...}``.
        """
        with self._progress_lock:
            if self._current_progress is None:
                return None
            return dict(self._current_progress)

    @property
    def ingestion_running(self) -> bool:
        """True if a worker subprocess is currently executing a cycle."""
        with self._proc_lock:
            proc = self._current_proc
            return proc is not None and proc.poll() is None

    # ------------------------------------------------------------------
    # Internal: subprocess plumbing
    # ------------------------------------------------------------------

    def _run_cycle_safe(self) -> None:
        """Wrapper for the scheduler that swallows exceptions."""
        try:
            _ = self.run_subprocess_cycle()
        except IngestionAlreadyRunning:
            logger.info(
                "Skipping ingestion tick: worker already running.",
                extra={"event": "supervisor_skip_overlap"},
            )
        except IngestionTimeout as exc:
            logger.error(
                "Ingestion worker timed out: %s",
                exc,
                extra={"event": "supervisor_timeout"},
            )
        except Exception:
            logger.exception("Unhandled error in ingestion supervisor cycle.")

    def _build_worker_argv(self, *, sources: list[str] | None, force: bool) -> list[str]:
        argv = [sys.executable, "-m", self._worker_module]
        if sources:
            for s in sources:
                argv.extend(["--source", s])
        if force:
            argv.append("--force")
        return argv

    def _spawn_and_stream(
        self, argv: list[str], *, timeout: float, stall: float = 0
    ) -> tuple[int, dict[str, object] | None]:
        """Spawn the worker, stream its output, return (exit_code, payload).

        ``payload`` is the parsed final-line JSON from the worker, with the
        shape ``{"event": "ingestion_cycle_complete", "stats": <per-source>,
        "metrics": <cycle-level>}``. ``None`` means the worker did not emit
        a parseable final line (treated as failure by callers).

        A watchdog thread ticks and SIGKILLs the worker's process group when
        it has run longer than ``timeout`` seconds in total, or has printed
        no output line for ``stall`` seconds outside the "syncing" phase.
        Either limit is off when 0. A worker killed after printing its final
        payload counts as a success: its writes are already committed. The main
        thread iterates the worker's stdout, so as long as the kernel closes
        the pipe on process death, the read loop exits naturally after the
        kill.
        """
        env = self._worker_env()

        with self._proc_lock:
            if self._current_proc is not None and self._current_proc.poll() is None:
                raise IngestionAlreadyRunning("another ingestion cycle is already in flight")
            proc = subprocess.Popen(
                argv,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=1,
                text=True,
                # Own process group, so a kill also reaches git children.
                start_new_session=True,
            )
            self._current_proc = proc

        # ``stop_event`` ends the watchdog the instant the worker exits, so a
        # healthy quick cycle does not wait for a tick.
        stop_event = threading.Event()
        started = time.monotonic()
        # Monotonic time of the last stdout line; written by this thread's
        # read loop, read by the watchdog. A float store is atomic under the GIL.
        last_output = [started]
        # Latest scan_progress phase. ``git clone`` and ``git fetch`` print
        # nothing, so the stall clock is paused while the phase is "syncing";
        # the total timeout still applies. The worker's silent discovery pass
        # (hashing every file) also runs under "syncing": the phase changes
        # only when it emits "discovery_done".
        phase: list[object] = [None]
        killed: list[IngestionTimeout] = []

        def _watchdog() -> None:
            limits = [x for x in (timeout, stall) if x > 0]
            tick = max(0.05, min([1.0, *(x / 10 for x in limits)]))
            while not stop_event.wait(tick):
                if proc.poll() is not None:
                    return
                now = time.monotonic()
                if timeout > 0 and now - started >= timeout:
                    killed.append(
                        IngestionTimeout(
                            f"worker exceeded the {timeout:g}s total timeout and was killed",
                            kind="total",
                        )
                    )
                elif stall > 0 and phase[0] != "syncing" and now - last_output[0] >= stall:
                    killed.append(
                        IngestionTimeout(
                            f"worker stalled: no output for {stall:g}s; killed",
                            kind="stall",
                        )
                    )
                    logger.error(
                        "Ingestion worker printed nothing for %gs; killing it.",
                        stall,
                        extra={"event": "ingest_stalled", "stall_s": stall},
                    )
                else:
                    continue
                _signal_worker(proc, signal.SIGKILL)
                return

        watchdog: threading.Thread | None = None
        if timeout > 0 or stall > 0:
            watchdog = threading.Thread(target=_watchdog, daemon=True)
            watchdog.start()

        metrics_payload: dict[str, object] | None = None
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                last_output[0] = time.monotonic()
                # Pass through to the container's stdout so all worker logs
                # appear in `docker logs` alongside the server's own.
                sys.stdout.write(line)
                sys.stdout.flush()
                if _WORKER_FINAL_EVENT in line:
                    # If a normal log line happens to contain the sentinel,
                    # just keep going — bad parse is not fatal.
                    with contextlib.suppress(json.JSONDecodeError):
                        metrics_payload = json.loads(line)
                elif _WORKER_PROGRESS_EVENT in line:
                    # Live progress event — surface latest to /health.
                    with contextlib.suppress(json.JSONDecodeError):
                        parsed = json.loads(line)
                        if isinstance(parsed, dict) and parsed.get("event") == "scan_progress":
                            payload_dict = {k: v for k, v in parsed.items() if k != "event"}
                            phase[0] = payload_dict.get("phase")
                            with self._progress_lock:
                                self._current_progress = payload_dict
            rc = proc.wait()
        finally:
            stop_event.set()
            if watchdog is not None:
                watchdog.join(timeout=1.0)
            with self._proc_lock:
                if self._current_proc is proc:
                    self._current_proc = None

        if killed:
            exc = killed[0]
            exc.exit_code = rc
            if metrics_payload is not None:
                # The worker printed its final payload, so its writes are
                # committed; the kill only cut its teardown short.
                logger.warning(
                    "Ingestion worker finished its cycle but was killed during teardown "
                    "(%s); counting the cycle as a success.",
                    exc,
                    extra={
                        "event": "supervisor_timeout",
                        "kind": exc.kind,
                        "cycle_completed": True,
                        "exit_code": rc,
                    },
                )
                return 0, metrics_payload
            raise exc

        return rc, metrics_payload

    def _worker_env(self) -> dict[str, str]:
        """Build the env passed to the worker subprocess.

        Defaults DOCSERVER_INGEST_NICE=10 so the worker yields CPU to the
        server's request-handler threads on a contended core. The operator
        can override via the env or unset it explicitly.
        """
        env = dict(os.environ)
        env.setdefault("DOCSERVER_INGEST_NICE", "10")
        return env
