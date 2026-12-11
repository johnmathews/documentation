"""The HTTP contract between the server and the webapp.

The webapp declares the shapes it reads as hand-written TypeScript in
``webapp/src/lib/api.ts``; there is no shared schema or codegen. These tests
parse that file, call the real routes on a seeded server, and compare, so a
change on either side that would break the other fails here instead of at
runtime in the browser (evaluation finding F24; contracts C1 and C2).

Every exported interface is either mapped to the responses that carry it
(``_MAPPED``) or listed in ``_UNMAPPED`` with the reason, so a new interface
cannot slip past unchecked.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from starlette.testclient import TestClient

import docserver.server as server_module
from docserver.config import _DEFAULT_DOC_TYPES, Config, RepoSource

if TYPE_CHECKING:
    from collections.abc import Iterator

SERVER_SRC = Path(__file__).resolve().parents[1] / "src" / "docserver"
API_TS = Path(__file__).resolve().parents[2] / "webapp" / "src" / "lib" / "api.ts"

Json = dict[str, Any]

# ---------------------------------------------------------------------------
# Parsing api.ts
# ---------------------------------------------------------------------------

_INTERFACE_RE = re.compile(r"^export interface (\w+)\s*\{(.*?)^\}", re.DOTALL | re.MULTILINE)
_FIELD_RE = re.compile(r"^\s*(\w+)(\?)?\s*:\s*(.+?)\s*;?\s*$")
_STRING_LITERAL_RE = re.compile(r'"([^"]+)"')


def _api_ts() -> str:
    return API_TS.read_text()


def _ts_interfaces() -> dict[str, dict[str, tuple[bool, str]]]:
    """Interface name -> {field: (optional, type text)}. Comment lines are skipped."""
    out: dict[str, dict[str, tuple[bool, str]]] = {}
    for name, body in _INTERFACE_RE.findall(_api_ts()):
        fields: dict[str, tuple[bool, str]] = {}
        for line in body.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("//", "/*", "*")):
                continue
            match = _FIELD_RE.match(line)
            if match:
                fields[match.group(1)] = (match.group(2) == "?", match.group(3))
        out[name] = fields
    return out


def _ts_doc_types() -> tuple[str, ...]:
    """The members of ``DocType``, whether it is a literal union or derives from an array."""
    source = _api_ts()
    union = re.search(r"^export type DocType\s*=\s*([^;]+);", source, re.MULTILINE)
    assert union, "api.ts no longer declares `export type DocType`"
    derived = re.fullmatch(r"\(typeof (\w+)\)\[number\]", union.group(1).strip())
    if derived is None:
        return tuple(_STRING_LITERAL_RE.findall(union.group(1)))
    array = re.search(
        rf"^export const {derived.group(1)}\s*=\s*\[(.*?)\]\s*as const", source, re.DOTALL | re.M
    )
    assert array, f"DocType derives from {derived.group(1)}, which api.ts does not declare"
    return tuple(_STRING_LITERAL_RE.findall(array.group(1)))


def _ts_search_params() -> set[str]:
    """The query parameters ``searchDocuments`` can send to /api/search."""
    body = re.search(r"export async function searchDocuments\(.*?\n\}", _api_ts(), re.DOTALL)
    assert body, "api.ts no longer declares searchDocuments"
    text = body.group(0)
    names = set(re.findall(r"params\.(?:set|append)\(\s*\"(\w+)\"", text))
    init = re.search(r"new URLSearchParams\(\{([^}]*)\}\)", text)
    if init:
        names |= set(re.findall(r"(\w+)\s*:", init.group(1)))
    return names


# ---------------------------------------------------------------------------
# Reading the server's own source, for shapes no request can produce
# ---------------------------------------------------------------------------


def _dict_literals(path: Path, key: str) -> Iterator[dict[str, ast.expr]]:
    """Each dict literal in *path* that has the constant key *key*, as {key: value node}."""
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Dict):
            keys = {
                k.value: v
                for k, v in zip(node.keys, node.values, strict=True)
                if isinstance(k, ast.Constant) and isinstance(k.value, str)
            }
            if key in keys:
                yield keys


def _api_search_param_names() -> set[str]:
    """Every literal name ``api_search`` reads with ``.get`` or ``.getlist``."""
    tree = ast.parse((SERVER_SRC / "server.py").read_text())
    handler = next(
        (
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "api_search"
        ),
        None,
    )
    assert handler is not None, "server.py no longer defines api_search"
    return {
        call.args[0].value
        for call in ast.walk(handler)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr in {"get", "getlist"}
        and call.args
        and isinstance(call.args[0], ast.Constant)
        and isinstance(call.args[0].value, str)
    }


# ---------------------------------------------------------------------------
# A seeded server and the responses it sends
# ---------------------------------------------------------------------------

_PARENT = "docs:setup.md"
_NOT_DOCS = "docs:CHANGELOG.md"


def _seed_doc(doc_id: str, title: str, chunk: str, doc_type: str) -> None:
    kb = server_module._get_kb()
    source, file_path = doc_id.split(":", 1)
    base = {"source": source, "file_path": file_path, "title": title, "type": doc_type}
    kb.upsert_document(
        doc_id,
        chunk,
        {
            **base,
            "created_at": "2025-06-01T00:00:00+00:00",
            "modified_at": "2025-07-15T00:00:00+00:00",
            "size_bytes": len(chunk),
            "is_chunk": False,
            "total_chunks": 1,
        },
    )
    kb.upsert_document(
        f"{doc_id}#chunk0",
        chunk,
        {**base, "chunk_index": 0, "total_chunks": 1, "is_chunk": True, "section_path": title},
    )


@pytest.fixture(scope="module")
def client(tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    config = Config(
        access_mode="off",
        sources=[RepoSource(name="docs", path="https://github.com/example/docs.git")],
        data_dir=str(tmp_path_factory.mktemp("contract") / "data"),
        poll_interval_seconds=9999,
    )
    mcp = server_module.init_app(config)
    _seed_doc(_PARENT, "Setup Guide", "The web server listens on port 8080.", "documentation")
    _seed_doc(_NOT_DOCS, "Changelog", "Changed the default port to 8080.", "not-docs")
    server_module._get_conversations().create(
        [{"role": "user", "content": "Which port?"}, {"role": "assistant", "content": "8080."}],
        page_context={"source": "docs", "category": "guides"},
    )
    yield TestClient(server_module.build_app(mcp))


def _ok(response: Any) -> Any:
    assert response.status_code in (200, 201), f"{response.request.url}: {response.status_code}"
    return response.json()


@pytest.fixture(scope="module")
def responses(client: TestClient) -> dict[str, list[Json]]:
    """Interface name -> every object of that shape the server sent."""
    tree = _ok(client.get("/api/sources/docs/tree"))
    bulk = _ok(client.get("/api/sources/tree"))
    health = _ok(client.get("/health"))
    search = _ok(client.get("/api/search", params={"q": "port"}))
    document = _ok(client.get(f"/api/documents/{_PARENT}"))
    conversations = _ok(client.get("/api/conversations"))
    conversation = _ok(client.get(f"/api/conversations/{conversations[0]['id']}"))
    _ok(client.post("/api/bookmarks", json={"doc_id": _PARENT}))
    bookmarks = _ok(client.get("/api/bookmarks"))

    # POST /rescan starts a real ingestion cycle on a thread; stub the cycle.
    supervisor = server_module._get_supervisor()
    original = supervisor.run_subprocess_cycle
    supervisor.run_subprocess_cycle = lambda **_kwargs: {}  # type: ignore[method-assign]
    try:
        rescan = _ok(client.post("/rescan"))
    finally:
        supervisor.run_subprocess_cycle = original  # type: ignore[method-assign]

    return {
        "TreeDocument": tree["files"] + [f for s in bulk["sources"] for f in s["files"]],
        "SourceTree": [tree, *bulk["sources"]],
        "AllSourcesTree": [bulk],
        "FullDocument": [document],
        "SearchResult": search,
        "HealthStatus": [health],
        "HealthSource": health["sources"],
        "ConversationSummary": conversations,
        "ConversationFull": [conversation],
        "ChatMessage": conversation["messages"],
        "PageContext": [conversation["page_context"]],
        "BookmarkEntry": bookmarks,
        "ScanTriggerResponse": [rescan],
        "SessionInfo": [_ok(client.get("/api/session"))],
    }


_MAPPED = (
    "TreeDocument",
    "SourceTree",
    "AllSourcesTree",
    "FullDocument",
    "SearchResult",
    "HealthStatus",
    "HealthSource",
    "ConversationSummary",
    "ConversationFull",
    "ChatMessage",
    "PageContext",
    "BookmarkEntry",
    "ScanTriggerResponse",
    "SessionInfo",
)

_UNMAPPED: dict[str, str] = {
    "ScanStats": "built by the ingestion worker; test_scan_stats_keys_match checks the literal",
    "ScanProgress": "only set during a live cycle; test_scan_progress_matches checks the literals",
    "ChatResponse": "the /api/chat/stream reply event needs a live model; "
    "test_chat_reply_keys_match checks the literal",
    "ScanSummary": "client-side total that summariseScan builds from ScanStats",
    "SearchFilters": "client-side options; test_search_params_are_read_by_the_server covers them",
    "SearchResponse": "client-side wrapper: the body is SearchResult[] (mapped), and degraded comes "
    "from the X-Search-Degraded header (test_server.py::test_api_search_degraded_header)",
    "StreamCallbacks": "client-side callback table for streamChat",
}

# Contracts C1 and C2 name the exact key set, so the server may not send a
# key the webapp does not declare either.
_EXACT = ("TreeDocument", "SearchResult", "SessionInfo")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_every_interface_is_mapped_or_listed() -> None:
    """(f) A new or renamed interface must be mapped, or listed with a reason."""
    declared = set(_ts_interfaces())
    assert declared, f"found no interfaces in {API_TS}; has the file moved?"
    assert not set(_MAPPED) & set(_UNMAPPED), "an interface is both mapped and unmapped"
    unaccounted = sorted(declared - set(_MAPPED) - set(_UNMAPPED))
    assert not unaccounted, f"api.ts declares {unaccounted}; add them to _MAPPED or _UNMAPPED"
    stale = sorted((set(_MAPPED) | set(_UNMAPPED)) - declared)
    assert not stale, f"api.ts no longer declares {stale}; remove them from this test"


@pytest.mark.parametrize("interface", _MAPPED)
def test_declared_fields_are_sent(responses: dict[str, list[Json]], interface: str) -> None:
    """(a) Every field the webapp declares appears in the server's responses."""
    items = responses[interface]
    assert items, f"the seeded server sent no {interface}; the check would pass vacuously"
    sent = set().union(*(item.keys() for item in items))
    missing = sorted(set(_ts_interfaces()[interface]) - sent)
    assert not missing, f"{interface}: the webapp declares {missing}, which the server never sends"


@pytest.mark.parametrize("interface", _MAPPED)
def test_required_fields_are_always_sent(responses: dict[str, list[Json]], interface: str) -> None:
    """(b) A field the webapp treats as always present is in every item."""
    required = {f for f, (optional, _) in _ts_interfaces()[interface].items() if not optional}
    for item in responses[interface]:
        missing = sorted(required - item.keys())
        assert not missing, f"{interface}: an item lacks required {missing}: {item}"


@pytest.mark.parametrize("interface", _EXACT)
def test_contract_types_declare_every_sent_key(
    responses: dict[str, list[Json]], interface: str
) -> None:
    """C1 and C2 are exact: the webapp type names every key the server sends."""
    declared = set(_ts_interfaces()[interface])
    for item in responses[interface]:
        undeclared = sorted(item.keys() - declared)
        assert not undeclared, f"{interface}: the server sends {undeclared}, undeclared in api.ts"


def test_doc_types_match_the_server() -> None:
    """(c) DocType is the server's default type list, in the same order."""
    assert _ts_doc_types() == _DEFAULT_DOC_TYPES


def test_doc_type_values_are_ones_the_server_sends(responses: dict[str, list[Json]]) -> None:
    """Every `type` the seeded server sends is a DocType member."""
    allowed = set(_ts_doc_types())
    sent = {item["type"] for item in responses["TreeDocument"] + responses["SearchResult"]}
    assert sent <= allowed, f"the server sent types outside DocType: {sorted(sent - allowed)}"


def test_scan_progress_matches() -> None:
    """(d) ScanProgress.phase is exactly the set of phases the ingestion code reports,
    and its fields are exactly the keys those progress dicts carry."""
    literals = [
        d
        for path in (SERVER_SRC / "ingestion.py", SERVER_SRC / "ingestion_supervisor.py")
        for d in _dict_literals(path, "phase")
    ]
    phases = {
        d["phase"].value
        for d in literals
        if isinstance(d["phase"], ast.Constant) and isinstance(d["phase"].value, str)
    }
    assert phases, "found no progress dicts in the ingestion code; has it moved?"
    fields = _ts_interfaces()["ScanProgress"]
    ts_phases = set(_STRING_LITERAL_RE.findall(fields["phase"][1]))
    assert ts_phases == phases, (
        f"server only: {phases - ts_phases}; webapp only: {ts_phases - phases}"
    )
    server_keys = set().union(*(d.keys() for d in literals))
    assert set(fields) == server_keys, (
        f"server only: {sorted(server_keys - set(fields))}; "
        f"webapp only: {sorted(set(fields) - server_keys)}"
    )


def test_scan_stats_keys_match() -> None:
    """ScanStats is exactly the per-source stats dict the ingestion pass builds."""
    literals = list(_dict_literals(SERVER_SRC / "ingestion.py", "upserted"))
    assert len(literals) == 1, f"expected one per-source stats literal, found {len(literals)}"
    assert set(_ts_interfaces()["ScanStats"]) == set(literals[0])


def test_chat_reply_keys_match() -> None:
    """ChatResponse is exactly the reply payload of the chat endpoints."""
    literals = list(_dict_literals(SERVER_SRC / "server.py", "reply"))
    assert literals, "found no chat reply payload in server.py; has it moved?"
    declared = set(_ts_interfaces()["ChatResponse"])
    for literal in literals:
        assert set(literal) == declared


def test_search_params_are_read_by_the_server() -> None:
    """(e) Every query parameter the webapp sends to /api/search is one the server reads."""
    sent = _ts_search_params()
    assert {"q", "exclude_types"} <= sent, (
        f"searchDocuments must send q and C1's exclude_types; it sends {sorted(sent)}"
    )
    unread = sorted(sent - _api_search_param_names())
    assert not unread, f"the webapp sends {unread}, which api_search never reads"


def test_exclude_types_filters(client: TestClient) -> None:
    """(e) The parameter the webapp sends really removes the excluded type."""
    unfiltered = {r["doc_id"] for r in _ok(client.get("/api/search", params={"q": "port"}))}
    assert {_PARENT, _NOT_DOCS} <= unfiltered, f"seed not searchable: {sorted(unfiltered)}"
    filtered = _ok(client.get("/api/search", params={"q": "port", "exclude_types": "not-docs"}))
    assert _NOT_DOCS not in {r["doc_id"] for r in filtered}
    assert _PARENT in {r["doc_id"] for r in filtered}
