"""Load limits for the public demo: chat allowances and the public search gate.

Everything here is in-process and in memory: the docs server is one process in one
container, so there is no shared store. A restart resets the counters, which is
acceptable for a demo. Private requests never come here.

- :class:`PublicChatLimiter`: each visitor (keyed on ``RequestAccess.client_ip``, the
  webapp-forwarded IP when the proxy secret matched, else the socket peer) may send
  ``per_hour`` chats in any rolling hour, and all visitors together ``per_day`` chats
  per UTC day. Thread-safe; memory is bounded (expired visitors are dropped, and at
  most ``max_visitors`` are tracked).
- :class:`SearchGate`: public searches run one at a time with a short queue. A search
  waits here *before* it reaches the embedding and reranking models, so a waiting
  public search never holds ``INFERENCE_SLOT``; private searches skip the gate and
  queue behind at most the one public search in flight.
"""

from __future__ import annotations

import contextlib
import math
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

HOUR_SECONDS = 3600.0
DEFAULT_MAX_VISITORS = 10_000
LIMIT_PREFIX = "The demo chat has reached its limit for now"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


@dataclass(frozen=True)
class ChatRefusal:
    """Why a public chat was refused, for the 429 body and its ``Retry-After``."""

    reason: str  # "visitor_hourly" or "daily_total"
    message: str
    retry_after_seconds: int


class PublicChatLimiter:
    """Per-visitor hourly and all-visitors daily allowances for public chat.

    :meth:`try_acquire` admits and counts a chat, or returns a :class:`ChatRefusal`
    and counts nothing. Only admitted chats count.
    """

    def __init__(
        self,
        per_hour: int,
        per_day: int,
        *,
        clock: Callable[[], float] = time.time,
        max_visitors: int = DEFAULT_MAX_VISITORS,
    ) -> None:
        for name, value in (
            ("per_hour", per_hour),
            ("per_day", per_day),
            ("max_visitors", max_visitors),
        ):
            if value < 1:
                raise ValueError(f"{name} must be a positive integer, got {value!r}")
        self.per_hour = per_hour
        self.per_day = per_day
        self.max_visitors = max_visitors
        self._clock = clock
        self._lock = threading.Lock()
        # Visitor -> times of their admitted chats within the last hour, ordered by
        # the latest admission (oldest first), so expired visitors sit at the front.
        self._visitors: OrderedDict[str, deque[float]] = OrderedDict()
        self._day: str = ""
        self._day_count = 0

    @property
    def tracked_visitors(self) -> int:
        with self._lock:
            return len(self._visitors)

    def _drop_expired(self, now: float) -> None:
        cutoff = now - HOUR_SECONDS
        while self._visitors:
            key, times = next(iter(self._visitors.items()))
            if times and times[-1] > cutoff:
                break
            del self._visitors[key]

    def try_acquire(self, visitor: str) -> ChatRefusal | None:
        """Admit one chat from *visitor* (counting it) or say why not."""
        with self._lock:
            now = self._clock()
            today = datetime.fromtimestamp(now, UTC)
            day = today.strftime("%Y-%m-%d")
            if day != self._day:
                self._day, self._day_count = day, 0
            self._drop_expired(now)

            if self._day_count >= self.per_day:
                midnight = datetime(today.year, today.month, today.day, tzinfo=UTC) + timedelta(
                    days=1
                )
                return ChatRefusal(
                    reason="daily_total",
                    message=(
                        f"{LIMIT_PREFIX}: the demo answers {_plural(self.per_day, 'message')} "
                        "a day across all visitors, and today's are used up. "
                        "Try again after midnight UTC."
                    ),
                    retry_after_seconds=max(1, math.ceil(midnight.timestamp() - now)),
                )

            times = self._visitors.get(visitor)
            if times is not None:
                cutoff = now - HOUR_SECONDS
                while times and times[0] <= cutoff:
                    times.popleft()
                if len(times) >= self.per_hour:
                    wait = max(1, math.ceil(times[0] + HOUR_SECONDS - now))
                    minutes = max(1, math.ceil(wait / 60))
                    return ChatRefusal(
                        reason="visitor_hourly",
                        message=(
                            f"{LIMIT_PREFIX}: each visitor can send "
                            f"{_plural(self.per_hour, 'message')} an hour. "
                            f"Try again in {_plural(minutes, 'minute')}."
                        ),
                        retry_after_seconds=wait,
                    )
            else:
                times = deque()
                self._visitors[visitor] = times

            times.append(now)
            self._visitors.move_to_end(visitor)
            self._day_count += 1
            while len(self._visitors) > self.max_visitors:
                self._visitors.popitem(last=False)
            return None


class SearchBusy(Exception):
    """The public search gate is full. The message is the user-facing text."""


def search_busy_message(in_flight: int, waiting: int) -> str:
    searches = f"{in_flight} search" if in_flight == 1 else f"{in_flight} searches"
    return (
        f"The demo search is busy: it runs {searches} at a time and {waiting} more "
        f"{'is' if waiting == 1 else 'are'} already waiting. Try again in a few seconds."
    )


class SearchGate:
    """At most *in_flight* public searches running and *waiting* queued; any more are
    refused at once with :class:`SearchBusy`. Thread-based: searches run on worker
    threads (REST routes via ``asyncio.to_thread``, MCP tool bodies, chat tools)."""

    def __init__(self, in_flight: int = 1, waiting: int = 2) -> None:
        if in_flight < 1 or waiting < 0:
            raise ValueError("in_flight must be >= 1 and waiting >= 0")
        self.in_flight = in_flight
        self.waiting = waiting
        self.message = search_busy_message(in_flight, waiting)
        self._lock = threading.Lock()
        self._slots = threading.Semaphore(in_flight)
        self._admitted = 0

    @property
    def admitted(self) -> int:
        """Searches running or waiting at the gate."""
        with self._lock:
            return self._admitted

    @contextlib.contextmanager
    def admit(self) -> Iterator[None]:
        """Run the ``with`` block as one public search, or raise :class:`SearchBusy`."""
        with self._lock:
            if self._admitted >= self.in_flight + self.waiting:
                raise SearchBusy(self.message)
            self._admitted += 1
        try:
            with self._slots:
                yield
        finally:
            with self._lock:
                self._admitted -= 1
