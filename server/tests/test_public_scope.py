"""Public scope: an anonymous request sees only public sources and cannot write (W4).

The app runs in ``enforce`` mode with a fake JWKS, over one public source
(``pubdocs``) and one private source whose name holds a colon (``privy:ledger``,
F26). Every private string carries a marker: the source name contains ``privy``
and its titles, paths and text contain ``zanzibarquokka``. An anonymous caller
then sweeps:

- every REST route, enumerated from the app's route table, each against an
  explicit expectation in :data:`REST_EXPECTATIONS` (a route without one fails
  the test, so a new route needs a scope decision);
- every MCP tool, enumerated from ``tools/list``, against :data:`MCP_CALLS`;
- every chat tool through ``_execute_chat_tool`` with the public scope, and a
  chat request whose fake model calls every tool it is offered.

No body or header may contain a private marker, and every write is refused and
leaves its store unchanged. A bearer-token (private) request checks that the
private data is really there, so the sweep is not vacuous.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from anthropic.types import TextBlock, ToolUseBlock
from starlette.routing import Route
from starlette.testclient import TestClient

import docserver.access as access_module
import docserver.knowledge_base as kb_module
import docserver.server as server_module
from docserver import tools
from docserver.access import Scope, hash_service_token
from docserver.config import Config, RepoSource
from docserver.knowledge_base import KnowledgeBase

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    import httpx

TEAM = "myteam.cloudflareaccess.com"
BEARER = "owner-service-token"
PUBLIC_SOURCE = "pubdocs"
PRIVATE_SOURCE = "privy:ledger"
PRIVATE_MARKERS = ("privy", "zanzibarquokka")
PUBLIC_MARKER = "pelicanmarmot"

PUBLIC_PARENT = f"{PUBLIC_SOURCE}:guide.md"
PRIVATE_PARENT = f"{PRIVATE_SOURCE}:hidden/zanzibarquokka-plan.md"
PRIVATE_CHUNK = f"{PRIVATE_PARENT}#chunk0"
MISSING_ID = "nosuchsource:nothing.md"

PUBLIC = Scope.public(frozenset({PUBLIC_SOURCE}))
PRIVATE = Scope.private("test")

REFUSAL_SUFFIX = "is not available in the public demo: the demo is read-only"


# The one place a response may repeat a private ID: the not-found message for an ID
# the caller sent itself. It says nothing the caller did not know, and it reads the
# same for a missing ID (see the MISSING_ID checks).
_ECHOED_NOT_FOUND = re.compile(
    "Document '(?:"
    + "|".join(re.escape(i) for i in (PRIVATE_PARENT, PRIVATE_CHUNK))
    + ")' not found."
)


def assert_no_leak(text: str, where: str) -> None:
    lowered = _ECHOED_NOT_FOUND.sub("", text).lower()
    for marker in PRIVATE_MARKERS:
        assert marker not in lowered, f"{where} leaks {marker!r}: {text[:400]}"


def assert_response_clean(response: httpx.Response, where: str) -> None:
    assert_no_leak(response.text, f"{where} body")
    assert_no_leak(json.dumps(dict(response.headers)), f"{where} headers")


# ---------------------------------------------------------------------------
# The seeded app
# ---------------------------------------------------------------------------


def _seed(kb: KnowledgeBase, doc_id: str, source: str, path: str, title: str, text: str) -> None:
    base = {"source": source, "file_path": path, "title": title, "type": "documentation"}
    kb.upsert_document(
        doc_id, "", {**base, "is_chunk": False, "total_chunks": 1, "size_bytes": len(text)}
    )
    kb.upsert_document(
        f"{doc_id}#chunk0",
        text,
        {**base, "chunk_index": 0, "total_chunks": 1, "is_chunk": True, "section_path": title},
    )


@dataclass
class Seeded:
    client: TestClient
    cycles: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture(scope="module")
def seeded(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Seeded]:
    root = tmp_path_factory.mktemp("public-scope")
    public_repo = root / "public-repo"
    private_repo = root / "private-repo"
    (private_repo / "hidden").mkdir(parents=True)
    public_repo.mkdir()
    (public_repo / "guide.md").write_text(f"# Guide\n\nThe {PUBLIC_MARKER} harbour guide.\n")
    (private_repo / "hidden" / "zanzibarquokka-plan.md").write_text("zanzibarquokka secrets\n")

    config = Config(
        sources=[
            RepoSource(name=PUBLIC_SOURCE, path=str(public_repo), public=True),
            RepoSource(name=PRIVATE_SOURCE, path=str(private_repo)),
        ],
        data_dir=str(root / "data"),
        poll_interval_seconds=9999,
        access_mode="enforce",
        access_team_domain=TEAM,
        access_auds=["a" * 64],
        service_tokens={"owner": hash_service_token(BEARER)},
    )

    async def no_jwks(_url: str) -> dict[str, Any]:  # anonymous requests never get here
        raise AssertionError("JWKS fetched for a request without a JWT")

    with patch.object(access_module, "fetch_jwks", no_jwks):
        mcp = server_module.init_app(config)
        kb = server_module._get_kb()
        _seed(
            kb,
            PUBLIC_PARENT,
            PUBLIC_SOURCE,
            "guide.md",
            "Harbour guide",
            f"The {PUBLIC_MARKER} harbour guide explains the lighthouse and the harbour port.",
        )
        _seed(
            kb,
            PRIVATE_PARENT,
            PRIVATE_SOURCE,
            "hidden/zanzibarquokka-plan.md",
            "Zanzibarquokka ledger plan",
            "The zanzibarquokka ledger: harbour lighthouse port accounts and the "
            "zanzibarquokka family budget. Harbour harbour lighthouse lighthouse.",
        )
        kb.update_source_check(PRIVATE_SOURCE, error="git fetch failed for privy:ledger")
        kb.update_source_check(PUBLIC_SOURCE)
        server_module._get_bookmarks().add(PRIVATE_PARENT, "default")
        server_module._get_conversations().create(
            [
                {"role": "user", "content": "What is in the zanzibarquokka ledger?"},
                {"role": "assistant", "content": "The privy:ledger budget."},
            ],
            page_context={"source": PRIVATE_SOURCE},
        )
        supervisor = server_module._get_supervisor()
        cycles: list[dict[str, Any]] = []
        with (
            TestClient(server_module.build_app(mcp, config)) as test_client,
            patch.object(
                supervisor,
                "run_subprocess_cycle",
                side_effect=lambda **kwargs: cycles.append(kwargs) or {},
            ),
        ):
            yield Seeded(client=test_client, cycles=cycles)
        kb.close()


@pytest.fixture
def client(seeded: Seeded) -> TestClient:
    server_module._invalidate_inventory_cache()
    return seeded.client


OWNER = {"Authorization": f"Bearer {BEARER}"}


# ---------------------------------------------------------------------------
# The private data is really there (the sweep below is not vacuous)
# ---------------------------------------------------------------------------


def test_owner_sees_the_private_source(client: TestClient) -> None:
    assert client.get("/api/session", headers=OWNER).json() == {"scope": "private"}
    assert client.get(f"/api/documents/{PRIVATE_PARENT}", headers=OWNER).status_code == 200
    names = {s["source"] for s in client.get("/api/sources/tree", headers=OWNER).json()["sources"]}
    assert names == {PUBLIC_SOURCE, PRIVATE_SOURCE}
    hits = client.get("/api/search", params={"q": "zanzibarquokka"}, headers=OWNER).json()
    assert PRIVATE_PARENT in {h["doc_id"] for h in hits}
    assert "privy" in client.get("/health", headers=OWNER).text
    assert client.get("/api/bookmarks", headers=OWNER).json()[0]["doc_id"] == PRIVATE_PARENT


# ---------------------------------------------------------------------------
# /health caches its per-source summary until an ingestion cycle finishes (issue 23)
# ---------------------------------------------------------------------------


def test_health_twice_runs_the_summary_query_once(client: TestClient) -> None:
    server_module._invalidate_sources_summary_cache()
    kb = server_module._get_kb()
    with patch.object(kb, "get_sources_summary", wraps=kb.get_sources_summary) as summary:
        first = client.get("/health", headers=OWNER).json()
        second = client.get("/health", headers=OWNER).json()
    assert summary.call_count == 1
    assert first["sources"] == second["sources"]
    assert {s["source"] for s in first["sources"]} == {PUBLIC_SOURCE, PRIVATE_SOURCE}


def test_a_finished_cycle_drops_the_cached_summary(client: TestClient) -> None:
    server_module._invalidate_sources_summary_cache()
    kb = server_module._get_kb()
    on_cycle_success = server_module._get_supervisor()._on_cycle_success
    assert on_cycle_success is not None
    with patch.object(kb, "get_sources_summary", wraps=kb.get_sources_summary) as summary:
        client.get("/health", headers=OWNER)
        on_cycle_success()
        client.get("/health", headers=OWNER)
        client.get("/health", headers=OWNER)
    assert summary.call_count == 2


def test_public_health_after_a_cached_private_one_shows_only_public(
    client: TestClient,
) -> None:
    """The cache holds every source; a public /health must filter it to its own.

    The private source has a failed check (``warning``), so a public status built
    from the unfiltered summary would read ``degraded``.
    """
    server_module._invalidate_sources_summary_cache()
    kb = server_module._get_kb()
    with patch.object(kb, "get_sources_summary", wraps=kb.get_sources_summary) as summary:
        private = client.get("/health", headers=OWNER).json()
        public = client.get("/health")
    assert summary.call_count == 1, "the public /health must be served from the cache"
    assert {s["source"] for s in private["sources"]} == {PUBLIC_SOURCE, PRIVATE_SOURCE}
    assert private["status"] == "degraded"
    assert public.status_code == 200
    assert public.json()["status"] == "healthy"
    assert_response_clean(public, "public /health after a cached private one")


# ---------------------------------------------------------------------------
# REST: every route in the route table, anonymously
# ---------------------------------------------------------------------------


def _first_conversation_id() -> str:
    return server_module._get_conversations().list_all()[0]["id"]


def _refused(response: httpx.Response) -> None:
    assert response.status_code == 403, response.text
    error = response.json()["error"]
    assert REFUSAL_SUFFIX in error


def _not_found_like_missing(client: TestClient, template: str, private_id: str) -> None:
    private = client.get(template.format(private_id))
    missing = client.get(template.format(MISSING_ID))
    assert private.status_code == missing.status_code == 404
    assert private.json() == missing.json()


def _check_health(client: TestClient) -> list[httpx.Response]:
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"status", "chat_available", "sources"}
    assert body["sources"] == [{"source": PUBLIC_SOURCE, "repo_url": None, "branch": "main"}]
    return [response]


def _check_session(client: TestClient) -> list[httpx.Response]:
    response = client.get("/api/session")
    assert response.json() == {"scope": "public"}
    return [response]


def _check_rescan(client: TestClient) -> list[httpx.Response]:
    responses = [client.post("/rescan"), client.post(f"/rescan?source={PRIVATE_SOURCE}")]
    for response in responses:
        _refused(response)
    return responses


def _check_tree(client: TestClient) -> list[httpx.Response]:
    response = client.get("/api/tree")
    assert [s["source"] for s in response.json()] == [PUBLIC_SOURCE]
    return [response]


def _check_sources_tree(client: TestClient) -> list[httpx.Response]:
    response = client.get("/api/sources/tree")
    assert [s["source"] for s in response.json()["sources"]] == [PUBLIC_SOURCE]
    return [response]


def _check_source_tree(client: TestClient) -> list[httpx.Response]:
    public = client.get(f"/api/sources/{PUBLIC_SOURCE}/tree")
    assert [f["doc_id"] for f in public.json()["files"]] == [PUBLIC_PARENT]
    private = client.get(f"/api/sources/{PRIVATE_SOURCE}/tree")
    missing = client.get("/api/sources/nosuchsource/tree")
    assert private.status_code == missing.status_code == 404
    assert private.json() == missing.json()
    return [public, private, missing]


def _check_documents(client: TestClient) -> list[httpx.Response]:
    public = client.get(f"/api/documents/{PUBLIC_PARENT}")
    assert public.status_code == 200
    _not_found_like_missing(client, "/api/documents/{}", PRIVATE_PARENT)
    _not_found_like_missing(client, "/api/documents/{}", PRIVATE_CHUNK)
    return [public, client.get(f"/api/documents/{PRIVATE_PARENT}")]


def _check_files(client: TestClient) -> list[httpx.Response]:
    public = client.get(f"/api/files/{PUBLIC_PARENT}")
    assert public.status_code == 200
    assert PUBLIC_MARKER in public.text
    _not_found_like_missing(client, "/api/files/{}", PRIVATE_PARENT)
    return [public, client.get(f"/api/files/{PRIVATE_PARENT}")]


def _check_search(client: TestClient) -> list[httpx.Response]:
    out = []
    for params in (
        {"q": "zanzibarquokka"},
        {"q": "harbour lighthouse"},
        {"q": "harbour", "source": PRIVATE_SOURCE},
    ):
        response = client.get("/api/search", params=params)
        assert response.status_code == 200
        assert {h["source"] for h in response.json()} <= {PUBLIC_SOURCE}
        out.append(response)
    assert PUBLIC_PARENT in {h["doc_id"] for h in out[1].json()}
    return out


def _check_conversations(client: TestClient) -> list[httpx.Response]:
    response = client.get("/api/conversations")
    _refused(response)
    return [response]


def _check_conversation_get(client: TestClient) -> list[httpx.Response]:
    response = client.get(f"/api/conversations/{_first_conversation_id()}")
    _refused(response)
    return [response]


def _check_conversation_delete(client: TestClient) -> list[httpx.Response]:
    conv_id = _first_conversation_id()
    response = client.delete(f"/api/conversations/{conv_id}")
    _refused(response)
    assert server_module._get_conversations().get(conv_id) is not None
    return [response]


def _check_bookmarks_get(client: TestClient) -> list[httpx.Response]:
    response = client.get("/api/bookmarks")
    _refused(response)
    return [response]


def _check_bookmarks_post(client: TestClient) -> list[httpx.Response]:
    response = client.post("/api/bookmarks", json={"doc_id": PUBLIC_PARENT})
    _refused(response)
    assert not server_module._get_bookmarks().is_bookmarked(PUBLIC_PARENT, "default")
    return [response]


def _check_bookmarks_check(client: TestClient) -> list[httpx.Response]:
    response = client.post("/api/bookmarks/check", json={"doc_ids": [PUBLIC_PARENT]})
    _refused(response)
    return [response]


def _check_bookmark_delete(client: TestClient) -> list[httpx.Response]:
    response = client.delete(f"/api/bookmarks/{PRIVATE_PARENT}")
    _refused(response)
    assert server_module._get_bookmarks().is_bookmarked(PRIVATE_PARENT, "default")
    return [response]


def _check_chat(path: str) -> Callable[[TestClient], list[httpx.Response]]:
    def check(client: TestClient) -> list[httpx.Response]:
        return _chat_sweep(client, path)

    return check


def _check_mcp(client: TestClient) -> list[httpx.Response]:
    return _mcp_sweep(client)


# (path, method) -> the anonymous check. HEAD is Starlette's automatic twin of GET.
REST_EXPECTATIONS: dict[tuple[str, str], Callable[[TestClient], list[httpx.Response]]] = {
    ("/mcp", "*"): _check_mcp,
    ("/health", "GET"): _check_health,
    ("/api/session", "GET"): _check_session,
    ("/rescan", "POST"): _check_rescan,
    ("/api/tree", "GET"): _check_tree,
    ("/api/sources/tree", "GET"): _check_sources_tree,
    ("/api/sources/{name}/tree", "GET"): _check_source_tree,
    ("/api/documents/{doc_id:path}", "GET"): _check_documents,
    ("/api/files/{doc_id:path}", "GET"): _check_files,
    ("/api/search", "GET"): _check_search,
    ("/api/chat", "POST"): _check_chat("/api/chat"),
    ("/api/chat/stream", "POST"): _check_chat("/api/chat/stream"),
    ("/api/conversations", "GET"): _check_conversations,
    ("/api/conversations/{conv_id}", "GET"): _check_conversation_get,
    ("/api/conversations/{conv_id}", "DELETE"): _check_conversation_delete,
    ("/api/bookmarks", "GET"): _check_bookmarks_get,
    ("/api/bookmarks", "POST"): _check_bookmarks_post,
    ("/api/bookmarks/check", "POST"): _check_bookmarks_check,
    ("/api/bookmarks/{doc_id:path}", "DELETE"): _check_bookmark_delete,
}


def _route_table(client: TestClient) -> set[tuple[str, str]]:
    routes: set[tuple[str, str]] = set()
    for route in client.app.routes:  # type: ignore[attr-defined]
        assert isinstance(route, Route), f"unexpected route type {type(route).__name__}"
        methods = (route.methods or {"*"}) - {"HEAD"}
        routes |= {(route.path, method) for method in methods}
    return routes


def test_every_route_has_a_public_scope_decision(client: TestClient) -> None:
    routes = _route_table(client)
    assert routes == set(REST_EXPECTATIONS), (
        f"routes without an expectation: {sorted(routes - set(REST_EXPECTATIONS))}; "
        f"expectations for no route: {sorted(set(REST_EXPECTATIONS) - routes)}"
    )


@pytest.mark.parametrize("route", sorted(REST_EXPECTATIONS), ids=lambda r: f"{r[1]} {r[0]}")
def test_anonymous_route_leaks_nothing(
    client: TestClient, seeded: Seeded, route: tuple[str, str]
) -> None:
    for response in REST_EXPECTATIONS[route](client):
        assert_response_clean(response, f"{route[1]} {response.request.url.path}")
    assert seeded.cycles == [], "a public request started an ingestion cycle"


# ---------------------------------------------------------------------------
# MCP: initialize, tools/list and every tool, anonymously
# ---------------------------------------------------------------------------

_MCP_HEADERS = {"Accept": "application/json, text/event-stream"}

# Tool -> the argument sets to call it with, and whether public scope is refused.
MCP_CALLS: dict[str, tuple[list[dict[str, Any]], bool]] = {
    "search_docs": (
        [
            {"query": "zanzibarquokka"},
            {"query": "harbour lighthouse"},
            {"query": "harbour", "source": PRIVATE_SOURCE},
        ],
        False,
    ),
    "query_docs": (
        [{}, {"source": PRIVATE_SOURCE}, {"title_contains": "zanzibarquokka"}],
        False,
    ),
    "get_document": (
        [{"doc_id": PUBLIC_PARENT}, {"doc_id": PRIVATE_PARENT}, {"doc_id": PRIVATE_CHUNK}],
        False,
    ),
    "list_sources": ([{}], False),
    "ingestion_status": ([{}], True),
    "reindex": ([{}, {"source": PRIVATE_SOURCE}, {"source": "nosuchsource"}], True),
    "get_bookmarks": ([{}], True),
}


def _rpc(client: TestClient, method: str, params: dict[str, Any]) -> tuple[httpx.Response, Any]:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    response = client.post("/mcp", json=body, headers=_MCP_HEADERS)
    assert response.status_code == 200, response.text
    data = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    return response, json.loads(data[-1])["result"]


def _tool_text(result: dict[str, Any]) -> str:
    return "".join(c.get("text", "") for c in result["content"])


def _mcp_sweep(client: TestClient) -> list[httpx.Response]:
    responses: list[httpx.Response] = []
    init_params = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "sweep", "version": "1"},
    }
    response, result = _rpc(client, "initialize", init_params)
    responses.append(response)
    assert "list_sources" in result["instructions"]

    response, result = _rpc(client, "tools/list", {})
    responses.append(response)
    listed = {t["name"] for t in result["tools"]}
    assert listed == set(MCP_CALLS), f"tools without a public-scope decision: {listed}"

    for name, (arg_sets, refused) in MCP_CALLS.items():
        for args in arg_sets:
            response, result = _rpc(client, "tools/call", {"name": name, "arguments": args})
            responses.append(response)
            text = _tool_text(result)
            if refused:
                assert result["isError"], (name, args, text)
                assert REFUSAL_SUFFIX in text, (name, args, text)
            elif name == "get_document" and args["doc_id"] != PUBLIC_PARENT:
                assert result["isError"]
                assert text.endswith(f"Document '{args['doc_id']}' not found."), text
            else:
                assert not result["isError"], (name, args, text)
    return responses


def test_mcp_list_sources_and_search_show_the_public_source(client: TestClient) -> None:
    _, result = _rpc(client, "tools/call", {"name": "list_sources", "arguments": {}})
    assert [s["source"] for s in json.loads(_tool_text(result))] == [PUBLIC_SOURCE]
    args = {"query": "harbour lighthouse"}
    _, result = _rpc(client, "tools/call", {"name": "search_docs", "arguments": args})
    assert PUBLIC_PARENT in _tool_text(result)


# ---------------------------------------------------------------------------
# Chat: the tools with a public scope, and a chat whose model calls them all
# ---------------------------------------------------------------------------

CHAT_INPUTS: dict[str, list[dict[str, Any]]] = {
    "search_docs": [
        {"query": "the zanzibarquokka ledger"},
        {"query": "harbour", "source": PRIVATE_SOURCE},
    ],
    "query_docs": [{}, {"source": PRIVATE_SOURCE}, {"file_path_contains": "hidden"}],
    "get_document": [{"doc_id": PRIVATE_PARENT}, {"doc_id": PRIVATE_CHUNK}],
    "list_sources": [{}],
    "get_bookmarks": [{}],
}


def test_every_chat_tool_with_the_public_scope(client: TestClient) -> None:
    kb = server_module._get_kb()
    assert {t["name"] for t in server_module.CHAT_TOOLS} == set(CHAT_INPUTS)
    for name, inputs in CHAT_INPUTS.items():
        for tool_input in inputs:
            text = server_module._execute_chat_tool(kb, name, tool_input, scope=PUBLIC)
            assert_no_leak(text, f"chat tool {name}({tool_input})")
    bookmarks = server_module._execute_chat_tool(kb, "get_bookmarks", {}, scope=PUBLIC)
    assert REFUSAL_SUFFIX in bookmarks
    assert [t["name"] for t in server_module.chat_tools_for(PUBLIC)] == [
        "search_docs",
        "query_docs",
        "get_document",
        "list_sources",
    ]
    assert "get_bookmarks" not in server_module.chat_instructions(PUBLIC)


def test_inventory_is_cached_per_scope(client: TestClient) -> None:
    kb = server_module._get_kb()
    private = server_module._get_cached_inventory(kb, None)
    public = server_module._get_cached_inventory(kb, PUBLIC.allowed_sources)
    assert PRIVATE_SOURCE in private
    assert PUBLIC_SOURCE in public
    assert_no_leak(public, "public inventory")


def _tool_block(index: int, name: str, tool_input: dict[str, Any]) -> MagicMock:
    block = MagicMock(spec=ToolUseBlock)
    block.type = "tool_use"
    block.id = f"tool_{index}"
    block.name = name
    block.input = tool_input
    return block


def _text_block(text: str) -> MagicMock:
    block = MagicMock(spec=TextBlock)
    block.type = "text"
    block.text = text
    return block


@dataclass
class _FakeResponse:
    stop_reason: str
    content: list[Any]
    usage: Any = None


def _chat_sweep(client: TestClient, path: str) -> list[httpx.Response]:
    """POST a chat whose model calls every tool it is offered with every input,
    and check what the model was sent: instructions, tool list and tool results."""
    sent: list[str] = []
    offered: list[set[str]] = []

    def create(**kwargs: Any) -> _FakeResponse:
        sent.append(json.dumps(kwargs["system"]) + json.dumps(kwargs["messages"], default=str))
        offered.append({t["name"] for t in kwargs["tools"]})
        if len(sent) == 1:
            blocks = [
                _tool_block(i, name, tool_input)
                for i, (name, tool_input) in enumerate(
                    (name, tool_input)
                    for name, inputs in CHAT_INPUTS.items()
                    for tool_input in inputs
                )
            ]
            return _FakeResponse("tool_use", blocks)
        return _FakeResponse("end_turn", [_text_block("Done.")])

    mock_client = MagicMock()
    mock_client.messages.create.side_effect = create
    server_module._anthropic_client = None
    server_module._anthropic_client_class = None
    with (
        patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}),
        patch("docserver.server.anthropic.Anthropic", MagicMock(return_value=mock_client)),
    ):
        response = client.post(
            path,
            json={"message": "Tell me about the harbour", "page_context": {"source": "x"}},
        )
    server_module._anthropic_client = None
    server_module._anthropic_client_class = None
    assert response.status_code == 200, response.text
    assert len(sent) == 2
    assert offered == [{"search_docs", "query_docs", "get_document", "list_sources"}] * 2
    for n, text in enumerate(sent):
        assert_no_leak(text, f"{path} model call {n}")
    # The tool results reached the model (so the check above saw them).
    assert PUBLIC_SOURCE in sent[1]
    if path.endswith("/stream"):
        return [_without_tool_call_inputs(response)]
    return [response]


@dataclass
class _Body:
    """A response stand-in for the leak check: the text to check, the real headers."""

    text: str
    headers: Any
    request: Any


def _without_tool_call_inputs(response: httpx.Response) -> Any:
    """The SSE body without its ``tool_call`` events, once each is checked to echo
    exactly an input the (fake) model chose: a caller can make the model name any
    source, so the echo tells it nothing. Every other event is checked in full."""
    chosen = [i for inputs in CHAT_INPUTS.values() for i in inputs]
    kept: list[str] = []
    for event in response.text.replace("\r\n", "\n").split("\n\n"):
        if event.startswith("event: tool_call"):
            data = json.loads(event.split("data: ", 1)[1])
            assert data["input"] in chosen, data
            continue
        kept.append(event)
    assert any(e.startswith("event: reply") for e in kept), response.text
    return _Body("\n\n".join(kept), response.headers, response.request)


# ---------------------------------------------------------------------------
# The knowledge base, method by method
# ---------------------------------------------------------------------------

ONLY_PUBLIC = frozenset({PUBLIC_SOURCE})


def test_kb_read_methods_filter_by_source(client: TestClient) -> None:
    kb = server_module._get_kb()
    reads: dict[str, Callable[[frozenset[str]], object]] = {
        "search_detailed": lambda a: kb.search_detailed("zanzibarquokka", allowed_sources=a),
        "search_documents_detailed": lambda a: kb.search_documents_detailed(
            "zanzibarquokka harbour", allowed_sources=a
        ),
        "_bm25_search_chunks": lambda a: kb._bm25_search_chunks("harbour", allowed_sources=a),
        "_dense_search": lambda a: kb._dense_search("harbour", n_results=10, allowed_sources=a),
        "query_documents": lambda a: kb.query_documents(allowed_sources=a),
        "get_document": lambda a: kb.get_document(PRIVATE_CHUNK, allowed_sources=a),
        "get_full_document": lambda a: kb.get_full_document(PRIVATE_PARENT, allowed_sources=a),
        "get_document_tree": lambda a: kb.get_document_tree(allowed_sources=a),
        "get_sources_summary": lambda a: kb.get_sources_summary(allowed_sources=a),
        "get_source_files": lambda a: kb.get_source_files(PRIVATE_SOURCE, allowed_sources=a),
        "_get_parent_metadata": lambda a: kb._get_parent_metadata(
            {PRIVATE_PARENT, PUBLIC_PARENT}, allowed_sources=a
        ),
    }
    for name, read in reads.items():
        unscoped = json.dumps(read(None), default=lambda o: getattr(o, "__dict__", str(o)))
        assert "zanzibarquokka" in unscoped.lower() or "privy" in unscoped, (name, unscoped)
        for allowed in (ONLY_PUBLIC, frozenset()):
            out = json.dumps(read(allowed), default=lambda o: getattr(o, "__dict__", str(o)))
            assert_no_leak(out, f"{name}(allowed_sources={set(allowed)})")
    empty = frozenset[str]()
    assert kb.query_documents(allowed_sources=empty) == []
    assert kb.get_document(PUBLIC_PARENT, allowed_sources=empty) is None
    assert kb.search_detailed("harbour", allowed_sources=empty).results == []
    with pytest.raises(TypeError, match="frozenset"):
        kb.query_documents(allowed_sources=PRIVATE_SOURCE)  # type: ignore[arg-type]


def test_kb_read_methods_require_allowed_sources() -> None:
    """No default: a call site that forgets the scope fails instead of reading everything."""
    import inspect

    for name in (
        "_dense_search",
        "_bm25_search_chunks",
        "_l1_candidates",
        "_get_parent_metadata",
        "search",
        "search_detailed",
        "search_documents",
        "search_documents_detailed",
        "query_documents",
        "get_document",
        "get_full_document",
        "get_document_tree",
        "get_sources_summary",
        "get_source_files",
    ):
        param = inspect.signature(getattr(KnowledgeBase, name)).parameters["allowed_sources"]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY, name
        assert param.default is inspect.Parameter.empty, name


# ---------------------------------------------------------------------------
# F15: private chunks that outrank every public one do not starve public search
# ---------------------------------------------------------------------------


def test_public_results_survive_higher_ranked_private_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Small candidate lists, so six strong private chunks fill each leg on their own.
    monkeypatch.setattr(kb_module, "_RRF_CANDIDATE_K", 3)
    kb = KnowledgeBase(str(tmp_path / "data"), rerank_candidates=3)
    try:
        for n in range(6):
            _seed(
                kb,
                f"{PRIVATE_SOURCE}:lighthouse-{n}.md",
                PRIVATE_SOURCE,
                f"lighthouse-{n}.md",
                "Lighthouse keeper rota",
                "Lighthouse keeper rota: the lighthouse keeper rota for the lighthouse.",
            )
        _seed(
            kb,
            PUBLIC_PARENT,
            PUBLIC_SOURCE,
            "guide.md",
            "Harbour guide",
            "A harbour guide. It mentions the lighthouse once, among boats and tides.",
        )
        query = "lighthouse keeper rota"
        everything = kb.search_documents_detailed(query, allowed_sources=None).results
        assert everything, "no results at all"
        assert all(r["source"] == PRIVATE_SOURCE for r in everything), (
            "precondition: private chunks must fill the candidate lists"
        )

        docs = kb.search_documents_detailed(query, allowed_sources=ONLY_PUBLIC).results
        assert [r["doc_id"] for r in docs] == [PUBLIC_PARENT]
        chunks = kb.search_detailed(query, allowed_sources=ONLY_PUBLIC).results
        assert [r["doc_id"] for r in chunks] == [f"{PUBLIC_PARENT}#chunk0"]
    finally:
        kb.close()


def test_refusal_message_says_what_and_why() -> None:
    message = tools.public_refusal("Re-indexing")
    assert message == (
        "Re-indexing is not available in the public demo: the demo is read-only "
        "and shows only public documentation."
    )
