"""Public chat and public search under load limits (W5).

The app runs in ``enforce`` mode over one public source. A request with no
credential is anonymous (public scope); ``Authorization: Bearer`` with the owner's
token is private. The webapp's proxy secret makes ``X-Docs-Client-IP`` the
visitor's IP, so one test client can stand in for many visitors.

Public chat must not read or write ``conversations.db``, is limited per visitor
per hour and in total per day, runs on the public model with at most three tool
rounds, sends ``x-llm-user: demo`` to the LLM gateway, and refuses a message over
2,000 characters. Public searches queue at a gate (one running, two waiting); a
fourth is refused at once, and private searches never wait there.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from anthropic.types import TextBlock, ToolUseBlock
from starlette.testclient import TestClient

import docserver.server as server_module
from docserver.access import Scope, hash_service_token
from docserver.config import Config, RepoSource
from docserver.knowledge_base import SearchOutcome, SearchTimings

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

TEAM = "myteam.cloudflareaccess.com"
BEARER = "owner-service-token"
PROXY_SECRET = "proxy-secret-for-tests"
PUBLIC_SOURCE = "pubdocs"
OWNER = {"Authorization": f"Bearer {BEARER}"}
CHAT_PATHS = ("/api/chat", "/api/chat/stream")

HOURLY_LIMIT = (
    "The demo chat has reached its limit for now: each visitor can send 10 messages an "
    "hour. Try again in 60 minutes."
)
DAILY_LIMIT = (
    "The demo chat has reached its limit for now: the demo answers 3 messages a day across "
    "all visitors, and today's are used up. Try again after midnight UTC."
)
SEARCH_BUSY = (
    "The demo search is busy: it runs 1 search at a time and 2 more are already waiting. "
    "Try again in a few seconds."
)


def visitor(ip: str) -> dict[str, str]:
    """Headers the webapp sends for a visitor at *ip* (no credential: public scope)."""
    return {"X-Docs-Proxy-Secret": PROXY_SECRET, "X-Docs-Client-IP": ip}


# ---------------------------------------------------------------------------
# The app
# ---------------------------------------------------------------------------


@dataclass
class App:
    config: Config
    client: TestClient
    created: list[dict[str, Any]] = field(default_factory=list)


def _config(tmp_path: Path, **overrides: Any) -> Config:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    settings: dict[str, Any] = {
        "sources": [RepoSource(name=PUBLIC_SOURCE, path=str(repo), public=True)],
        "data_dir": str(tmp_path / "data"),
        "poll_interval_seconds": 0,
        "ingest_on_start": False,
        "access_mode": "enforce",
        "access_team_domain": TEAM,
        "access_auds": ["a" * 64],
        "service_tokens": {"owner": hash_service_token(BEARER)},
        "proxy_secret": PROXY_SECRET,
    }
    settings.update(overrides)
    return Config(**settings)


def _start(config: Config) -> TestClient:
    mcp = server_module.init_app(config)
    kb = server_module._get_kb()
    base = {"source": PUBLIC_SOURCE, "file_path": "guide.md", "title": "Guide"}
    kb.upsert_document(
        f"{PUBLIC_SOURCE}:guide.md", "", {**base, "is_chunk": False, "total_chunks": 1}
    )
    kb.upsert_document(
        f"{PUBLIC_SOURCE}:guide.md#chunk0",
        "The harbour guide explains the lighthouse.",
        {**base, "chunk_index": 0, "total_chunks": 1, "is_chunk": True},
    )
    return TestClient(server_module.build_app(mcp, config))


@pytest.fixture(autouse=True)
def _reset_chat_state() -> Iterator[None]:
    server_module._anthropic_client = None
    server_module._anthropic_client_class = None
    server_module._chat_model_valid = True
    server_module._chat_model_error = None
    with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}):
        yield
    server_module._anthropic_client = None
    server_module._anthropic_client_class = None
    kb = server_module._kb
    if kb is not None:
        kb.close()


@pytest.fixture
def app(tmp_path: Path) -> App:
    config = _config(tmp_path)
    return App(config=config, client=_start(config))


# ---------------------------------------------------------------------------
# A fake model
# ---------------------------------------------------------------------------


@dataclass
class _FakeResponse:
    stop_reason: str
    content: list[Any]
    usage: Any = None


def _text(text: str = "The answer.") -> MagicMock:
    block = MagicMock(spec=TextBlock)
    block.type = "text"
    block.text = text
    return block


def _tool(index: int) -> MagicMock:
    block = MagicMock(spec=ToolUseBlock)
    block.type = "tool_use"
    block.id = f"tool_{index}"
    block.name = "list_sources"
    block.input = {}
    return block


class FakeModel:
    """Records every ``messages.create`` call. With ``loop=True`` it asks for a tool
    every time, so only the server's iteration cap ends the chat, unless the call
    sets ``tool_choice`` to ``none``: then it answers in text, as the API does."""

    def __init__(self, *, loop: bool = False) -> None:
        self.loop = loop
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def create(self, **kwargs: Any) -> _FakeResponse:
        with self._lock:
            self.calls.append(kwargs)
            n = len(self.calls)
        if self.loop and kwargs.get("tool_choice") != {"type": "none"}:
            return _FakeResponse("tool_use", [_tool(n)])
        return _FakeResponse("end_turn", [_text()])

    def patch(self) -> Any:
        client = MagicMock()
        client.messages.create.side_effect = self.create
        server_module._anthropic_client = None
        server_module._anthropic_client_class = None
        return patch("docserver.server.anthropic.Anthropic", MagicMock(return_value=client))


def _chat(
    client: TestClient,
    path: str,
    headers: dict[str, str] | None = None,
    **body: Any,
) -> httpx.Response:
    return client.post(path, json={"message": "Where is the lighthouse?", **body}, headers=headers)


def _reply(response: httpx.Response) -> dict[str, Any]:
    """The reply payload of either chat endpoint."""
    assert response.status_code == 200, response.text
    if response.headers["content-type"].startswith("text/event-stream"):
        for event in response.text.replace("\r\n", "\n").split("\n\n"):
            if event.startswith("event: reply"):
                return json.loads(event.split("data: ", 1)[1])
            assert not event.startswith("event: error"), response.text
        raise AssertionError(f"no reply event: {response.text}")
    return response.json()


# ---------------------------------------------------------------------------
# No stored chats in public scope
# ---------------------------------------------------------------------------


def _conversation_rows(config: Config) -> list[tuple[Any, ...]]:
    path = os.path.join(config.data_dir, "conversations.db")
    with closing(sqlite3.connect(path)) as conn, conn:
        return conn.execute("SELECT * FROM conversations ORDER BY id").fetchall()


@pytest.mark.parametrize("path", CHAT_PATHS)
@pytest.mark.parametrize("with_id", [True, False], ids=["existing-id", "no-id"])
def test_public_chat_leaves_conversations_db_unchanged(app: App, path: str, with_id: bool) -> None:
    owner_id = server_module._get_conversations().create(
        [
            {"role": "user", "content": "the owner's question"},
            {"role": "assistant", "content": "the owner's answer"},
        ]
    )
    before = _conversation_rows(app.config)
    assert len(before) == 1

    body: dict[str, Any] = {
        "history": [
            {"role": "user", "content": "earlier question"},
            {"role": "assistant", "content": "earlier answer"},
        ]
    }
    if with_id:
        body["conversation_id"] = owner_id
    model = FakeModel()
    with model.patch():
        reply = _reply(_chat(app.client, path, visitor("203.0.113.1"), **body))

    assert reply["conversation_id"] is None
    assert reply["reply"] == "The answer."
    assert _conversation_rows(app.config) == before
    # The history came from the request body only, never from the stored chat.
    sent = json.dumps(model.calls[0]["messages"])
    assert "earlier question" in sent
    assert "the owner's" not in sent


def test_private_chat_still_stores_and_updates(app: App) -> None:
    model = FakeModel()
    with model.patch():
        first = _reply(_chat(app.client, "/api/chat", OWNER))
        assert first["conversation_id"]
        second = _reply(
            _chat(app.client, "/api/chat", OWNER, conversation_id=first["conversation_id"])
        )
    assert second["conversation_id"] == first["conversation_id"]
    assert len(_conversation_rows(app.config)) == 1


# ---------------------------------------------------------------------------
# Rate limits
# ---------------------------------------------------------------------------


def test_eleventh_public_chat_in_an_hour_gets_429(app: App) -> None:
    model = FakeModel()
    with model.patch():
        # Both endpoints draw on the same per-visitor allowance.
        for n in range(10):
            response = _chat(app.client, CHAT_PATHS[n % 2], visitor("203.0.113.7"))
            _reply(response)

        for path in CHAT_PATHS:
            refused = _chat(app.client, path, visitor("203.0.113.7"))
            assert refused.status_code == 429, refused.text
            # The stream endpoint answers before it opens the stream.
            assert refused.headers["content-type"].startswith("application/json")
            assert refused.json() == {"error": HOURLY_LIMIT}
            assert refused.json()["error"].startswith(
                "The demo chat has reached its limit for now"
            )
            assert int(refused.headers["retry-after"]) > 0

        # Another visitor, and the owner, are unaffected.
        _reply(_chat(app.client, "/api/chat", visitor("203.0.113.8")))
        for _ in range(12):
            _reply(_chat(app.client, "/api/chat", {**OWNER, **visitor("203.0.113.7")}))
    assert len(model.calls) == 10 + 1 + 12


def test_without_the_proxy_secret_the_peer_is_the_visitor(app: App) -> None:
    """A forged X-Docs-Client-IP without the secret does not buy a fresh allowance."""
    model = FakeModel()
    with model.patch():
        for n in range(10):
            _reply(_chat(app.client, "/api/chat", {"X-Docs-Client-IP": f"198.51.100.{n}"}))
        refused = _chat(app.client, "/api/chat", {"X-Docs-Client-IP": "198.51.100.99"})
    assert refused.status_code == 429
    assert refused.json() == {"error": HOURLY_LIMIT}


def test_public_chat_daily_total_across_visitors(tmp_path: Path) -> None:
    config = _config(tmp_path, public_chat_per_day=3)
    client = _start(config)
    model = FakeModel()
    with model.patch():
        for n in range(3):
            _reply(_chat(client, "/api/chat", visitor(f"203.0.113.{n}")))
        for path in CHAT_PATHS:
            refused = _chat(client, path, visitor("203.0.113.50"))
            assert refused.status_code == 429, refused.text
            assert refused.json() == {"error": DAILY_LIMIT}
        _reply(_chat(client, "/api/chat/stream", OWNER))
    assert len(model.calls) == 4


def test_a_refused_chat_does_not_count(app: App) -> None:
    """A message over the length limit is refused before the allowance is touched."""
    model = FakeModel()
    with model.patch():
        for _ in range(12):
            response = _chat(app.client, "/api/chat", visitor("203.0.113.9"), message="x" * 2001)
            assert response.status_code == 400
        _reply(_chat(app.client, "/api/chat", visitor("203.0.113.9")))


# ---------------------------------------------------------------------------
# Model, attribution, tool rounds, input caps
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", CHAT_PATHS)
def test_public_chat_uses_the_public_model_and_demo_user(app: App, path: str) -> None:
    model = FakeModel()
    with model.patch():
        _reply(_chat(app.client, path, visitor("203.0.113.1")))
        _reply(_chat(app.client, path, OWNER))
    public, private = model.calls
    assert public["model"] == "claude-haiku-5-5" == app.config.public_chat_model
    assert public["extra_headers"] == {"x-llm-user": "demo"}
    # Private chat is as before: the chat model, and no attribution header.
    assert private["model"] == server_module.CHAT_MODEL
    assert "extra_headers" not in private


def test_public_chat_model_comes_from_config(tmp_path: Path) -> None:
    client = _start(_config(tmp_path, public_chat_model="claude-sonnet-5-5"))
    model = FakeModel()
    with model.patch():
        _reply(_chat(client, "/api/chat", visitor("203.0.113.1")))
    assert model.calls[0]["model"] == "claude-sonnet-5-5"


@pytest.mark.parametrize("path", CHAT_PATHS)
def test_public_chat_stops_after_three_tool_rounds(app: App, path: str) -> None:
    public = FakeModel(loop=True)
    with public.patch():
        _chat(app.client, path, visitor("203.0.113.1"))
    assert len(public.calls) == 1 + 3

    private = FakeModel(loop=True)
    with private.patch():
        _chat(app.client, path, OWNER)
    assert len(private.calls) == 1 + server_module.CHAT_MAX_TOOL_ITERATIONS


@pytest.mark.parametrize("path", CHAT_PATHS)
@pytest.mark.parametrize(("headers", "rounds"), [(visitor("203.0.113.1"), 3), (OWNER, None)])
def test_chat_answers_in_text_at_the_round_cap(
    app: App, path: str, headers: dict[str, str], rounds: int | None
) -> None:
    """A model that keeps asking for tools still gets one text answer: only the
    call after the last allowed round carries ``tool_choice`` ``none``."""
    rounds = rounds or server_module.CHAT_MAX_TOOL_ITERATIONS
    model = FakeModel(loop=True)
    with model.patch():
        reply = _reply(_chat(app.client, path, headers))
    assert reply["reply"] == "The answer."
    assert len(model.calls) == rounds + 1
    assert [c.get("tool_choice") for c in model.calls[:-1]] == [None] * rounds
    assert model.calls[-1]["tool_choice"] == {"type": "none"}
    assert model.calls[-1]["tools"]


class MuteAtCapModel(FakeModel):
    """Like production on 2026-12-16: with ``tool_choice`` ``none`` and a last user
    turn of tool results only, the model ends its turn with no text. It answers only
    when that turn also asks it, in text, to answer now."""

    def create(self, **kwargs: Any) -> _FakeResponse:
        with self._lock:
            self.calls.append(kwargs)
            n = len(self.calls)
        if kwargs.get("tool_choice") != {"type": "none"}:
            return _FakeResponse("tool_use", [_tool(n)])
        last = kwargs["messages"][-1]["content"]
        asked = isinstance(last, list) and any(
            isinstance(b, dict) and b.get("type") == "text" for b in last
        )
        return _FakeResponse("end_turn", [_text()] if asked else [])


@pytest.mark.parametrize("path", CHAT_PATHS)
def test_chat_final_call_asks_the_model_to_answer_after_the_tool_results(
    app: App, path: str
) -> None:
    """At the cap the last user turn holds the tool results, then one text block that
    asks for the answer: without it the model may end its turn with no text."""
    model = MuteAtCapModel(loop=True)
    with model.patch():
        reply = _reply(_chat(app.client, path, visitor("203.0.113.1")))
    assert reply["reply"] == "The answer."
    last = model.calls[-1]["messages"][-1]["content"]
    assert [b["type"] for b in last[:-1]] and all(b["type"] == "tool_result" for b in last[:-1])
    assert last[-1] == {"type": "text", "text": server_module.CHAT_FINAL_ANSWER_PROMPT}
    asks = [
        b
        for m in model.calls[-1]["messages"]
        if m["role"] == "user" and isinstance(m["content"], list)
        for b in m["content"]
        if isinstance(b, dict) and b.get("type") == "text"
    ]
    assert len(asks) == 1  # only the final call's turn asks


@pytest.mark.parametrize("path", CHAT_PATHS)
def test_chat_round_cap_is_logged_only_when_it_applies(
    app: App, path: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="docserver.server")
    with FakeModel().patch():
        _reply(_chat(app.client, path, visitor("203.0.113.1")))
    assert not [r for r in caplog.records if getattr(r, "event", "") == "chat_round_cap"]

    with FakeModel(loop=True).patch():
        _reply(_chat(app.client, path, visitor("203.0.113.1")))
    capped = [r for r in caplog.records if getattr(r, "event", "") == "chat_round_cap"]
    assert len(capped) == 1
    assert capped[0].iterations == 3  # type: ignore[attr-defined]


@pytest.mark.parametrize("path", CHAT_PATHS)
def test_public_message_over_2000_characters_is_400(app: App, path: str) -> None:
    model = FakeModel()
    with model.patch():
        refused = _chat(app.client, path, visitor("203.0.113.1"), message="x" * 2001)
        assert refused.status_code == 400
        assert refused.json() == {
            "error": "Your message is 2,001 characters long; the demo chat accepts at most "
            "2,000. Shorten it and send it again."
        }
        _reply(_chat(app.client, path, visitor("203.0.113.1"), message="x" * 2000))
        _reply(_chat(app.client, path, OWNER, message="x" * 5000))
    assert len(model.calls) == 2


def test_public_history_is_cut_to_the_last_ten_messages(app: App) -> None:
    history = [
        {"role": "user" if n % 2 == 0 else "assistant", "content": f"turn {n}"} for n in range(14)
    ]
    model = FakeModel()
    with model.patch():
        _reply(_chat(app.client, "/api/chat", visitor("203.0.113.1"), history=history))
    contents = [m["content"] for m in model.calls[0]["messages"]]
    assert contents == [f"turn {n}" for n in range(4, 14)] + ["Where is the lighthouse?"]


def _history_of(total: int, items: int = 10, early: int = 0) -> list[dict[str, str]]:
    """*early* messages of 5,000 characters, then *items* messages totalling *total*."""
    sizes = [total // items] * items
    sizes[-1] += total - sum(sizes)
    history = [{"role": "user", "content": "e" * 5000} for _ in range(early)]
    history += [
        {"role": "user" if n % 2 == 0 else "assistant", "content": "h" * size}
        for n, size in enumerate(sizes)
    ]
    return history


HISTORY_TOO_LONG = (
    "This conversation is too long for the demo chat (limit: 20,000 characters of "
    "history). Start a new chat."
)


@pytest.mark.parametrize("path", CHAT_PATHS)
def test_public_history_over_20000_characters_is_400(app: App, path: str) -> None:
    model = FakeModel()
    with model.patch():
        refused = _chat(app.client, path, visitor("203.0.113.1"), history=_history_of(20_001))
        assert refused.status_code == 400, refused.text
        assert refused.json() == {"error": HISTORY_TOO_LONG}

        _reply(_chat(app.client, path, visitor("203.0.113.1"), history=_history_of(20_000)))
        # Only the last ten messages count: older ones are dropped, not measured.
        _reply(
            _chat(app.client, path, visitor("203.0.113.1"), history=_history_of(20_000, early=4))
        )
        _reply(_chat(app.client, path, OWNER, history=_history_of(60_000)))
    assert len(model.calls) == 3


def test_a_history_refusal_does_not_count(app: App) -> None:
    model = FakeModel()
    with model.patch():
        for _ in range(12):
            refused = _chat(
                app.client, "/api/chat", visitor("203.0.113.9"), history=_history_of(20_001)
            )
            assert refused.status_code == 400
        _reply(_chat(app.client, "/api/chat", visitor("203.0.113.9")))


# ---------------------------------------------------------------------------
# The public search gate
# ---------------------------------------------------------------------------


class BlockingSearch:
    """Stands in for ``search_documents_detailed`` / ``search_detailed``: a public
    search (``allowed_sources`` set) blocks until released; a private one returns."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.public_running = 0
        self.public_peak = 0
        self.public_entered = 0
        self.private_calls = 0

    def __call__(self, *_args: Any, allowed_sources: Any, **_kwargs: Any) -> SearchOutcome[Any]:
        if allowed_sources is None:
            with self.lock:
                self.private_calls += 1
            return SearchOutcome(results=[], timings=SearchTimings())
        with self.lock:
            self.public_entered += 1
            self.public_running += 1
            self.public_peak = max(self.public_peak, self.public_running)
        try:
            assert self.release.wait(10), "a blocked public search was never released"
        finally:
            with self.lock:
                self.public_running -= 1
        return SearchOutcome(results=[], timings=SearchTimings())


async def _wait_until(condition: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


async def test_fourth_public_search_gets_429_and_private_still_runs(app: App) -> None:
    kb = server_module._get_kb()
    search = BlockingSearch()
    asgi = server_module.build_app(server_module.create_mcp(app.config), app.config)

    def client_from(ip: str) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=asgi, client=(ip, 40000))
        return httpx.AsyncClient(transport=transport, base_url="http://test")

    with patch.object(kb, "search_documents_detailed", search):
        async with client_from("203.0.113.20") as anon, client_from("203.0.113.21") as owner:
            queued = [
                asyncio.create_task(anon.get("/api/search", params={"q": f"harbour {n}"}))
                for n in range(3)
            ]
            await _wait_until(lambda: search.public_entered >= 1)
            await asyncio.sleep(0.3)  # let the other two reach the gate
            assert search.public_running == 1, "public searches ran side by side"

            fourth = await asyncio.wait_for(anon.get("/api/search", params={"q": "x"}), 3)
            assert fourth.status_code == 429, fourth.text
            assert fourth.json() == {"error": SEARCH_BUSY}

            private = await asyncio.wait_for(
                owner.get("/api/search", params={"q": "harbour"}, headers=OWNER), 3
            )
            assert private.status_code == 200, private.text
            assert search.private_calls == 1

            search.release.set()
            done = await asyncio.wait_for(asyncio.gather(*queued), 10)
    assert [r.status_code for r in done] == [200, 200, 200]
    assert search.public_peak == 1
    assert search.public_entered == 3


def _occupy_gate(n: int) -> tuple[threading.Event, list[threading.Thread]]:
    """Fill the public search gate with *n* holders (one running, the rest waiting)."""
    gate = server_module._public_search_gate
    release = threading.Event()

    def hold() -> None:
        with gate.admit():
            release.wait(10)

    threads = [threading.Thread(target=hold, daemon=True) for _ in range(n)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 5
    while gate.admitted < n:
        assert time.monotonic() < deadline, "the gate did not fill"
        time.sleep(0.01)
    return release, threads


def test_chat_search_tool_in_public_scope_meets_the_gate(app: App) -> None:
    kb = server_module._get_kb()
    public = Scope.public(frozenset({PUBLIC_SOURCE}))
    search = BlockingSearch()
    search.release.set()
    release, threads = _occupy_gate(3)
    try:
        with patch.object(kb, "search_detailed", search):
            text = server_module._execute_chat_tool(
                kb, "search_docs", {"query": "harbour"}, scope=public
            )
            assert text == SEARCH_BUSY
            assert search.public_entered == 0
            private = server_module._execute_chat_tool(
                kb, "search_docs", {"query": "harbour"}, scope=Scope.private("test")
            )
            assert private != SEARCH_BUSY
            assert search.private_calls == 1
    finally:
        release.set()
        for t in threads:
            t.join(5)


def test_mcp_search_in_public_scope_meets_the_gate(app: App) -> None:
    headers = {"Accept": "application/json, text/event-stream"}
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "search_docs", "arguments": {"query": "harbour"}},
    }

    def result(response: httpx.Response) -> dict[str, Any]:
        assert response.status_code == 200, response.text
        data = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
        return json.loads(data[-1])["result"]

    release, threads = _occupy_gate(3)
    try:
        with TestClient(server_module.build_app(server_module.create_mcp(app.config))) as client:
            anon = result(client.post("/mcp", json=call, headers=headers))
            assert anon["isError"] is True
            # mcp prefixes every tool error with "Error executing tool search_docs: ".
            assert anon["content"][0]["text"].endswith(SEARCH_BUSY)

            owner = result(client.post("/mcp", json=call, headers={**headers, **OWNER}))
            assert owner.get("isError") is not True, owner
    finally:
        release.set()
        for t in threads:
            t.join(5)
