"""Unit tests for ``docserver.public_limits`` and the public chat settings in config."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from docserver.config import load_config
from docserver.embedding import INFERENCE_SLOT
from docserver.public_limits import PublicChatLimiter, SearchBusy, SearchGate

if TYPE_CHECKING:
    from pathlib import Path


class Clock:
    def __init__(self, start: float) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


# 10:00 UTC, so a few hours never cross midnight.
MORNING = datetime(2026, 12, 11, 10, 0, tzinfo=UTC).timestamp()


# ---------------------------------------------------------------------------
# PublicChatLimiter
# ---------------------------------------------------------------------------


def test_hourly_allowance_is_a_rolling_hour() -> None:
    clock = Clock(MORNING)
    limiter = PublicChatLimiter(per_hour=3, per_day=100, clock=clock)
    for minute in (0, 10, 20):
        clock.now = MORNING + minute * 60
        assert limiter.try_acquire("a") is None

    clock.now = MORNING + 30 * 60
    refusal = limiter.try_acquire("a")
    assert refusal is not None
    assert refusal.reason == "visitor_hourly"
    # The 00:00 chat leaves the window at 01:00, 30 minutes from now.
    assert refusal.retry_after_seconds == 30 * 60
    assert refusal.message == (
        "The demo chat has reached its limit for now: each visitor can send 3 messages an "
        "hour. Try again in 30 minutes."
    )
    assert limiter.try_acquire("b") is None

    clock.now = MORNING + 60 * 60 + 1
    assert limiter.try_acquire("a") is None
    assert limiter.try_acquire("a") is not None  # 00:10 and 00:20 are still in the window


def test_refusals_do_not_count() -> None:
    clock = Clock(MORNING)
    limiter = PublicChatLimiter(per_hour=1, per_day=2, clock=clock)
    assert limiter.try_acquire("a") is None
    for _ in range(5):
        assert limiter.try_acquire("a") is not None
    assert limiter.try_acquire("b") is None  # the daily total is 2, not 7
    refusal = limiter.try_acquire("c")
    assert refusal is not None and refusal.reason == "daily_total"


def test_daily_total_resets_at_midnight_utc() -> None:
    clock = Clock(datetime(2026, 12, 11, 23, 0, tzinfo=UTC).timestamp())
    limiter = PublicChatLimiter(per_hour=10, per_day=2, clock=clock)
    assert limiter.try_acquire("a") is None
    assert limiter.try_acquire("b") is None
    refusal = limiter.try_acquire("c")
    assert refusal is not None
    assert refusal.reason == "daily_total"
    assert refusal.retry_after_seconds == 3600
    assert refusal.message == (
        "The demo chat has reached its limit for now: the demo answers 2 messages a day "
        "across all visitors, and today's are used up. Try again after midnight UTC."
    )
    clock.now += 3600
    assert limiter.try_acquire("c") is None


def test_singular_wording() -> None:
    clock = Clock(MORNING)
    limiter = PublicChatLimiter(per_hour=1, per_day=100, clock=clock)
    assert limiter.try_acquire("a") is None
    clock.now += 3600 - 30
    refusal = limiter.try_acquire("a")
    assert refusal is not None
    assert refusal.message.endswith("can send 1 message an hour. Try again in 1 minute.")


def test_memory_is_bounded() -> None:
    clock = Clock(MORNING)
    limiter = PublicChatLimiter(per_hour=5, per_day=10_000, clock=clock, max_visitors=50)
    for n in range(200):
        assert limiter.try_acquire(f"v{n}") is None
    assert limiter.tracked_visitors == 50

    # Visitors whose chats have all left the window are forgotten.
    clock.now += 3601
    assert limiter.try_acquire("late") is None
    assert limiter.tracked_visitors == 1


def test_limiter_is_thread_safe() -> None:
    limiter = PublicChatLimiter(per_hour=50, per_day=10_000)
    admitted: list[bool] = []
    lock = threading.Lock()
    start = threading.Barrier(20)

    def worker() -> None:
        start.wait()
        for _ in range(10):
            ok = limiter.try_acquire("same-visitor") is None
            with lock:
                admitted.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(admitted) == 200
    assert admitted.count(True) == 50


@pytest.mark.parametrize("field", ["per_hour", "per_day", "max_visitors"])
def test_limiter_rejects_non_positive_settings(field: str) -> None:
    settings = {"per_hour": 1, "per_day": 1, "max_visitors": 1, field: 0}
    with pytest.raises(ValueError, match=field):
        PublicChatLimiter(**settings)


# ---------------------------------------------------------------------------
# SearchGate
# ---------------------------------------------------------------------------


def _hold(gate: SearchGate, release: threading.Event, running: list[int]) -> threading.Thread:
    def body() -> None:
        with gate.admit():
            running.append(1)
            release.wait(10)

    thread = threading.Thread(target=body, daemon=True)
    thread.start()
    return thread


def _wait_for(condition: object, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():  # type: ignore[operator]
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.005)


def test_gate_runs_one_queues_two_refuses_the_rest() -> None:
    gate = SearchGate(in_flight=1, waiting=2)
    release = threading.Event()
    running: list[int] = []
    threads = [_hold(gate, release, running) for _ in range(3)]
    _wait_for(lambda: gate.admitted == 3)
    time.sleep(0.05)
    assert len(running) == 1  # one runs, two wait

    # A waiting public search holds no inference slot.
    assert INFERENCE_SLOT.acquire(blocking=False)
    INFERENCE_SLOT.release()

    with pytest.raises(SearchBusy) as excinfo, gate.admit():
        pass
    assert str(excinfo.value) == (
        "The demo search is busy: it runs 1 search at a time and 2 more are already "
        "waiting. Try again in a few seconds."
    )

    release.set()
    for t in threads:
        t.join(5)
    assert len(running) == 3
    assert gate.admitted == 0
    with gate.admit():  # free again
        pass


def test_gate_frees_its_place_when_the_search_fails() -> None:
    gate = SearchGate(in_flight=1, waiting=0)
    with pytest.raises(RuntimeError), gate.admit():
        raise RuntimeError("search failed")
    assert gate.admitted == 0
    with gate.admit():
        pass


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def _write_config(tmp_path: Path, extra: str = "") -> str:
    path = tmp_path / "sources.yaml"
    path.write_text("sources: []\n" + extra)
    return str(path)


def test_public_chat_defaults(tmp_path: Path) -> None:
    config = load_config(_write_config(tmp_path))
    assert config.public_chat_per_hour == 10
    assert config.public_chat_per_day == 200
    assert config.public_chat_model == "claude-haiku-5-5"


def test_public_chat_from_env_over_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write_config(
        tmp_path,
        "public_chat_per_hour: 4\npublic_chat_per_day: 40\npublic_chat_model: yaml-model\n",
    )
    config = load_config(path)
    assert (config.public_chat_per_hour, config.public_chat_per_day) == (4, 40)
    assert config.public_chat_model == "yaml-model"

    monkeypatch.setenv("DOCSERVER_PUBLIC_CHAT_PER_HOUR", "5")
    monkeypatch.setenv("DOCSERVER_PUBLIC_CHAT_PER_DAY", " 50 ")
    monkeypatch.setenv("DOCSERVER_PUBLIC_CHAT_MODEL", "claude-sonnet-5-5")
    config = load_config(path)
    assert (config.public_chat_per_hour, config.public_chat_per_day) == (5, 50)
    assert config.public_chat_model == "claude-sonnet-5-5"


def test_empty_env_means_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCSERVER_PUBLIC_CHAT_PER_HOUR", "")
    monkeypatch.setenv("DOCSERVER_PUBLIC_CHAT_MODEL", "  ")
    config = load_config(_write_config(tmp_path))
    assert config.public_chat_per_hour == 10
    assert config.public_chat_model == "claude-haiku-5-5"


@pytest.mark.parametrize("value", ["0", "-3", "ten", "1.5"])
@pytest.mark.parametrize(
    "var", ["DOCSERVER_PUBLIC_CHAT_PER_HOUR", "DOCSERVER_PUBLIC_CHAT_PER_DAY"]
)
def test_bad_limits_refuse_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, var: str, value: str
) -> None:
    monkeypatch.setenv(var, value)
    with pytest.raises(ValueError, match=f"{var} must be a whole number of 1 or more"):
        load_config(_write_config(tmp_path))
