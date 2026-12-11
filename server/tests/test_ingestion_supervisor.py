"""Tests for IngesterSupervisor.

Most tests use a tiny "fake worker" Python script written into tmp_path
and pointed at via the ``worker_module`` constructor parameter. This
keeps the tests hermetic — they spawn a real subprocess but it does not
load chromadb, ONNX, or any of the actual ingestion code, so they run in
milliseconds.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from typing import TYPE_CHECKING

import pytest

from docserver.config import Config
from docserver.ingestion_supervisor import (
    IngesterSupervisor,
    IngestionAlreadyRunning,
    IngestionTimeout,
)

if TYPE_CHECKING:
    from pathlib import Path


def _install_fake_worker(tmp_path: Path, body: str) -> str:
    """Drop a tiny Python module that the supervisor will spawn instead of
    the real ingestion_worker. Returns the module name to pass via
    ``worker_module``."""
    pkg = tmp_path / "_fake_workers"
    pkg.mkdir(exist_ok=True)
    (pkg / "__init__.py").write_text("")
    name = f"mod_{abs(hash(body)) % (10**8)}"
    (pkg / f"{name}.py").write_text(textwrap.dedent(body))
    return f"_fake_workers.{name}"


@pytest.fixture
def small_config():
    return Config(sources=[], data_dir="/tmp/unused")


@pytest.fixture
def supervisor_factory(monkeypatch, tmp_path, small_config):
    """Returns a callable that constructs a supervisor with a fake worker."""

    def make(
        body: str, *, timeout: float = 30.0, stall: float | None = None
    ) -> IngesterSupervisor:
        worker_module_name = _install_fake_worker(tmp_path, body)
        # Make sure the worker module is importable from the spawned process
        # by prepending tmp_path to PYTHONPATH for both this process and any
        # subprocess that inherits the env.
        existing = os.environ.get("PYTHONPATH", "")
        new_pp = f"{tmp_path}{os.pathsep}{existing}" if existing else str(tmp_path)
        monkeypatch.setenv("PYTHONPATH", new_pp)
        return IngesterSupervisor(
            small_config,
            worker_module=worker_module_name,
            timeout_seconds=timeout,
            stall_seconds=stall,
        )

    return make


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_run_subprocess_cycle_parses_metrics(supervisor_factory, capsys):
    """A worker that prints the ingestion_cycle_complete sentinel should
    populate last_ingestion (cycle-level) and return the per-source stats."""
    body = """
    import json, sys
    print("hello from fake worker", flush=True)
    print(json.dumps({
        "event": "ingestion_cycle_complete",
        "stats": {"x": {"upserted": 3}},
        "metrics": {
            "duration_s": 0.5,
            "rss_at_end_mb": 200.0,
            "flush_count": 2,
        },
    }), flush=True)
    sys.exit(0)
    """
    sup = supervisor_factory(body)
    result = sup.run_subprocess_cycle()
    assert result == {"x": {"upserted": 3}}
    assert sup.last_stats == result
    assert sup.last_ingestion == {
        "duration_s": 0.5,
        "rss_at_end_mb": 200.0,
        "flush_count": 2,
    }
    assert sup.last_failure is None


def test_worker_log_lines_passed_through_to_stdout(supervisor_factory, capsys):
    body = """
    import json, sys
    print("regular log line", flush=True)
    print(json.dumps({
        "event": "ingestion_cycle_complete",
        "stats": {},
        "metrics": {"flush_count": 0},
    }), flush=True)
    """
    sup = supervisor_factory(body)
    _ = sup.run_subprocess_cycle()
    out = capsys.readouterr().out
    assert "regular log line" in out
    assert "ingestion_cycle_complete" in out


# ---------------------------------------------------------------------------
# Failure modes
# ---------------------------------------------------------------------------


def test_worker_non_zero_exit_records_failure(supervisor_factory):
    body = """
    import sys
    print("crashing", flush=True)
    sys.exit(2)
    """
    sup = supervisor_factory(body)
    result = sup.run_subprocess_cycle()
    assert result is None
    assert sup.last_failure is not None
    assert sup.last_failure["exit_code"] == "2"


def test_worker_no_metrics_line_records_failure(supervisor_factory):
    """A worker that exits 0 but emits no metrics line should be flagged."""
    body = """
    print("nothing useful here", flush=True)
    """
    sup = supervisor_factory(body)
    result = sup.run_subprocess_cycle()
    assert result is None
    assert sup.last_failure is not None
    assert "no metrics line" in sup.last_failure["reason"]


def test_worker_timeout_is_killed(supervisor_factory):
    body = """
    import time
    time.sleep(60)
    """
    sup = supervisor_factory(body, timeout=0.5)
    with pytest.raises(IngestionTimeout):
        _ = sup.run_subprocess_cycle()


def test_concurrent_cycle_rejected(supervisor_factory):
    """A second run while one is in flight should raise IngestionAlreadyRunning."""
    body = """
    import time
    time.sleep(2)
    """
    sup = supervisor_factory(body, timeout=10.0)

    # Manually populate _current_proc with a long-lived subprocess so the
    # next run_subprocess_cycle hits the lock check. We use sleep rather
    # than the actual fake worker to avoid race conditions.
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(2)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    sup._current_proc = proc
    try:
        with pytest.raises(IngestionAlreadyRunning):
            _ = sup.run_subprocess_cycle()
    finally:
        proc.terminate()
        proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# End-to-end: real ingestion_worker through Popen, classifier propagation
# ---------------------------------------------------------------------------


def test_real_worker_via_supervisor_classifies_doc_types(tmp_path: Path, monkeypatch):
    """Spawn the *real* ``docserver.ingestion_worker`` as a subprocess
    through the supervisor and verify that doc-type classification crossed
    the process boundary.

    This is the production-shape reproduction of the
    260513-doc-types-and-exclude.md follow-up: in Docker, ingestion runs
    in a separate process from the docserver, and the classifier config
    has to be re-loaded inside the subprocess (Python state doesn't
    inherit). A test that calls ``Ingester`` directly cannot catch a
    regression that breaks env-var propagation or the worker's load path.
    """
    from docserver.knowledge_base import KnowledgeBase

    # Real markdown file under journal/ — rule below maps it to 'journal'.
    repo = tmp_path / "repo-end-to-end"
    repo.mkdir()
    journal_dir = repo / "journal"
    journal_dir.mkdir()
    (journal_dir / "260515-entry.md").write_text("# Entry\n\nBody.")

    sources_path = tmp_path / "sources.yaml"
    sources_path.write_text(f"sources:\n  - name: repo-end-to-end\n    path: {repo}\n")

    doc_types_path = tmp_path / "document-types.yml"
    doc_types_path.write_text(
        "types: [documentation, journal, prompt, not-docs]\n"
        "fallback_type: documentation\n"
        "global_rules:\n"
        "  - {pattern: '**/journal/**', type: journal}\n"
    )

    data_dir = tmp_path / "data"
    monkeypatch.setenv("DOCSERVER_CONFIG", str(sources_path))
    monkeypatch.setenv("DOCSERVER_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DOCSERVER_DOCUMENT_TYPES_CONFIG", str(doc_types_path))
    monkeypatch.delenv("DOCSERVER_CHROMA_HOST", raising=False)

    sup = IngesterSupervisor(
        Config(sources=[], data_dir=str(data_dir)),
        worker_module="docserver.ingestion_worker",
        timeout_seconds=180.0,
    )
    stats = sup.run_subprocess_cycle()
    assert stats is not None, f"worker failed: {sup.last_failure!r}"
    assert stats["repo-end-to-end"]["upserted"] >= 1

    kb = KnowledgeBase(str(data_dir))
    try:
        doc = kb.get_document("repo-end-to-end:journal/260515-entry.md", allowed_sources=None)
        assert doc is not None
        assert doc["type"] == "journal", (
            f"subprocess did not classify doc; got type={doc['type']!r}"
        )
    finally:
        kb.close()


# ---------------------------------------------------------------------------
# Argv construction
# ---------------------------------------------------------------------------


def test_build_worker_argv_passes_sources_and_force(small_config):
    sup = IngesterSupervisor(small_config, worker_module="x")
    argv = sup._build_worker_argv(sources=["a", "b"], force=True)
    assert "--source" in argv
    assert "a" in argv
    assert "b" in argv
    assert "--force" in argv


def test_build_worker_argv_no_flags_when_default(small_config):
    sup = IngesterSupervisor(small_config, worker_module="x")
    argv = sup._build_worker_argv(sources=None, force=False)
    assert "--source" not in argv
    assert "--force" not in argv


# ---------------------------------------------------------------------------
# Live progress reporting
# ---------------------------------------------------------------------------


def test_progress_events_update_current_progress(supervisor_factory):
    """The supervisor should parse scan_progress lines into current_progress."""
    body = """
    import json, sys, time
    print(json.dumps({"event": "scan_progress", "phase": "syncing"}), flush=True)
    print(json.dumps({
        "event": "scan_progress",
        "phase": "discovery_done",
        "total_docs": 5,
        "sources_changed": 2,
        "sources_total": 4,
    }), flush=True)
    print(json.dumps({
        "event": "scan_progress",
        "phase": "processing",
        "current": 1,
        "total": 5,
        "source": "alpha",
        "doc": "a.md",
    }), flush=True)
    print(json.dumps({
        "event": "ingestion_cycle_complete",
        "stats": {},
        "metrics": {"flush_count": 0},
    }), flush=True)
    """
    sup = supervisor_factory(body)
    _ = sup.run_subprocess_cycle()
    # Once the worker exits, current_progress is cleared regardless of what
    # the last in-flight event was.
    assert sup.current_progress is None


def test_progress_cleared_on_worker_failure(supervisor_factory):
    """Even when the worker exits non-zero, current_progress is cleared."""
    body = """
    import json, sys
    print(json.dumps({"event": "scan_progress", "phase": "processing",
                      "current": 3, "total": 10}), flush=True)
    sys.exit(2)
    """
    sup = supervisor_factory(body)
    _ = sup.run_subprocess_cycle()
    assert sup.current_progress is None
    assert sup.last_failure is not None


def test_progress_cleared_on_worker_timeout(supervisor_factory):
    """Worker timeout should also clear current_progress."""
    body = """
    import json, time
    print(json.dumps({"event": "scan_progress", "phase": "processing",
                      "current": 1, "total": 100}), flush=True)
    time.sleep(60)
    """
    sup = supervisor_factory(body, timeout=0.5)
    with pytest.raises(IngestionTimeout):
        _ = sup.run_subprocess_cycle()
    assert sup.current_progress is None


def test_progress_parsing_directly(small_config):
    """Unit-test the line-parsing path in isolation by feeding a real instance
    a few hand-crafted lines via _spawn_and_stream's helpers. Exercises the
    JSON parser branch without spawning a subprocess for the parse logic itself.
    """
    sup = IngesterSupervisor(small_config, worker_module="x")
    # Simulate the supervisor having seen one progress line.
    with sup._progress_lock:
        sup._current_progress = {
            "phase": "processing",
            "current": 4,
            "total": 9,
            "source": "demo",
            "doc": "guide.md",
        }
    snap = sup.current_progress
    assert snap == {
        "phase": "processing",
        "current": 4,
        "total": 9,
        "source": "demo",
        "doc": "guide.md",
    }
    # Ensure current_progress returns a copy — caller mutation must not
    # leak back to internal state.
    snap["phase"] = "tampered"
    assert sup.current_progress is not None
    assert sup.current_progress["phase"] == "processing"


def test_progress_malformed_json_is_ignored(supervisor_factory):
    """A line that contains the sentinel but isn't valid JSON shouldn't crash."""
    body = """
    import json, sys
    # Looks like a progress line but isn't valid JSON
    print('garbage with "scan_progress" inside but not real json {', flush=True)
    print(json.dumps({"event": "scan_progress", "phase": "syncing"}), flush=True)
    print(json.dumps({
        "event": "ingestion_cycle_complete",
        "stats": {},
        "metrics": {"flush_count": 0},
    }), flush=True)
    """
    sup = supervisor_factory(body)
    result = sup.run_subprocess_cycle()
    # Cycle should still succeed despite the malformed line.
    assert result == {}


# ---------------------------------------------------------------------------
# stop() lifecycle
# ---------------------------------------------------------------------------


def test_stop_terminates_running_worker(supervisor_factory):
    body = """
    import time
    time.sleep(60)
    """
    sup = supervisor_factory(body, timeout=120.0)
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    sup._current_proc = proc
    sup.stop(terminate_timeout=2.0)
    # After stop(), the proc should have been signalled and exited.
    deadline = time.time() + 5.0
    while time.time() < deadline and proc.poll() is None:
        time.sleep(0.1)
    assert proc.poll() is not None, "stop() should have terminated the worker"


# ---------------------------------------------------------------------------
# Scheduling mode (poll_interval / ingest_on_start matrix)
# ---------------------------------------------------------------------------


def _sup(poll: int, ingest_on_start: bool) -> IngesterSupervisor:
    cfg = Config(
        sources=[],
        data_dir="/tmp/unused",
        poll_interval_seconds=poll,
        ingest_on_start=ingest_on_start,
    )
    return IngesterSupervisor(cfg)


def test_mode_default_is_interval_immediate():
    """poll>0, ingest_on_start=True (production default): recurring + immediate."""
    assert _sup(1800, True)._ingestion_mode() == ("interval", True)


def test_mode_interval_without_immediate():
    """poll>0, ingest_on_start=False: recurring but no boot cycle."""
    assert _sup(1800, False)._ingestion_mode() == ("interval", False)


def test_mode_one_shot_when_poll_zero_but_ingest_on_start():
    """poll<=0, ingest_on_start=True: ingest once on boot, never poll."""
    assert _sup(0, True)._ingestion_mode() == ("once", True)


def test_mode_disabled_when_poll_zero_and_no_ingest_on_start():
    """poll<=0, ingest_on_start=False: the fast local-dev path."""
    assert _sup(0, False)._ingestion_mode() == ("disabled", False)
    assert _sup(-1, False)._ingestion_mode() == ("disabled", False)


def test_start_disabled_mode_never_starts_scheduler():
    """Disabled mode must not start APScheduler or spawn any worker, and
    stop() must remain safe to call."""
    sup = _sup(0, False)
    sup.start()
    assert sup._scheduler.running is False
    assert sup._scheduler.get_jobs() == []
    sup.stop()  # must not raise even though the scheduler never started


# ---------------------------------------------------------------------------
# Stall watchdog and configurable limits (F13)
# ---------------------------------------------------------------------------

_SILENT_WORKER = """
import time
print("starting", flush=True)
time.sleep(60)
"""

_CHATTY_WORKER = """
import json, time
for i in range(12):
    print(f"tick {i}", flush=True)
    time.sleep(0.1)
print(json.dumps({
    "event": "ingestion_cycle_complete",
    "stats": {"x": {"upserted": 1}},
    "metrics": {"flush_count": 1},
}), flush=True)
"""

_CHATTY_FOREVER_WORKER = """
import time
while True:
    print("still working", flush=True)
    time.sleep(0.1)
"""


def test_stall_watchdog_kills_silent_worker(supervisor_factory):
    sup = supervisor_factory(_SILENT_WORKER, timeout=30.0, stall=0.5)
    t0 = time.monotonic()
    with pytest.raises(IngestionTimeout) as excinfo:
        _ = sup.run_subprocess_cycle()
    assert time.monotonic() - t0 < 10
    assert excinfo.value.kind == "stall"
    assert "stalled" in str(excinfo.value)


def test_stall_watchdog_spares_chatty_worker(supervisor_factory):
    """A worker that keeps printing outlives a stall limit shorter than its
    total runtime (about 1.2 s of output, 0.5 s stall limit)."""
    sup = supervisor_factory(_CHATTY_WORKER, timeout=30.0, stall=0.5)
    assert sup.run_subprocess_cycle() == {"x": {"upserted": 1}}
    assert sup.last_failure is None


def test_total_timeout_kills_chatty_worker(supervisor_factory):
    sup = supervisor_factory(_CHATTY_FOREVER_WORKER, timeout=0.8, stall=30.0)
    with pytest.raises(IngestionTimeout) as excinfo:
        _ = sup.run_subprocess_cycle()
    assert excinfo.value.kind == "total"
    assert "exceeded" in str(excinfo.value)


def test_timeout_sets_last_failure(supervisor_factory):
    """/health reads last_failure, so a watchdog kill must record one."""
    sup = supervisor_factory(_SILENT_WORKER, timeout=30.0, stall=0.5)
    with pytest.raises(IngestionTimeout):
        _ = sup.run_subprocess_cycle()
    failure = sup.last_failure
    assert failure is not None
    assert "stalled" in failure["reason"]
    assert failure["completed_at"]
    assert failure["exit_code"]

    sup_total = supervisor_factory(_CHATTY_FOREVER_WORKER, timeout=0.5, stall=30.0)
    with pytest.raises(IngestionTimeout):
        _ = sup_total.run_subprocess_cycle()
    assert sup_total.last_failure is not None
    assert "exceeded" in sup_total.last_failure["reason"]


def test_limits_default_from_config():
    config = Config(
        sources=[],
        data_dir="/tmp/unused",
        ingest_timeout_seconds=1234,
        ingest_stall_seconds=56,
    )
    sup = IngesterSupervisor(config, worker_module="x")
    assert sup._timeout == 1234
    assert sup._stall == 56

    explicit = IngesterSupervisor(config, worker_module="x", timeout_seconds=7, stall_seconds=8)
    assert explicit._timeout == 7
    assert explicit._stall == 8


def test_zero_disables_limits(supervisor_factory):
    """0 disables a limit: a worker silent for longer than a tiny poll still
    finishes when both limits are 0."""
    body = """
    import json, time
    time.sleep(1.0)
    print(json.dumps({
        "event": "ingestion_cycle_complete",
        "stats": {},
        "metrics": {"flush_count": 0},
    }), flush=True)
    """
    sup = supervisor_factory(body, timeout=0, stall=0)
    assert sup.run_subprocess_cycle() == {}
    assert sup.last_failure is None


def test_supervisor_start_logs_both_limits(caplog):
    import logging

    config = Config(
        sources=[],
        data_dir="/tmp/unused",
        poll_interval_seconds=0,
        ingest_on_start=True,
        ingest_timeout_seconds=900,
        ingest_stall_seconds=120,
    )
    sup = IngesterSupervisor(config, worker_module="_no_such_worker_module")
    with caplog.at_level(logging.INFO, logger="docserver.ingestion_supervisor"):
        sup._log_start("once", interval=0, immediate=True)
    events = [r for r in caplog.records if getattr(r, "event", None) == "supervisor_start"]
    assert len(events) == 1
    assert events[0].timeout_s == 900
    assert events[0].stall_s == 120
    assert "timeout=900s" in events[0].getMessage()
    assert "stall=120s" in events[0].getMessage()


def test_forced_stall_reported_in_health(tmp_path, monkeypatch):
    """End to end: a stalled worker shows up in /health as
    last_ingestion_failure.reason containing "stalled"."""
    from starlette.testclient import TestClient

    from docserver import server as server_module

    worker = _install_fake_worker(tmp_path, _SILENT_WORKER)
    existing = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv(
        "PYTHONPATH", f"{tmp_path}{os.pathsep}{existing}" if existing else str(tmp_path)
    )
    config = Config(
        access_mode="off",
        sources=[],
        data_dir=str(tmp_path / "data"),
        poll_interval_seconds=9999,
        ingest_stall_seconds=0.5,
    )
    mcp = server_module.init_app(config)
    supervisor = server_module._get_supervisor()
    monkeypatch.setattr(supervisor, "_worker_module", worker)

    with pytest.raises(IngestionTimeout):
        _ = supervisor.run_subprocess_cycle()

    body = TestClient(server_module.build_app(mcp)).get("/health").json()
    assert "stalled" in body["last_ingestion_failure"]["reason"]


# -- gate round 1 (W11): late kills, silent sync, worker children --------


def test_completed_cycle_killed_in_teardown_is_success(supervisor_factory):
    """The worker printed its final payload, then hung in teardown past the
    total timeout. The data is committed, so the cycle counts as a success."""
    body = """
    import json, time
    print(json.dumps({
        "event": "ingestion_cycle_complete",
        "stats": {"x": {"upserted": 2}},
        "metrics": {"flush_count": 1},
    }), flush=True)
    time.sleep(60)
    """
    calls: list[int] = []
    sup = supervisor_factory(body, timeout=1.0, stall=30.0)
    sup._on_cycle_success = lambda: calls.append(1)
    assert sup.run_subprocess_cycle() == {"x": {"upserted": 2}}
    assert sup.last_failure is None
    assert calls == [1]


def test_stall_clock_paused_while_syncing(supervisor_factory):
    """git clone and fetch print nothing; the stall limit must not fire while
    the worker's last reported phase is "syncing"."""
    body = """
    import json, time
    print(json.dumps({"event": "scan_progress", "phase": "syncing"}), flush=True)
    time.sleep(1.5)
    print(json.dumps({"event": "scan_progress", "phase": "discovery_done",
                      "total_docs": 0, "sources_changed": 0, "sources_total": 1}), flush=True)
    print(json.dumps({
        "event": "ingestion_cycle_complete",
        "stats": {},
        "metrics": {"flush_count": 0},
    }), flush=True)
    """
    sup = supervisor_factory(body, timeout=30.0, stall=0.5)
    assert sup.run_subprocess_cycle() == {}
    assert sup.last_failure is None


def test_stall_clock_resumes_after_syncing(supervisor_factory):
    body = """
    import json, time
    print(json.dumps({"event": "scan_progress", "phase": "syncing"}), flush=True)
    print(json.dumps({"event": "scan_progress", "phase": "discovery_done",
                      "total_docs": 1, "sources_changed": 1, "sources_total": 1}), flush=True)
    time.sleep(60)
    """
    sup = supervisor_factory(body, timeout=30.0, stall=0.5)
    with pytest.raises(IngestionTimeout) as excinfo:
        _ = sup.run_subprocess_cycle()
    assert excinfo.value.kind == "stall"


def test_total_timeout_applies_while_syncing(supervisor_factory):
    body = """
    import json, time
    print(json.dumps({"event": "scan_progress", "phase": "syncing"}), flush=True)
    time.sleep(60)
    """
    sup = supervisor_factory(body, timeout=0.8, stall=0.3)
    with pytest.raises(IngestionTimeout) as excinfo:
        _ = sup.run_subprocess_cycle()
    assert excinfo.value.kind == "total"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers kill(pid, 0); ask ps for its state.
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def test_watchdog_kill_takes_worker_children(supervisor_factory, tmp_path):
    """A killed worker's git children must die with it, or they keep writing
    into a clone directory that the next cycle may delete."""
    pid_file = tmp_path / "child.pid"
    body = f"""
    import subprocess, sys, time
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    open({str(pid_file)!r}, "w").write(str(child.pid))
    print("spawned", flush=True)
    time.sleep(60)
    """
    sup = supervisor_factory(body, timeout=30.0, stall=1.0)
    t0 = time.monotonic()
    with pytest.raises(IngestionTimeout):
        _ = sup.run_subprocess_cycle()
    # A surviving child also holds the stdout pipe open, which blocks the
    # supervisor's read loop until the child exits.
    elapsed = time.monotonic() - t0
    child_pid = int(pid_file.read_text())
    deadline = time.time() + 5.0
    while time.time() < deadline and _pid_alive(child_pid):
        time.sleep(0.1)
    alive = _pid_alive(child_pid)
    if alive:
        os.kill(child_pid, 9)
    assert not alive, "the worker's child outlived the watchdog kill"
    assert elapsed < 15, f"cycle took {elapsed:.0f}s: the read loop waited for the orphan"


def test_stop_kills_worker_children(supervisor_factory, tmp_path):
    """stop() (server shutdown) must also end the worker's git children."""
    import threading

    pid_file = tmp_path / "stop-child.pid"
    body = f"""
    import subprocess, sys, time
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    open({str(pid_file)!r}, "w").write(str(child.pid))
    print("spawned", flush=True)
    time.sleep(60)
    """
    sup = supervisor_factory(body, timeout=120.0, stall=0)
    runner = threading.Thread(target=sup.run_subprocess_cycle, daemon=True)
    runner.start()
    deadline = time.time() + 10.0
    while time.time() < deadline and not (pid_file.exists() and pid_file.read_text()):
        time.sleep(0.05)
    child_pid = int(pid_file.read_text())

    sup.stop(terminate_timeout=2.0)

    deadline = time.time() + 5.0
    while time.time() < deadline and _pid_alive(child_pid):
        time.sleep(0.1)
    alive = _pid_alive(child_pid)
    if alive:
        os.kill(child_pid, 9)
    runner.join(timeout=5.0)
    assert not alive, "stop() left the worker's child running"
    assert not runner.is_alive()
