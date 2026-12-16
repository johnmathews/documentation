"""Tests for the MCP server tools."""

import asyncio
import json
import logging
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import httpx
import pytest
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

import docserver.embedding as embedding_module
import docserver.server as server_module
from docserver.access import Identity, RequestAccess, Scope, bind_access
from docserver.config import Config, RepoSource
from docserver.knowledge_base import SearchOutcome, SearchTimings
from docserver.server import _check_port
from docserver.tools import CHAT_CAPS, MCP_CAPS, _process_memory_mb
from tests.test_knowledge_base import _QueuedSlot

# Tools called directly (not through the app) need a request's access bound, as
# AccessMiddleware would: these tests run as the owner.
PRIVATE = Scope.private("test")
PRIVATE_ACCESS = RequestAccess(
    mode="off",
    identity=Identity(kind="unchecked", label="test"),
    scope=PRIVATE,
    would_be=PRIVATE,
    client_ip="127.0.0.1",
)


@pytest.fixture
def app(tmp_path):
    """Initialize the server with a temp data dir and seed some test data."""
    config = Config(
        access_mode="off",
        sources=[],
        data_dir=str(tmp_path / "data"),
        poll_interval_seconds=9999,
    )
    mcp = server_module.init_app(config)

    kb = server_module._get_kb()

    # Seed a parent doc
    kb.upsert_document(
        "docs:setup.md",
        "",
        {
            "source": "docs",
            "file_path": "setup.md",
            "title": "Setup Guide",
            "created_at": "2025-06-01T00:00:00+00:00",
            "modified_at": "2025-07-15T00:00:00+00:00",
            "size_bytes": 1234,
            "is_chunk": False,
            "total_chunks": 2,
        },
    )

    # Seed chunks
    kb.upsert_document(
        "docs:setup.md#chunk0",
        "The web server listens on port 8080. Nginx proxies HTTPS on port 443.",
        {
            "source": "docs",
            "file_path": "setup.md",
            "title": "Setup Guide",
            "chunk_index": 0,
            "total_chunks": 2,
            "is_chunk": True,
            "section_path": "Setup > Ports",
        },
    )
    kb.upsert_document(
        "docs:setup.md#chunk1",
        "SSH access is available on port 22. Only key-based auth is allowed.",
        {
            "source": "docs",
            "file_path": "setup.md",
            "title": "Setup Guide",
            "chunk_index": 1,
            "total_chunks": 2,
            "is_chunk": True,
            "section_path": "Setup > SSH",
        },
    )

    yield mcp

    kb.close()


# Contract C2: per-file fields of /api/sources/tree and /api/sources/{name}/tree.
_TREE_FILE_FIELDS = {
    "doc_id",
    "source",
    "file_path",
    "title",
    "created_at",
    "modified_at",
    "size_bytes",
    "type",
    "line_count",
}

# Contract C1: per-row fields of GET /api/search.
_SEARCH_ROW_FIELDS = {
    "doc_id",
    "source",
    "file_path",
    "title",
    "created_at",
    "modified_at",
    "score",
    "snippet",
    "type",
}


def _call_tool(mcp, name: str, **kwargs) -> str:
    """Call a tool by name the way MCPServer does: through ``Tool.run``.

    ``Tool.run`` awaits an async tool, so this works whether the tool is a
    plain function or an async shell. A failure inside the tool comes back
    as :class:`ToolError`, which the MCP client sees as an error result.
    """
    tool = mcp._tool_manager.get_tool(name)
    assert tool is not None, f"Tool '{name}' not found"
    with bind_access(PRIVATE_ACCESS):
        return asyncio.run(tool.run(kwargs, Context(mcp_server=mcp)))


@pytest.fixture
def app_with_source(tmp_path):
    """A server with one configured local source, ``x``, and nothing indexed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    config = Config(
        access_mode="off",
        sources=[RepoSource(name="x", path=str(repo))],
        data_dir=str(tmp_path / "data"),
        poll_interval_seconds=9999,
    )
    mcp = server_module.init_app(config)
    yield mcp
    server_module._get_kb().close()


def _fake_running_worker(supervisor):
    """Make ``supervisor.ingestion_running`` true, as a live worker would."""
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None  # still running
    supervisor._current_proc = fake_proc


class TestSearchDocs:
    def test_finds_relevant_content(self, app):
        result = _call_tool(app, "search_docs", query="what port does the web server use")
        assert "8080" in result

    def test_no_results(self, app):
        result = _call_tool(app, "search_docs", query="quantum computing algorithms")
        # May still return results due to vector similarity, but at minimum shouldn't crash
        assert isinstance(result, str)

    def test_source_filter(self, app):
        result = _call_tool(app, "search_docs", query="port", source="docs")
        assert "8080" in result or "443" in result or "22" in result

    def test_source_filter_nonexistent(self, app):
        result = _call_tool(app, "search_docs", query="port", source="nonexistent")
        assert "No matching" in result

    def test_output_includes_doc_id(self, app):
        result = _call_tool(app, "search_docs", query="what port does the web server use")
        assert "Setup Guide — docs:setup.md § Setup > Ports\n" in result
        assert "doc_id: docs:setup.md | chunk: docs:setup.md#chunk0 | score: " in result

    def test_bm25_only_hit_not_file_question_mark(self, app):
        """A chunk found only by BM25 still shows its file path, not '?'."""
        kb = server_module._get_kb()
        with patch.object(kb, "_dense_search", return_value=[]):
            result = _call_tool(app, "search_docs", query="nginx https")
        assert "— docs:setup.md" in result
        assert ":?" not in result


_STAGE_LOG_FIELDS = (
    "duration_ms",
    "embed_ms",
    "dense_ms",
    "bm25_ms",
    "fuse_ms",
    "rerank_ms",
    "slot_wait_ms",
    "total_ms",
    "dense_n",
    "bm25_n",
    "l1_n",
    "embed_cold",
    "rerank_cold",
    "degraded",
    "ingestion_running",
    "rss_mb",
    "swap_mb",
    "caller",
)


def _search_records(caplog, event: str) -> list:
    return [r for r in caplog.records if getattr(r, "event", None) == event]


class TestSearchTelemetryLog:
    """W4: every search log line carries stage timings and process context."""

    def test_search_log_line_has_stage_fields(self, app, caplog) -> None:
        from docserver.logging_config import JSONFormatter

        with caplog.at_level(logging.INFO, logger="docserver"):
            _call_tool(app, "search_docs", query="what port does the web server use")

        records = _search_records(caplog, "search")
        assert len(records) == 1
        record = records[0]
        # The message text is unchanged, so existing log queries keep working.
        assert record.getMessage().startswith("search_docs query='what port")
        for field in _STAGE_LOG_FIELDS:
            assert hasattr(record, field), field
        assert record.caller == "mcp"
        assert record.ingestion_running is False
        assert record.degraded == []

        line = json.loads(JSONFormatter().format(record))
        for field in ("embed_ms", "dense_ms", "bm25_ms", "rerank_ms", "embed_cold"):
            assert field in line, field
        assert "rerank_cold" in line and "ingestion_running" in line

    def test_api_search_logs_api_search_event(self, app, caplog) -> None:
        client = TestClient(server_module.build_app(app))
        with caplog.at_level(logging.INFO, logger="docserver.server"):
            response = client.get("/api/search", params={"q": "port"})
        assert response.status_code == 200

        records = _search_records(caplog, "api_search")
        assert len(records) == 1
        for field in _STAGE_LOG_FIELDS:
            assert hasattr(records[0], field), field
        assert records[0].caller == "api"

    def test_chat_search_tool_logs_search_event(self, app, caplog) -> None:
        kb = server_module._get_kb()
        with caplog.at_level(logging.INFO, logger="docserver"):
            server_module._execute_chat_tool(kb, "search_docs", {"query": "port"}, scope=PRIVATE)

        records = _search_records(caplog, "search")
        assert len(records) == 1
        assert records[0].caller == "chat"


class TestProcessMemory:
    def test_reads_rss_and_swap_from_proc_status(self, tmp_path) -> None:
        status = tmp_path / "status"
        status.write_text("Name:\tpython\nVmRSS:\t  524288 kB\nVmSwap:\t    2048 kB\n")
        assert _process_memory_mb(status) == (512.0, 2.0)

    def test_missing_status_file_gives_none(self, tmp_path) -> None:
        assert _process_memory_mb(tmp_path / "absent") == (None, None)

    def test_unreadable_status_gives_none(self, tmp_path) -> None:
        """Any read error, not only OSError, leaves the search line intact."""
        status = tmp_path / "status"
        status.write_bytes(b"VmRSS:\t\xff\xfe kB\n")
        assert _process_memory_mb(status) == (None, None)


_READ_TOOLS = {
    "search_docs",
    "query_docs",
    "get_document",
    "list_sources",
    "ingestion_status",
    "get_bookmarks",
}


class TestToolContract:
    def test_tool_annotations(self, app):
        """Every tool has a title and hints; the six read tools are read-only
        and closed-world, and reindex writes but does not destroy."""
        tools = {t.name: t for t in asyncio.run(app.list_tools())}
        assert set(tools) == _READ_TOOLS | {"reindex"}
        for name, tool in tools.items():
            assert tool.title, name
            assert tool.annotations is not None, name
            assert tool.annotations.title == tool.title
        for name in _READ_TOOLS:
            hints = tools[name].annotations
            assert hints.read_only_hint is True, name
            assert hints.open_world_hint is False, name
        reindex = tools["reindex"].annotations
        assert reindex.read_only_hint is False
        assert reindex.destructive_hint is False
        assert reindex.idempotent_hint is True
        assert reindex.open_world_hint is True

    def test_query_docs_modified_after_newest_first(self, app):
        kb = server_module._get_kb()
        for name, modified in (("a", "2026-11-20"), ("b", "2026-12-03"), ("c", "2026-12-08")):
            kb.upsert_document(
                f"docs:{name}.md",
                "",
                {
                    "source": "docs",
                    "file_path": f"{name}.md",
                    "title": name,
                    "is_chunk": False,
                    "modified_at": f"{modified}T00:00:00+00:00",
                },
            )
        result = _call_tool(app, "query_docs", order_by="modified", modified_after="2026-12-01")
        assert [d["doc_id"] for d in json.loads(result)] == ["docs:c.md", "docs:b.md"]

    def test_query_docs_bad_order_by_is_tool_error(self, app):
        with pytest.raises(ToolError, match="order_by"):
            _call_tool(app, "query_docs", order_by="size")

    def test_chat_query_docs_bad_order_by_is_text(self, app):
        kb = server_module._get_kb()
        result = server_module._execute_chat_tool(
            kb, "query_docs", {"order_by": "size"}, scope=PRIVATE
        )
        assert "order_by" in result
        assert "modified" in result

    def test_query_docs_bad_date_is_tool_error(self, app):
        with pytest.raises(ToolError, match="modified_after"):
            _call_tool(app, "query_docs", modified_after="yesterday")

    def test_chat_query_docs_bad_date_is_text(self, app):
        kb = server_module._get_kb()
        result = server_module._execute_chat_tool(
            kb, "query_docs", {"created_after": "last week"}, scope=PRIVATE
        )
        assert "created_after" in result
        assert "ISO" in result

    def test_chat_schema_has_new_query_filters(self):
        query = next(t for t in server_module.CHAT_TOOLS if t["name"] == "query_docs")
        props = query["input_schema"]["properties"]
        assert {"modified_after", "modified_before", "order_by"} <= set(props)
        assert props["order_by"]["enum"] == ["indexed", "modified", "created", "path"]


class TestQueryDocs:
    def test_query_by_source(self, app):
        result = _call_tool(app, "query_docs", source="docs")
        parsed = json.loads(result)
        assert len(parsed) == 1
        assert parsed[0]["doc_id"] == "docs:setup.md"

    def test_query_by_title(self, app):
        result = _call_tool(app, "query_docs", title_contains="Setup")
        parsed = json.loads(result)
        assert len(parsed) >= 1
        assert parsed[0]["title"] == "Setup Guide"

    def test_query_no_results(self, app):
        result = _call_tool(app, "query_docs", title_contains="nonexistent")
        assert "No matching" in result

    def test_query_by_date(self, app):
        result = _call_tool(app, "query_docs", created_after="2025-05-01")
        parsed = json.loads(result)
        assert len(parsed) >= 1


class TestGetDocument:
    def test_get_parent(self, app):
        result = _call_tool(app, "get_document", doc_id="docs:setup.md")
        parsed = json.loads(result)
        assert parsed["title"] == "Setup Guide"

    def test_get_chunk(self, app):
        result = _call_tool(app, "get_document", doc_id="docs:setup.md#chunk0")
        parsed = json.loads(result)
        assert "8080" in parsed["content"]

    def test_not_found(self, app):
        with pytest.raises(ToolError, match=r"Document 'nope:nope\.md' not found"):
            _call_tool(app, "get_document", doc_id="nope:nope.md")

    def test_parent_content_reassembled_from_chunks(self, app):
        """The seeded parent row has empty content; get_document returns its chunks' text."""
        parsed = json.loads(_call_tool(app, "get_document", doc_id="docs:setup.md"))
        assert "8080" in parsed["content"]
        assert "port 22" in parsed["content"]
        assert parsed["total_chars"] == len(parsed["content"])
        assert parsed["next_offset"] is None

    def test_paging_arguments(self, app):
        parsed = json.loads(
            _call_tool(app, "get_document", doc_id="docs:setup.md", offset=4, max_chars=10)
        )
        assert parsed["offset"] == 4
        assert parsed["returned_chars"] == 10
        assert parsed["next_offset"] == 14

    def test_get_document_not_found_is_mcp_error(self, app):
        """Over the MCP transport a missing document is an error result."""
        call = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_document", "arguments": {"doc_id": "nope:nope.md"}},
        }
        with TestClient(server_module.build_app(app)) as client:
            response = client.post(
                "/mcp",
                json=call,
                headers={"Accept": "application/json, text/event-stream"},
            )
        assert response.status_code == 200
        data = [
            line[len("data: ") :]
            for line in response.text.splitlines()
            if line.startswith("data: ")
        ]
        result = json.loads(data[-1])["result"]
        assert result["isError"] is True
        assert "not found" in result["content"][0]["text"]


class TestGetDocumentEdges:
    """Paging at the edges (W7 gate N4)."""

    def _total(self, app) -> int:
        return json.loads(_call_tool(app, "get_document", doc_id="docs:setup.md"))["total_chars"]

    def test_negative_offset_starts_at_zero(self, app):
        parsed = json.loads(_call_tool(app, "get_document", doc_id="docs:setup.md", offset=-5))
        assert parsed["offset"] == 0
        assert parsed["returned_chars"] == parsed["total_chars"]

    def test_offset_at_end_returns_empty_last_page(self, app):
        total = self._total(app)
        parsed = json.loads(_call_tool(app, "get_document", doc_id="docs:setup.md", offset=total))
        assert parsed["offset"] == total
        assert parsed["content"] == ""
        assert parsed["next_offset"] is None
        assert "note" not in parsed

    def test_offset_past_end_is_clamped(self, app):
        total = self._total(app)
        parsed = json.loads(
            _call_tool(app, "get_document", doc_id="docs:setup.md", offset=total + 100)
        )
        assert parsed["offset"] == total
        assert parsed["content"] == ""

    def test_empty_document(self, app):
        kb = server_module._get_kb()
        kb.upsert_document(
            "docs:empty.md",
            "",
            {"source": "docs", "file_path": "empty.md", "title": "Empty", "is_chunk": False},
        )
        parsed = json.loads(_call_tool(app, "get_document", doc_id="docs:empty.md"))
        assert parsed["total_chars"] == 0
        assert parsed["content"] == ""
        assert parsed["next_offset"] is None

    def test_chat_string_offset(self, app):
        """The model may send the offset as a string; a number string is used."""
        kb = server_module._get_kb()
        parsed = json.loads(
            server_module._execute_chat_tool(
                kb, "get_document", {"doc_id": "docs:setup.md", "offset": "4"}, scope=PRIVATE
            )
        )
        assert parsed["offset"] == 4

    def test_chat_junk_offset_falls_back_to_zero(self, app):
        kb = server_module._get_kb()
        parsed = json.loads(
            server_module._execute_chat_tool(
                kb, "get_document", {"doc_id": "docs:setup.md", "offset": "later"}, scope=PRIVATE
            )
        )
        assert parsed["offset"] == 0


class TestChatNullArguments:
    """A JSON null from the model means 'not given' (W7 gate N2)."""

    def test_null_source_searches_everything(self, app):
        kb = server_module._get_kb()
        result = server_module._execute_chat_tool(
            kb,
            "search_docs",
            {"query": "what port does the web server use", "source": None},
            scope=PRIVATE,
        )
        assert result.startswith("[1] ")

    def test_null_filters_in_query_docs(self, app):
        kb = server_module._get_kb()
        result = server_module._execute_chat_tool(
            kb,
            "query_docs",
            {"source": None, "title_contains": None, "order_by": None},
            scope=PRIVATE,
        )
        assert "docs:setup.md" in result

    def test_null_doc_id_is_not_found(self, app):
        kb = server_module._get_kb()
        result = server_module._execute_chat_tool(
            kb, "get_document", {"doc_id": None}, scope=PRIVATE
        )
        assert "None" not in result
        assert "not found" in result


class TestSharedImplementation:
    def test_chat_and_mcp_share_impl(self, app):
        """The chat agent and the MCP tool call the same functions, with their own caps."""
        kb = server_module._get_kb()
        with patch("docserver.tools.run_get_document", return_value="shared") as run:
            chat = server_module._execute_chat_tool(
                kb, "get_document", {"doc_id": "docs:setup.md", "offset": 7}, scope=PRIVATE
            )
            mcp = _call_tool(app, "get_document", doc_id="docs:setup.md")
        assert chat == mcp == "shared"
        assert run.call_args_list[0].args[1] is CHAT_CAPS
        assert run.call_args_list[0].kwargs["offset"] == 7
        assert run.call_args_list[1].args[1] is MCP_CAPS

    @pytest.mark.parametrize(
        ("tool", "chat_input", "mcp_args"),
        [
            ("run_search_docs", {"query": "port"}, {"query": "port"}),
            ("run_query_docs", {"source": "docs"}, {"source": "docs"}),
            ("run_list_sources", {}, {}),
            ("run_get_bookmarks", {}, {}),
        ],
    )
    def test_every_tool_is_shared(self, app, tool, chat_input, mcp_args):
        kb = server_module._get_kb()
        name = tool.removeprefix("run_")
        with patch(f"docserver.tools.{tool}", return_value="shared") as run:
            chat = server_module._execute_chat_tool(kb, name, chat_input, scope=PRIVATE)
            mcp = _call_tool(app, name, **mcp_args)
        assert chat == mcp == "shared"
        assert run.call_count == 2


class TestListSources:
    def test_lists_sources(self, app):
        result = _call_tool(app, "list_sources")
        parsed = json.loads(result)
        assert len(parsed) == 1
        assert parsed[0]["source"] == "docs"
        assert parsed[0]["file_count"] == 1
        assert parsed[0]["chunk_count"] == 2


class TestReindex:
    """The reindex MCP tool starts a supervisor cycle on a background thread
    and returns at once; the cycle's outcome shows up in ingestion_status.
    The supervisor is mocked at the boundary: the worker subprocess has its
    own tests.
    """

    def test_reindex_returns_immediately(self, app):
        sup = server_module._get_supervisor()
        release = threading.Event()
        finished = threading.Event()

        def slow_cycle(**_kwargs):
            release.wait(5)
            finished.set()
            return {}

        with patch.object(sup, "run_subprocess_cycle", side_effect=slow_cycle) as mock_run:
            t0 = time.monotonic()
            result = _call_tool(app, "reindex")
            elapsed = time.monotonic() - t0
            release.set()
            assert finished.wait(5), "background cycle never ran"
        assert elapsed < 0.5, f"reindex waited for the cycle ({elapsed:.2f}s)"
        assert json.loads(result) == {"status": "started", "force": False, "sources": "all"}
        mock_run.assert_called_once_with(sources=None, force=False)

    def test_reindex_single_source_with_force(self, app_with_source):
        sup = server_module._get_supervisor()
        finished = threading.Event()
        with patch.object(
            sup, "run_subprocess_cycle", side_effect=lambda **_k: finished.set() or {}
        ) as mock_run:
            result = _call_tool(app_with_source, "reindex", source="x", force=True)
            assert finished.wait(5)
        assert json.loads(result) == {"status": "started", "force": True, "sources": ["x"]}
        mock_run.assert_called_once_with(sources=["x"], force=True)

    def test_reindex_unknown_source_raises(self, app_with_source):
        sup = server_module._get_supervisor()
        with (
            patch.object(sup, "run_subprocess_cycle") as mock_run,
            pytest.raises(ToolError, match="Unknown source 'nonexistent'"),
        ):
            _call_tool(app_with_source, "reindex", source="nonexistent")
        mock_run.assert_not_called()

    def test_reindex_already_running(self, app):
        sup = server_module._get_supervisor()
        original = sup._current_proc
        _fake_running_worker(sup)
        try:
            with patch.object(sup, "run_subprocess_cycle") as mock_run:
                result = _call_tool(app, "reindex")
        finally:
            sup._current_proc = original
        assert json.loads(result) == {"status": "already_running"}
        mock_run.assert_not_called()

    def test_ingestion_status_reports_supervisor_state(self, app):
        sup = server_module._get_supervisor()
        sup._last_failure = {
            "completed_at": "2026-05-07T00:00:00+00:00",
            "exit_code": "1",
            "reason": "worker exited non-zero",
        }
        parsed = json.loads(_call_tool(app, "ingestion_status"))
        assert parsed["ingestion_running"] is False
        assert parsed["last_ingestion"] is None
        assert parsed["last_ingestion_failure"]["exit_code"] == "1"
        assert parsed["current_progress"] is None


class TestEventLoopNotBlocked:
    """A slow tool call must not stall the event loop that serves /health."""

    async def test_health_not_blocked_during_search(self, app):
        kb = server_module._get_kb()
        entered = threading.Event()

        def slow_search(*_args, **_kwargs):
            entered.set()
            time.sleep(1.0)
            return SearchOutcome(results=[], timings=SearchTimings())

        tool = app._tool_manager.get_tool("search_docs")
        transport = httpx.ASGITransport(app=server_module.build_app(app))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/health")).status_code == 200  # warm up
            with patch.object(kb, "search_detailed", side_effect=slow_search):
                t0 = time.monotonic()
                with bind_access(PRIVATE_ACCESS):
                    task = asyncio.create_task(
                        tool.run({"query": "anything"}, Context(mcp_server=app))
                    )
                while not entered.is_set():
                    await asyncio.sleep(0.005)
                response = await client.get("/health")
                elapsed = time.monotonic() - t0
                still_running = not task.done()
                await task
        assert response.status_code == 200
        assert elapsed < 0.3, f"/health took {elapsed:.2f}s behind a running search"
        assert still_running


class TestStatelessMcp:
    def test_stateless_mcp_no_session_header(self, app):
        """Stateless streamable HTTP: no session id, so no standalone SSE stream
        to tear down when a client disconnects."""
        initialize = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        }
        with TestClient(server_module.build_app(app)) as client:
            response = client.post(
                "/mcp",
                json=initialize,
                headers={"Accept": "application/json, text/event-stream"},
            )
        assert response.status_code == 200
        assert "mcp-session-id" not in response.headers


class TestToolCallEvent:
    def test_mcp_tool_call_event_logged(self, app, caplog):
        with caplog.at_level(logging.INFO, logger="docserver.server"):
            _call_tool(app, "list_sources")
        events = [r for r in caplog.records if getattr(r, "event", None) == "mcp_tool_call"]
        assert len(events) == 1
        rec = events[0]
        assert rec.tool == "list_sources"
        assert rec.ok is True
        assert isinstance(rec.duration_ms, int)
        assert rec.error_type is None

    async def test_mcp_tool_call_event_on_cancel(self, app, caplog):
        """A client that drops a slow call cancels the handler; the event must
        say the call did not succeed."""
        kb = server_module._get_kb()
        entered = threading.Event()

        def slow_search(*_args, **_kwargs):
            entered.set()
            time.sleep(0.5)
            return SearchOutcome(results=[], timings=SearchTimings())

        tool = app._tool_manager.get_tool("search_docs")
        with (
            caplog.at_level(logging.INFO, logger="docserver.server"),
            patch.object(kb, "search_detailed", side_effect=slow_search),
        ):
            with bind_access(PRIVATE_ACCESS):
                task = asyncio.create_task(
                    tool.run({"query": "anything"}, Context(mcp_server=app))
                )
            while not entered.is_set():
                await asyncio.sleep(0.005)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.6)  # let the worker thread finish its sleep
        events = [r for r in caplog.records if getattr(r, "event", None) == "mcp_tool_call"]
        assert len(events) == 1
        assert events[0].ok is False
        assert events[0].error_type == "CancelledError"

    def test_mcp_tool_call_event_on_failure(self, app_with_source, caplog):
        with (
            caplog.at_level(logging.INFO, logger="docserver.server"),
            pytest.raises(ToolError),
        ):
            _call_tool(app_with_source, "reindex", source="nope")
        events = [r for r in caplog.records if getattr(r, "event", None) == "mcp_tool_call"]
        assert len(events) == 1
        assert events[0].tool == "reindex"
        assert events[0].ok is False
        assert events[0].error_type == "ToolError"


class TestHealthEndpoint:
    def test_health_returns_ok(self, app) -> None:
        """GET /health should return JSON with overall and per-source status."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)
        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] in ("healthy", "degraded", "error")
        assert "total_sources" in body
        assert "total_chunks" in body
        assert "poll_interval_seconds" in body
        assert "sources" in body
        assert isinstance(body["sources"], list)
        assert "last_ingestion" in body
        # Initially None until the ingester completes its first cycle.
        assert body["last_ingestion"] is None or isinstance(body["last_ingestion"], dict)
        assert "chat_model_valid" in body
        assert isinstance(body["chat_model_valid"], bool)
        assert "chat_model_error" in body
        # Verify per-source structure if sources exist
        if body["sources"]:
            src = body["sources"][0]
            assert "source" in src
            assert "source_status" in src
            assert src["source_status"] in ("healthy", "warning", "error", "unknown")
            assert "file_count" in src
            assert "chunk_count" in src
            assert "last_indexed" in src
            assert "last_error" in src
            assert "consecutive_failures" in src
            # repo_url/branch let the webapp render a "View on GitHub" link.
            # Always present; repo_url is None for local-path sources.
            assert "repo_url" in src
            assert src["repo_url"] is None or src["repo_url"].startswith("https://github.com/")
            assert "branch" in src

    def test_health_last_ingestion_after_cycle(self, app) -> None:
        """/health should expose the most recent ingestion cycle metrics
        from the supervisor."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        supervisor = server_module._get_supervisor()
        supervisor._last_ingestion = {
            "completed_at": "2026-04-29T12:00:00+00:00",
            "duration_s": 4.2,
            "rss_at_start_mb": 180.0,
            "rss_at_end_mb": 240.0,
            "rss_growth_mb": 60.0,
            "flush_count": 3,
            "flush_total_s": 3.5,
            "flush_max_s": 1.6,
        }

        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["last_ingestion"] is not None
        assert body["last_ingestion"]["duration_s"] == 4.2
        assert body["last_ingestion"]["rss_at_end_mb"] == 240.0
        assert body["last_ingestion"]["flush_count"] == 3
        # last_ingestion_failure should be None on success.
        assert body["last_ingestion_failure"] is None

    def test_health_last_ingestion_failure(self, app) -> None:
        """/health surfaces last_ingestion_failure when the supervisor records one."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        supervisor = server_module._get_supervisor()
        supervisor._last_failure = {
            "completed_at": "2026-04-29T12:00:00+00:00",
            "exit_code": "1",
            "reason": "worker exited non-zero",
        }

        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["last_ingestion_failure"]["exit_code"] == "1"

    def test_health_exposes_last_stats(self, app) -> None:
        """/health surfaces per-source last_stats so the UI can render a scan summary."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        supervisor = server_module._get_supervisor()
        original = supervisor._last_stats
        supervisor._last_stats = {
            "tech-blog": {
                "upserted": 4,
                "deleted": 1,
                "skipped": 12,
                "new": 3,
                "modified": 1,
                "files": 16,
                "errors": 0,
            }
        }
        try:
            response = client.get("/health")
            assert response.status_code == 200
            body = response.json()
            assert body["last_stats"] is not None
            assert body["last_stats"]["tech-blog"]["new"] == 3
            assert body["last_stats"]["tech-blog"]["modified"] == 1
            assert body["last_stats"]["tech-blog"]["deleted"] == 1
        finally:
            supervisor._last_stats = original

    def test_health_exposes_ingestion_running(self, app) -> None:
        """/health surfaces ingestion_running so the UI can poll for completion."""
        from unittest.mock import MagicMock

        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        supervisor = server_module._get_supervisor()
        original = supervisor._current_proc
        try:
            response = client.get("/health")
            assert response.json()["ingestion_running"] is False

            fake_proc = MagicMock()
            fake_proc.poll.return_value = None
            supervisor._current_proc = fake_proc
            response = client.get("/health")
            assert response.json()["ingestion_running"] is True
        finally:
            supervisor._current_proc = original

    def test_health_exposes_current_progress(self, app) -> None:
        """/health surfaces the supervisor's current_progress so the webapp
        can render live scan progress."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        supervisor = server_module._get_supervisor()
        original = supervisor._current_progress
        try:
            # When idle, current_progress is null.
            response = client.get("/health")
            assert response.json()["current_progress"] is None

            # When a scan is in flight, current_progress mirrors the latest
            # scan_progress event from the worker.
            with supervisor._progress_lock:
                supervisor._current_progress = {
                    "phase": "processing",
                    "current": 7,
                    "total": 42,
                    "source": "demo",
                    "doc": "guide.md",
                }
            response = client.get("/health")
            body = response.json()
            assert body["current_progress"] == {
                "phase": "processing",
                "current": 7,
                "total": 42,
                "source": "demo",
                "doc": "guide.md",
            }
        finally:
            with supervisor._progress_lock:
                supervisor._current_progress = original

    def test_health_reflects_chat_model_invalid(self, app) -> None:
        """/health should expose chat_model_valid=False when probe failed."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        original_valid = server_module._chat_model_valid
        original_error = server_module._chat_model_error
        try:
            server_module._chat_model_valid = False
            server_module._chat_model_error = "model: claude-bogus-1 not found"
            response = client.get("/health")
            assert response.status_code == 200
            body = response.json()
            assert body["chat_model_valid"] is False
            assert "claude-bogus-1" in body["chat_model_error"]
        finally:
            server_module._chat_model_valid = original_valid
            server_module._chat_model_error = original_error

    def test_health_includes_last_checked(self, app) -> None:
        """GET /health should include last_checked from ingester check times."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        # Simulate the ingester having recorded a check time for the "docs" source.
        ingester = server_module._get_ingester()
        ingester._last_check_times["docs"] = "2025-07-15T12:00:00+00:00"

        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["sources"]
        src = body["sources"][0]
        assert src["source"] == "docs"
        assert src["last_checked"] == "2025-07-15T12:00:00+00:00"

    def test_health_last_checked_null_when_not_synced(self, app) -> None:
        """last_checked should be null for sources that haven't been synced yet."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        # Ensure no check times are set.
        ingester = server_module._get_ingester()
        ingester._last_check_times.clear()

        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["sources"]
        src = body["sources"][0]
        assert "last_checked" in src
        assert src["last_checked"] is None

    def test_health_returns_503_on_error(self, app) -> None:
        """GET /health should return 503 when KB raises."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        with patch.object(
            server_module._get_kb(), "get_sources_summary", side_effect=RuntimeError("db broken")
        ):
            response = client.get("/health")

        assert response.status_code == 503
        body = response.json()
        assert body["status"] == "error"

    def test_health_source_status_healthy_after_check(self, app) -> None:
        """A source with a recent successful check should be 'healthy'."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        # Record a successful check for the source.
        kb = server_module._get_kb()
        kb.update_source_check("docs")

        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        src = next(s for s in body["sources"] if s["source"] == "docs")
        assert src["source_status"] == "healthy"
        assert src["last_error"] is None
        assert src["consecutive_failures"] == 0

    def test_health_source_status_warning_on_one_failure(self, app) -> None:
        """A source with 1 consecutive failure should be 'warning'."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        kb = server_module._get_kb()
        kb.update_source_check("docs", error="git fetch failed")

        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        src = next(s for s in body["sources"] if s["source"] == "docs")
        assert src["source_status"] == "warning"
        assert src["last_error"] == "git fetch failed"
        assert src["consecutive_failures"] == 1

    def test_health_source_status_error_on_two_failures(self, app) -> None:
        """A source with 2+ consecutive failures should be 'error'."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        kb = server_module._get_kb()
        kb.update_source_check("docs", error="fail 1")
        kb.update_source_check("docs", error="fail 2")

        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        src = next(s for s in body["sources"] if s["source"] == "docs")
        assert src["source_status"] == "error"
        assert src["consecutive_failures"] == 2

    def test_health_overall_degraded(self, app) -> None:
        """Overall status should be 'degraded' when some sources have issues."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        kb = server_module._get_kb()
        # Mark the source as having one failure.
        kb.update_source_check("docs", error="network error")

        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        # With a single source that has a warning, overall should be degraded.
        assert body["status"] == "degraded"

    def test_health_source_recovers_after_success(self, app) -> None:
        """A source should recover to 'healthy' after a successful check."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        kb = server_module._get_kb()
        # First, create a failure.
        kb.update_source_check("docs", error="fail")
        kb.update_source_check("docs", error="fail again")
        # Then, a successful check should reset.
        kb.update_source_check("docs")

        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        src = next(s for s in body["sources"] if s["source"] == "docs")
        assert src["source_status"] == "healthy"
        assert src["last_error"] is None
        assert src["consecutive_failures"] == 0

    def test_health_includes_chroma_alive_true(self, app) -> None:
        """/health should ping Chroma on every call and surface the result."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)
        response = client.get("/health")
        body = response.json()
        # Tests use the in-process PersistentClient fallback whose
        # heartbeat() works, so chroma_alive should be True.
        assert body["chroma_alive"] is True
        assert body["chroma_error"] is None

    def test_health_degrades_when_chroma_down(self, app) -> None:
        """A failing Chroma heartbeat must downgrade overall status to
        'degraded' and surface chroma_error."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        kb = server_module._get_kb()
        with patch.object(kb, "ping_chroma", return_value=(False, "ConnectionError: refused")):
            response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "degraded"
        assert body["chroma_alive"] is False
        assert body["chroma_error"] == "ConnectionError: refused"

    def test_health_chroma_ping_runs_off_event_loop(self, app) -> None:
        """The chroma heartbeat must be dispatched via asyncio.to_thread so
        a slow ping doesn't block the request loop. We can't test the
        wall-clock bound directly under TestClient (its per-request loop
        waits for the executor to drain on shutdown), so we instead verify
        the call is dispatched to a worker thread, not the event loop."""
        import threading

        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        kb = server_module._get_kb()
        captured_thread_name: list[str] = []

        def _capture(*_a, **_kw):
            captured_thread_name.append(threading.current_thread().name)
            return True, None

        with patch.object(kb, "ping_chroma", side_effect=_capture):
            response = client.get("/health")
        assert response.status_code == 200
        assert captured_thread_name, "ping_chroma was not invoked"
        # asyncio.to_thread runs in the default ThreadPoolExecutor, whose
        # threads are named 'asyncio_<n>'. The main / event-loop thread is
        # not. The exact name varies by Python version, but it must NOT be
        # the main thread.
        assert captured_thread_name[0] != "MainThread"


class TestRescanEndpoint:
    def test_rescan_starts_background(self, app) -> None:
        """POST /rescan should hand the cycle to the supervisor and return immediately.

        We patch ``run_subprocess_cycle`` so the test does not actually spawn
        a subprocess (which would shell out to ``python -m docserver.ingestion_worker``
        and add ~5s to the test).
        """
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        with patch.object(
            server_module._get_supervisor(),
            "run_subprocess_cycle",
            return_value={"duration_s": 0.1},
        ):
            response = client.post("/rescan")
            assert response.status_code == 200
            body = response.json()
            assert body["status"] == "started"

    def test_rescan_rejects_concurrent(self, app, caplog) -> None:
        """POST /rescan should return 409 (and log the no-op) when a cycle is in flight."""
        import logging
        from unittest.mock import MagicMock

        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)

        # Pretend the supervisor already has a running worker — the
        # endpoint's cheap pre-check inspects _current_proc.
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None  # still running
        supervisor = server_module._get_supervisor()
        original = supervisor._current_proc
        supervisor._current_proc = fake_proc
        try:
            with caplog.at_level(logging.INFO, logger="docserver.server"):
                response = client.post("/rescan")
            assert response.status_code == 409
            assert response.json()["status"] == "already_running"
            assert any(
                "ignored" in r.getMessage() and "already running" in r.getMessage()
                for r in caplog.records
            ), "expected an INFO log explaining the no-op"
        finally:
            supervisor._current_proc = original


class TestFilesEndpoint:
    def test_serves_raw_file(self, tmp_path: Path) -> None:
        """GET /api/files/{doc_id} should serve the raw file with correct MIME type."""
        # Create a source directory with a PDF
        source_dir = tmp_path / "my-docs"
        source_dir.mkdir()
        pdf_file = source_dir / "report.pdf"
        pdf_content = b"%PDF-1.4 fake pdf content for testing"
        pdf_file.write_bytes(pdf_content)

        config = Config(
            access_mode="off",
            sources=[RepoSource(name="my-docs", path=str(source_dir))],
            data_dir=str(tmp_path / "data"),
            poll_interval_seconds=9999,
        )
        mcp = server_module.init_app(config)
        kb = server_module._get_kb()

        # Seed the doc in the KB (as ingestion would)
        kb.upsert_document(
            "my-docs:report.pdf",
            "",
            {
                "source": "my-docs",
                "file_path": "report.pdf",
                "title": "report",
                "is_chunk": False,
                "total_chunks": 0,
            },
        )

        try:
            starlette_app = server_module.build_app(mcp)
            client = TestClient(starlette_app)
            response = client.get("/api/files/my-docs:report.pdf")
            assert response.status_code == 200
            assert response.headers["content-type"] == "application/pdf"
            assert response.content == pdf_content
        finally:
            kb.close()

    def test_not_found_doc(self, tmp_path: Path) -> None:
        """GET /api/files/{doc_id} should return 404 for unknown doc_id."""
        config = Config(
            access_mode="off",
            sources=[],
            data_dir=str(tmp_path / "data"),
            poll_interval_seconds=9999,
        )
        mcp = server_module.init_app(config)
        kb = server_module._get_kb()

        try:
            starlette_app = server_module.build_app(mcp)
            client = TestClient(starlette_app)
            response = client.get("/api/files/nope:nope.pdf")
            assert response.status_code == 404
        finally:
            kb.close()

    def test_path_traversal_blocked(self, tmp_path: Path) -> None:
        """GET /api/files/ should block path traversal attempts."""
        source_dir = tmp_path / "docs"
        source_dir.mkdir()

        config = Config(
            access_mode="off",
            sources=[RepoSource(name="docs", path=str(source_dir))],
            data_dir=str(tmp_path / "data"),
            poll_interval_seconds=9999,
        )
        mcp = server_module.init_app(config)
        kb = server_module._get_kb()

        # Seed a doc with a traversal path
        kb.upsert_document(
            "docs:../../etc/passwd",
            "",
            {
                "source": "docs",
                "file_path": "../../etc/passwd",
                "title": "evil",
                "is_chunk": False,
            },
        )

        try:
            starlette_app = server_module.build_app(mcp)
            client = TestClient(starlette_app)
            response = client.get("/api/files/docs:../../etc/passwd")
            assert response.status_code in (400, 404)
        finally:
            kb.close()


class TestInventoryCache:
    """The chat-system-prompt inventory is cached with a short TTL because
    it reruns a full SQLite tree scan on every chat call. The cache must
    return on cache hits, refresh on misses, and clear when the supervisor
    reports a successful ingest cycle.
    """

    def setup_method(self) -> None:
        # Each test starts with an empty cache.
        server_module._invalidate_inventory_cache()

    def test_cache_hits_avoid_kb_calls(self, app) -> None:
        kb = server_module._get_kb()
        with patch.object(kb, "get_document_tree", wraps=kb.get_document_tree) as mock_tree:
            _ = server_module._get_cached_inventory(kb, None)
            _ = server_module._get_cached_inventory(kb, None)
            _ = server_module._get_cached_inventory(kb, None)
        # First call builds, subsequent calls hit the cache.
        assert mock_tree.call_count == 1

    def test_invalidation_forces_rebuild(self, app) -> None:
        kb = server_module._get_kb()
        with patch.object(kb, "get_document_tree", wraps=kb.get_document_tree) as mock_tree:
            _ = server_module._get_cached_inventory(kb, None)
            server_module._invalidate_inventory_cache()
            _ = server_module._get_cached_inventory(kb, None)
        assert mock_tree.call_count == 2

    def test_supervisor_invalidates_on_successful_cycle(self, app) -> None:
        """The supervisor's on_cycle_success callback must clear the cache
        so the next chat sees a freshly-rendered inventory."""
        kb = server_module._get_kb()
        sup = server_module._get_supervisor()

        # Prime the cache.
        _ = server_module._get_cached_inventory(kb, None)
        # Cache is now populated.
        assert server_module._inventory_cache

        # Trigger the success callback the supervisor would fire after a
        # worker cycle that returned exit 0 with a parseable payload.
        assert sup._on_cycle_success is not None
        sup._on_cycle_success()

        assert server_module._inventory_cache == {}


class TestInputValidation:
    def test_search_clamps_num_results_low(self, app) -> None:
        """num_results=0 should be clamped to 1 (no error)."""
        result = _call_tool(app, "search_docs", query="port", num_results=0)
        assert isinstance(result, str)

    def test_search_clamps_num_results_high(self, app) -> None:
        """num_results=1000 is clamped to 40, the chunks a search reranks (no error)."""
        kb = server_module._get_kb()
        with patch.object(kb, "search_detailed", wraps=kb.search_detailed) as search:
            result = _call_tool(app, "search_docs", query="port", num_results=1000)
        assert isinstance(result, str)
        assert search.call_args.kwargs["n_results"] == kb.rerank_candidates == 40

    def test_chat_search_reranks_the_chat_count_and_mcp_does_not(self, app, monkeypatch) -> None:
        """W2 (#48): the chat passes DOCSERVER_CHAT_RERANK_CANDIDATES, MCP passes nothing."""
        kb = server_module._get_kb()
        with patch.object(kb, "search_detailed", wraps=kb.search_detailed) as search:
            server_module._execute_chat_tool(kb, "search_docs", {"query": "port"}, scope=PRIVATE)
            assert search.call_args.kwargs["rerank_candidates"] == 30
            monkeypatch.setattr(server_module._get_config(), "chat_rerank_candidates", 12)
            server_module._execute_chat_tool(kb, "search_docs", {"query": "port"}, scope=PRIVATE)
            assert search.call_args.kwargs["rerank_candidates"] == 12
            _call_tool(app, "search_docs", query="port", num_results=5)
            assert search.call_args.kwargs.get("rerank_candidates") is None

    def test_query_clamps_limit_low(self, app) -> None:
        """limit=0 should be clamped to 1."""
        result = _call_tool(app, "query_docs", limit=0)
        # Should not crash; returns either results or "No matching"
        assert isinstance(result, str)

    def test_query_clamps_limit_high(self, app) -> None:
        """limit=9999 should be clamped to 100."""
        result = _call_tool(app, "query_docs", limit=9999)
        assert isinstance(result, str)


class TestCheckPort:
    """Tests for the _check_port pre-flight helper."""

    def test_free_port_succeeds(self) -> None:
        """_check_port should not raise when the port is available."""
        # Bind to port 0 to let the OS pick a free port, then check that port.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            _, free_port = s.getsockname()
        # Port is now released — _check_port should succeed.
        _check_port("127.0.0.1", free_port)

    def test_occupied_port_raises(self) -> None:
        """_check_port should raise OSError when the port is already bound."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            _, occupied_port = s.getsockname()
            with pytest.raises(OSError):
                _check_port("127.0.0.1", occupied_port)


class TestBookmarkEndpoints:
    """Tests for the /api/bookmarks REST endpoints."""

    def test_list_empty(self, app) -> None:
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)
        response = client.get("/api/bookmarks")
        assert response.status_code == 200
        assert response.json() == []

    def test_add_bookmark(self, app) -> None:
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)
        response = client.post("/api/bookmarks", json={"doc_id": "docs:setup.md"})
        assert response.status_code == 201
        body = response.json()
        assert body["doc_id"] == "docs:setup.md"
        assert body["user_id"] == "default"
        assert "created_at" in body

    def test_add_bookmark_missing_doc_id(self, app) -> None:
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)
        response = client.post("/api/bookmarks", json={})
        assert response.status_code == 400

    def test_list_after_add(self, app) -> None:
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)
        client.post("/api/bookmarks", json={"doc_id": "docs:setup.md"})
        response = client.get("/api/bookmarks")
        assert response.status_code == 200
        bookmarks = response.json()
        assert len(bookmarks) == 1
        bm = bookmarks[0]
        assert bm["doc_id"] == "docs:setup.md"
        assert bm["title"] == "Setup Guide"
        assert bm["source"] == "docs"
        assert bm["file_path"] == "setup.md"

    def test_delete_bookmark(self, app) -> None:
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)
        client.post("/api/bookmarks", json={"doc_id": "docs:setup.md"})
        response = client.delete("/api/bookmarks/docs:setup.md")
        assert response.status_code == 200
        assert response.json()["deleted"] is True
        # Verify it's gone
        assert client.get("/api/bookmarks").json() == []

    def test_delete_nonexistent(self, app) -> None:
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)
        response = client.delete("/api/bookmarks/nope:nope.md")
        assert response.status_code == 404

    def test_bulk_check(self, app) -> None:
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)
        client.post("/api/bookmarks", json={"doc_id": "docs:setup.md"})
        response = client.post(
            "/api/bookmarks/check",
            json={"doc_ids": ["docs:setup.md", "docs:other.md"]},
        )
        assert response.status_code == 200
        result = response.json()
        assert result["docs:setup.md"] is True
        assert result["docs:other.md"] is False

    def test_list_enriched_with_doc_metadata(self, app) -> None:
        """Bookmarks list should include document metadata from KB."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)
        client.post("/api/bookmarks", json={"doc_id": "docs:setup.md"})
        response = client.get("/api/bookmarks")
        bm = response.json()[0]
        assert bm["title"] == "Setup Guide"
        assert bm["source"] == "docs"
        assert bm["size_bytes"] == 1234
        # The fixture seeds with no explicit type; upsert_document defaults
        # to "documentation". Webapp groups by this field — see
        # webapp/src/lib/api.ts:BookmarkEntry.type.
        assert bm["type"] == "documentation"

    def test_list_carries_non_default_type(self, app) -> None:
        """Bookmarks list must surface non-default doc types so the webapp
        can group / colour-code by type. Reproduces the round-2 webapp
        regression where every bookmark showed up as "documentation"."""
        kb = server_module._get_kb()
        kb.upsert_document(
            "docs:diary.md",
            "",
            {
                "source": "docs",
                "file_path": "diary.md",
                "title": "Diary",
                "type": "journal",
                "is_chunk": False,
            },
        )
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)
        client.post("/api/bookmarks", json={"doc_id": "docs:diary.md"})
        bm = next(b for b in client.get("/api/bookmarks").json() if b["doc_id"] == "docs:diary.md")
        assert bm["type"] == "journal"

    def test_list_type_is_none_for_orphan_bookmark(self, app) -> None:
        """A bookmark whose doc has been deleted from KB still lists, with
        every enriched field (including type) reported as None."""
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)
        client.post("/api/bookmarks", json={"doc_id": "docs:missing.md"})
        bm = next(
            b for b in client.get("/api/bookmarks").json() if b["doc_id"] == "docs:missing.md"
        )
        assert bm["title"] is None
        assert bm["type"] is None

    def test_bookmark_with_custom_user_id(self, app) -> None:
        starlette_app = server_module.build_app(app)
        client = TestClient(starlette_app)
        client.post("/api/bookmarks", json={"doc_id": "docs:setup.md", "user_id": "alice"})
        # Default user should see nothing
        assert client.get("/api/bookmarks").json() == []
        # Alice should see the bookmark
        response = client.get("/api/bookmarks?user_id=alice")
        assert len(response.json()) == 1


class TestGetBookmarksTool:
    """Tests for the get_bookmarks chat tool."""

    def test_no_bookmarks(self, app) -> None:
        result = _call_tool(app, "get_bookmarks")
        assert "No bookmarked" in result

    def test_with_bookmarks(self, app) -> None:
        bookmarks_store = server_module._get_bookmarks()
        bookmarks_store.add("docs:setup.md")
        result = _call_tool(app, "get_bookmarks")
        parsed = json.loads(result)
        assert len(parsed) == 1
        assert parsed[0]["doc_id"] == "docs:setup.md"
        assert parsed[0]["title"] == "Setup Guide"


class TestSourcesTreeEndpoints:
    """Tests for /api/sources/tree and /api/sources/{name}/tree."""

    def _make_app(self, tmp_path: Path, source_name: str = "docs"):
        source_dir = tmp_path / source_name
        source_dir.mkdir()
        config = Config(
            access_mode="off",
            sources=[RepoSource(name=source_name, path=str(source_dir))],
            data_dir=str(tmp_path / "data"),
            poll_interval_seconds=9999,
        )
        mcp = server_module.init_app(config)
        kb = server_module._get_kb()
        return mcp, kb

    def test_single_source_tree_returns_files(self, tmp_path: Path) -> None:
        mcp, kb = self._make_app(tmp_path)
        try:
            kb.upsert_document(
                "docs:a.md",
                "",
                {"source": "docs", "file_path": "a.md", "title": "A", "is_chunk": False},
            )
            kb.upsert_document(
                "docs:sub/b.md",
                "",
                {
                    "source": "docs",
                    "file_path": "sub/b.md",
                    "title": "B",
                    "is_chunk": False,
                },
            )

            client = TestClient(server_module.build_app(mcp))
            response = client.get("/api/sources/docs/tree")
            assert response.status_code == 200
            body = response.json()
            assert body["source"] == "docs"
            paths = [f["file_path"] for f in body["files"]]
            assert paths == ["a.md", "sub/b.md"]
            assert body["files"][0]["doc_id"] == "docs:a.md"
            assert body["files"][0]["title"] == "A"
            # Contract C2: every file carries the full field set.
            for f in body["files"]:
                assert set(f) == _TREE_FILE_FIELDS
            assert body["files"][0]["source"] == "docs"
        finally:
            kb.close()

    def test_single_source_tree_excludes_chunks(self, tmp_path: Path) -> None:
        mcp, kb = self._make_app(tmp_path)
        try:
            kb.upsert_document(
                "docs:a.md",
                "",
                {"source": "docs", "file_path": "a.md", "title": "A", "is_chunk": False},
            )
            kb.upsert_document(
                "docs:a.md#chunk0",
                "content",
                {
                    "source": "docs",
                    "file_path": "a.md",
                    "title": "A",
                    "chunk_index": 0,
                    "is_chunk": True,
                },
            )

            client = TestClient(server_module.build_app(mcp))
            response = client.get("/api/sources/docs/tree")
            assert response.status_code == 200
            assert len(response.json()["files"]) == 1
        finally:
            kb.close()

    def test_single_source_tree_unknown_source(self, tmp_path: Path) -> None:
        mcp, kb = self._make_app(tmp_path)
        try:
            client = TestClient(server_module.build_app(mcp))
            response = client.get("/api/sources/nonexistent/tree")
            assert response.status_code == 404
        finally:
            kb.close()

    def test_bulk_tree_returns_all_sources(self, tmp_path: Path) -> None:
        # Two configured sources, with docs in each.
        source_a = tmp_path / "a"
        source_a.mkdir()
        source_b = tmp_path / "b"
        source_b.mkdir()
        config = Config(
            access_mode="off",
            sources=[
                RepoSource(name="a", path=str(source_a)),
                RepoSource(name="b", path=str(source_b)),
            ],
            data_dir=str(tmp_path / "data"),
            poll_interval_seconds=9999,
        )
        mcp = server_module.init_app(config)
        kb = server_module._get_kb()
        try:
            kb.upsert_document(
                "a:one.md",
                "",
                {"source": "a", "file_path": "one.md", "is_chunk": False},
            )
            kb.upsert_document(
                "b:two.md",
                "",
                {"source": "b", "file_path": "two.md", "is_chunk": False},
            )

            client = TestClient(server_module.build_app(mcp))
            response = client.get("/api/sources/tree")
            assert response.status_code == 200
            body = response.json()
            assert "sources" in body
            names = {s["source"] for s in body["sources"]}
            assert names == {"a", "b"}
            by_name = {s["source"]: s for s in body["sources"]}
            assert [f["file_path"] for f in by_name["a"]["files"]] == ["one.md"]
            assert [f["file_path"] for f in by_name["b"]["files"]] == ["two.md"]
            # Contract C2: the bulk tree returns the same per-file fields.
            for entry in body["sources"]:
                for f in entry["files"]:
                    assert set(f) == _TREE_FILE_FIELDS
        finally:
            kb.close()

    def test_bulk_tree_empty_when_no_sources(self, tmp_path: Path) -> None:
        config = Config(
            access_mode="off",
            sources=[],
            data_dir=str(tmp_path / "data"),
            poll_interval_seconds=9999,
        )
        mcp = server_module.init_app(config)
        kb = server_module._get_kb()
        try:
            client = TestClient(server_module.build_app(mcp))
            response = client.get("/api/sources/tree")
            assert response.status_code == 200
            assert response.json() == {"sources": []}
        finally:
            kb.close()

    def test_bulk_tree_includes_configured_but_unindexed_source(
        self,
        tmp_path: Path,
    ) -> None:
        # A configured source that has no documents indexed yet should still
        # appear in the bulk response so the sidebar can show it.
        mcp, kb = self._make_app(tmp_path, source_name="freshly-added")
        try:
            client = TestClient(server_module.build_app(mcp))
            response = client.get("/api/sources/tree")
            assert response.status_code == 200
            body = response.json()
            assert len(body["sources"]) == 1
            assert body["sources"][0]["source"] == "freshly-added"
            assert body["sources"][0]["files"] == []
        finally:
            kb.close()

    def test_single_source_tree_includes_type_field(self, tmp_path: Path) -> None:
        """Regression: each file in the tree must ship its classifier ``type``.

        The webapp's /journal page filters by ``type === "journal"``; if the
        endpoint silently degrades the type field to "documentation" for every
        file, the page shows zero entries. Pin the field so future regressions
        of either the classifier defaults or the SQL projection in
        ``get_source_files`` are caught.
        """
        from docserver.config import DocTypesConfig, classify_doc_type

        mcp, kb = self._make_app(tmp_path, source_name="docs")
        try:
            cfg = DocTypesConfig()  # baked-in defaults (journal/, prompts/)
            kb.upsert_document(
                "docs:journal/2026-05-18.md",
                "",
                {
                    "source": "docs",
                    "file_path": "journal/2026-05-18.md",
                    "title": "Today",
                    "is_chunk": False,
                    "type": classify_doc_type(
                        "journal/2026-05-18.md",
                        "docs",
                        cfg,
                    ),
                },
            )
            kb.upsert_document(
                "docs:guide.md",
                "",
                {
                    "source": "docs",
                    "file_path": "guide.md",
                    "title": "Guide",
                    "is_chunk": False,
                    "type": classify_doc_type("guide.md", "docs", cfg),
                },
            )

            client = TestClient(server_module.build_app(mcp))
            response = client.get("/api/sources/docs/tree")
            assert response.status_code == 200
            by_path = {f["file_path"]: f for f in response.json()["files"]}
            assert by_path["journal/2026-05-18.md"]["type"] == "journal"
            assert by_path["guide.md"]["type"] == "documentation"
        finally:
            kb.close()

    def test_bulk_tree_includes_type_field(self, tmp_path: Path) -> None:
        """Same regression as the single-source case, for the bulk endpoint.

        The Journal page calls ``GET /api/sources/tree`` (bulk) and filters
        client-side by ``type``. Both endpoints must ship the field.
        """
        from docserver.config import DocTypesConfig, classify_doc_type

        source_a = tmp_path / "a"
        source_a.mkdir()
        source_b = tmp_path / "b"
        source_b.mkdir()
        config = Config(
            access_mode="off",
            sources=[
                RepoSource(name="a", path=str(source_a)),
                RepoSource(name="b", path=str(source_b)),
            ],
            data_dir=str(tmp_path / "data"),
            poll_interval_seconds=9999,
        )
        mcp = server_module.init_app(config)
        kb = server_module._get_kb()
        try:
            cfg = DocTypesConfig()
            kb.upsert_document(
                "a:journal/x.md",
                "",
                {
                    "source": "a",
                    "file_path": "journal/x.md",
                    "is_chunk": False,
                    "type": classify_doc_type("journal/x.md", "a", cfg),
                },
            )
            kb.upsert_document(
                "b:docs/y.md",
                "",
                {
                    "source": "b",
                    "file_path": "docs/y.md",
                    "is_chunk": False,
                    "type": classify_doc_type("docs/y.md", "b", cfg),
                },
            )

            client = TestClient(server_module.build_app(mcp))
            response = client.get("/api/sources/tree")
            assert response.status_code == 200
            by_name = {s["source"]: s for s in response.json()["sources"]}
            a_file = by_name["a"]["files"][0]
            b_file = by_name["b"]["files"][0]
            assert a_file["file_path"] == "journal/x.md"
            assert a_file["type"] == "journal"
            assert b_file["file_path"] == "docs/y.md"
            assert b_file["type"] == "documentation"
        finally:
            kb.close()


class TestApiSearchEndpoint:
    """GET /api/search: contract C1 (type filters, type field, limit validation)."""

    @pytest.fixture
    def client(self, app):
        kb = server_module._get_kb()
        # A journal doc that also matches "port", next to the fixture's
        # documentation doc (docs:setup.md, type defaults to documentation).
        kb.upsert_document(
            "docs:journal/day.md",
            "",
            {
                "source": "docs",
                "file_path": "journal/day.md",
                "title": "Day",
                "is_chunk": False,
                "total_chunks": 1,
                "type": "journal",
            },
        )
        kb.upsert_document(
            "docs:journal/day.md#chunk0",
            "Changed the SSH port on the server today.",
            {
                "source": "docs",
                "file_path": "journal/day.md",
                "title": "Day",
                "chunk_index": 0,
                "total_chunks": 1,
                "is_chunk": True,
                "type": "journal",
            },
        )
        return TestClient(server_module.build_app(app))

    def _ids(self, response) -> set[str]:
        assert response.status_code == 200, response.text
        return {row["doc_id"] for row in response.json()}

    def test_unfiltered_returns_both_types(self, client) -> None:
        ids = self._ids(client.get("/api/search", params={"q": "port"}))
        assert ids == {"docs:setup.md", "docs:journal/day.md"}

    def test_rows_carry_type_and_contract_fields(self, client) -> None:
        rows = client.get("/api/search", params={"q": "port"}).json()
        assert rows
        for row in rows:
            assert set(row) == _SEARCH_ROW_FIELDS
        types = {row["doc_id"]: row["type"] for row in rows}
        assert types == {"docs:setup.md": "documentation", "docs:journal/day.md": "journal"}

    def test_exclude_types_comma_separated(self, client) -> None:
        response = client.get(
            "/api/search", params={"q": "port", "exclude_types": "journal, prompt"}
        )
        assert self._ids(response) == {"docs:setup.md"}

    def test_exclude_type_repeated(self, client) -> None:
        """The webapp's current form: one exclude_type param per type."""
        response = client.get("/api/search?q=port&exclude_type=journal&exclude_type=prompt")
        assert self._ids(response) == {"docs:setup.md"}

    def test_both_forms_merge(self, client) -> None:
        response = client.get(
            "/api/search?q=port&exclude_types=prompt&exclude_type=journal&exclude_type=%20journal%20"
        )
        assert self._ids(response) == {"docs:setup.md"}

    @pytest.mark.parametrize("limit", ["0", "-5"])
    def test_non_positive_limit_is_clamped_to_one(self, client, limit: str) -> None:
        response = client.get("/api/search", params={"q": "port", "limit": limit})
        assert response.status_code == 200
        assert len(response.json()) == 1

    def test_limit_is_capped_at_the_rerank_candidates(self, client) -> None:
        """No search returns more parents than it reranks chunks (40 by default)."""
        empty = SearchOutcome(results=[], timings=SearchTimings())
        kb = server_module._get_kb()
        with patch.object(kb, "search_documents_detailed", return_value=empty) as search:
            client.get("/api/search", params={"q": "port", "limit": "500"})
            assert search.call_args.kwargs["n_results"] == 40
            client.get("/api/search", params={"q": "port", "limit": "25"})
            assert search.call_args.kwargs["n_results"] == 25

    def test_api_search_keeps_the_knowledge_base_count(self, client) -> None:
        """W2 (#48): /api/search passes no per-call count, so it reranks 40."""
        empty = SearchOutcome(results=[], timings=SearchTimings())
        kb = server_module._get_kb()
        with patch.object(kb, "search_documents_detailed", return_value=empty) as search:
            client.get("/api/search", params={"q": "port"})
        assert search.call_args.kwargs.get("rerank_candidates") is None

    def test_limit_above_100_is_capped(self, client) -> None:
        empty = SearchOutcome(results=[], timings=SearchTimings())
        kb = server_module._get_kb()
        with (
            patch.object(type(kb), "rerank_candidates", new_callable=PropertyMock) as candidates,
            patch.object(kb, "search_documents_detailed", return_value=empty) as search,
        ):
            candidates.return_value = 500
            client.get("/api/search", params={"q": "port", "limit": "500"})
        assert search.call_args.kwargs["n_results"] == 100

    def test_non_integer_limit_returns_400(self, client) -> None:
        response = client.get("/api/search", params={"q": "port", "limit": "abc"})
        assert response.status_code == 400
        assert "limit" in response.json()["error"]


# ---- W3 (#48): /api/search drops a search whose client has gone --------------


class _AsgiClient:
    """Sends one GET straight to the ASGI app, as uvicorn would, and hangs up when
    the test sets ``hang_up``. ``told`` is set once the app has heard of it.

    TestClient cannot do this: it never reports a disconnect while the app runs.
    """

    def __init__(self) -> None:
        self.hang_up = asyncio.Event()
        self.told = asyncio.Event()
        self.sent: list[dict] = []
        self._body_sent = False

    async def receive(self) -> dict:
        if not self._body_sent:
            self._body_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await self.hang_up.wait()
        self.told.set()
        return {"type": "http.disconnect"}

    async def send(self, message: dict) -> None:
        self.sent.append(message)

    @property
    def status(self) -> int:
        return next(m["status"] for m in self.sent if m["type"] == "http.response.start")

    @property
    def body(self) -> bytes:
        return b"".join(m.get("body", b"") for m in self.sent if m["type"] == "http.response.body")


def _search_scope(query: str) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/search",
        "raw_path": b"/api/search",
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
        "state": {},
    }


async def _until(condition, timeout: float = 10.0) -> None:
    """Wait for a condition that has no event to wait on (the gate's count)."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        await asyncio.sleep(0.01)


class TestApiSearchDisconnect:
    """A search whose client has gone runs no model work after the server sees it (F3)."""

    async def test_gone_while_queued_at_the_public_gate(
        self, app, caplog, monkeypatch, model_spies
    ) -> None:
        public = Scope.public(frozenset({"docs"}))
        monkeypatch.setattr(
            server_module, "access_from_request", lambda request: SimpleNamespace(scope=public)
        )
        gate = server_module._public_search_gate
        held, release = threading.Event(), threading.Event()

        def hold_gate() -> None:
            with gate.admit():
                held.set()
                release.wait(10)

        holder = threading.Thread(target=hold_gate, daemon=True)
        holder.start()
        model_spies.reset()  # the app fixture embedded its chunks
        client = _AsgiClient()
        asgi = server_module.build_app(app)
        try:
            assert await asyncio.to_thread(held.wait, 10)
            with caplog.at_level(logging.INFO, logger="docserver"):
                request = asyncio.create_task(
                    asgi(_search_scope("q=port"), client.receive, client.send)
                )
                await _until(lambda: gate.admitted == 2)  # the search waits at the gate
                client.hang_up.set()
                await asyncio.wait_for(client.told.wait(), 10)
                release.set()
                await asyncio.wait_for(request, 10)
        finally:
            release.set()
            holder.join(5)

        assert client.status == 499
        model_spies.embed.assert_not_called()
        model_spies.rerank.assert_not_called()
        abandoned = _search_records(caplog, "search_abandoned")
        assert [(r.stage, r.where) for r in abandoned] == [("gate", "api_search")]
        assert _search_records(caplog, "api_search") == []
        assert server_module._get_kb().search_health()["searches"] == 0

    async def test_gone_while_queued_for_the_inference_slot(
        self, app, caplog, monkeypatch, model_spies
    ) -> None:
        model_spies.reset()  # the app fixture embedded its chunks
        slot = _QueuedSlot(wait_at=1)  # another search holds the slot
        monkeypatch.setattr(embedding_module, "INFERENCE_SLOT", slot)
        client = _AsgiClient()
        asgi = server_module.build_app(app)
        try:
            with caplog.at_level(logging.INFO, logger="docserver"):
                request = asyncio.create_task(
                    asgi(_search_scope("q=port"), client.receive, client.send)
                )
                assert await asyncio.to_thread(slot.waiting.wait, 10)
                client.hang_up.set()
                await asyncio.wait_for(client.told.wait(), 10)
                slot.free.set()
                await asyncio.wait_for(request, 10)
        finally:
            slot.free.set()

        assert client.status == 499
        model_spies.embed.assert_not_called()
        model_spies.rerank.assert_not_called()
        abandoned = _search_records(caplog, "search_abandoned")
        assert [r.stage for r in abandoned] == ["embed_slot"]
        assert abandoned[0].slot_wait_ms >= 0.0
        assert _search_records(caplog, "api_search") == []

    async def test_client_that_stays_gets_the_search_as_before(
        self, app, caplog, model_spies
    ) -> None:
        model_spies.reset()  # the app fixture embedded its chunks
        client = _AsgiClient()
        asgi = server_module.build_app(app)
        with caplog.at_level(logging.INFO, logger="docserver"):
            await asyncio.wait_for(asgi(_search_scope("q=port"), client.receive, client.send), 60)

        assert client.status == 200
        assert [row["doc_id"] for row in json.loads(client.body)] == ["docs:setup.md"]
        model_spies.embed.assert_called_once()
        model_spies.rerank.assert_called_once()
        assert _search_records(caplog, "search_abandoned") == []
        records = _search_records(caplog, "api_search")
        assert len(records) == 1
        assert records[0].slot_wait_ms >= 0.0

    async def test_a_failing_disconnect_check_leaves_the_search_running(self, app, caplog) -> None:
        client = _AsgiClient()

        async def broken_receive() -> dict:
            raise RuntimeError("receive broke")

        asgi = server_module.build_app(app)
        with caplog.at_level(logging.INFO, logger="docserver"):
            await asyncio.wait_for(asgi(_search_scope("q=port"), broken_receive, client.send), 60)

        assert client.status == 200
        assert len(_search_records(caplog, "disconnect_watch_failed")) == 1
        assert len(_search_records(caplog, "api_search")) == 1


# ---- W9: visible degradation, no CORS, a bad API key ------------------------


def _chroma_down():
    return patch.object(
        server_module._get_kb()._collection, "query", side_effect=RuntimeError("chroma down")
    )


class TestSearchDegradation:
    def test_search_docs_degraded_note(self, app):
        with _chroma_down():
            result = _call_tool(app, "search_docs", query="what port does the web server use")
        first = result.splitlines()[0]
        assert first.startswith("Note: search degraded")
        assert "dense" in first
        assert "[1] " in result, "BM25 still answers"

    def test_search_docs_degraded_note_without_results(self, app):
        with _chroma_down():
            result = _call_tool(app, "search_docs", query="zzzqqq")
        assert result.startswith("Note: search degraded")
        assert "No matching documents found." in result

    def test_search_docs_healthy_has_no_note(self, app):
        result = _call_tool(app, "search_docs", query="what port does the web server use")
        assert result.startswith("[1] ")

    def test_api_search_degraded_header(self, app):
        client = TestClient(server_module.build_app(app))
        with _chroma_down():
            response = client.get("/api/search", params={"q": "port"})
        assert response.status_code == 200
        assert response.headers["x-search-degraded"] == "dense"
        healthy = client.get("/api/search", params={"q": "port"})
        assert "x-search-degraded" not in healthy.headers

    def test_health_reports_search(self, app):
        server_module._get_kb().update_source_check("docs")  # the source itself is fine
        client = TestClient(server_module.build_app(app))
        body = client.get("/health").json()
        assert body["status"] == "healthy"
        assert body["search"]["searches"] == 0
        assert body["search"]["last_search_degraded"] is False

        with _chroma_down():
            client.get("/api/search", params={"q": "port"})
        body = client.get("/health").json()
        assert body["status"] == "degraded"
        assert body["search"]["last_degraded_stages"] == ["dense"]
        assert body["search"]["last_errors"] == {"dense": "RuntimeError: chroma down"}

        client.get("/api/search", params={"q": "port"})
        assert client.get("/health").json()["status"] == "healthy"


def _age_last_degradation(minutes: float) -> None:
    """Pretend the last (degraded) search finished *minutes* ago."""
    from datetime import UTC, datetime, timedelta

    kb = server_module._get_kb()
    stamp = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
    with kb._search_health_lock:
        kb._search_health["last_search_at"] = stamp
        kb._search_health["last_degraded_at"] = stamp


class TestSearchDegradedWindow:
    """/health counts a degraded last search only for a while (W9 gate N1)."""

    def _degrade(self, app) -> TestClient:
        server_module._get_kb().update_source_check("docs")
        client = TestClient(server_module.build_app(app))
        with _chroma_down():
            client.get("/api/search", params={"q": "port"})
        return client

    def test_recent_degradation_counts(self, app):
        client = self._degrade(app)
        _age_last_degradation(server_module._SEARCH_DEGRADED_WINDOW_S / 60 - 1)
        assert client.get("/health").json()["status"] == "degraded"

    def test_old_degradation_expires(self, app):
        client = self._degrade(app)
        _age_last_degradation(server_module._SEARCH_DEGRADED_WINDOW_S / 60 + 1)
        body = client.get("/health").json()
        assert body["status"] == "healthy"
        assert body["search"]["last_search_degraded"] is True
        assert body["search"]["last_degraded_at"] is not None, "still reported"

    def test_window_is_fifteen_minutes(self):
        assert server_module._SEARCH_DEGRADED_WINDOW_S == 15 * 60


class TestNoCors:
    def test_no_cors_headers(self, app):
        client = TestClient(server_module.build_app(app))
        responses = [
            client.get("/health"),
            client.get("/api/search", params={"q": "port"}),
            client.get("/api/search"),
            client.get("/api/sources/tree"),
            client.get("/api/documents/docs:setup.md"),
            client.get("/api/conversations"),
            client.post("/api/chat", json={}),
            client.post("/api/chat/stream", json={}),
        ]
        for response in responses:
            assert "access-control-allow-origin" not in response.headers, response.url

    @pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream", "/api/conversations/abc"])
    def test_options_not_allowed(self, app, path):
        response = TestClient(server_module.build_app(app)).options(path)
        assert response.status_code == 405
        assert "access-control-allow-origin" not in response.headers


def _auth_error() -> Exception:
    import anthropic

    request = httpx.Request("GET", "https://api.anthropic.com/v1/models/x")
    response = httpx.Response(401, request=request)
    return anthropic.AuthenticationError("invalid x-api-key", response=response, body=None)


def test_invalid_api_key_does_not_crash_startup(tmp_path, monkeypatch):
    """A rejected key leaves the server up with chat marked unavailable.

    run_server() calls _probe_chat_model() at startup; before W9 the
    AuthenticationError escaped it and the process exited.
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "bad-key")
    monkeypatch.setattr(server_module, "_chat_model_valid", True)
    monkeypatch.setattr(server_module, "_chat_model_error", None)
    fake_client = MagicMock()
    fake_client.models.retrieve.side_effect = _auth_error()
    monkeypatch.setattr(server_module.anthropic, "Anthropic", lambda *a, **k: fake_client)

    config = Config(
        access_mode="off", sources=[], data_dir=str(tmp_path / "data"), poll_interval_seconds=9999
    )
    mcp = server_module.init_app(config)
    server_module._probe_chat_model("claude-x")  # as run_server() does
    try:
        client = TestClient(server_module.build_app(mcp))
        body = client.get("/health").json()
        assert body["chat_available"] is False
        assert body["chat_model_valid"] is False
        assert "key" in body["chat_model_error"].lower()
        assert client.post("/api/chat", json={"message": "hi"}).status_code == 503
    finally:
        server_module._get_kb().close()


def test_probe_other_api_error_is_transient(monkeypatch):
    """A 5xx during the probe is treated like a network error: chat stays available."""
    import anthropic

    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    monkeypatch.setattr(server_module, "_chat_model_valid", True)
    request = httpx.Request("GET", "https://api.anthropic.com/v1/models/x")
    error = anthropic.InternalServerError(
        "overloaded", response=httpx.Response(529, request=request), body=None
    )
    fake_client = MagicMock()
    fake_client.models.retrieve.side_effect = error
    monkeypatch.setattr(server_module.anthropic, "Anthropic", lambda *a, **k: fake_client)
    server_module._probe_chat_model("claude-x")
    assert server_module._chat_model_valid is True


def _not_found_error() -> Exception:
    import anthropic

    request = httpx.Request("GET", "https://api.anthropic.com/v1/models/x")
    response = httpx.Response(404, request=request)
    return anthropic.NotFoundError("model: no-such-model", response=response, body=None)


def test_public_chat_model_is_probed_when_it_differs(monkeypatch, caplog):
    """A wrong DOCSERVER_PUBLIC_CHAT_MODEL is reported at startup, as a warning,
    and leaves private chat available."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    monkeypatch.setattr(server_module, "_chat_model_valid", True)
    monkeypatch.setattr(server_module, "_chat_model_error", None)
    fake_client = MagicMock()

    def retrieve(model: str) -> object:
        if model == "no-such-model":
            raise _not_found_error()
        return MagicMock()

    fake_client.models.retrieve.side_effect = retrieve
    monkeypatch.setattr(server_module.anthropic, "Anthropic", lambda *a, **k: fake_client)

    with caplog.at_level("INFO", logger="docserver.server"):
        server_module._probe_chat_models("claude-x", "no-such-model")  # as run_server() does
    probed = [c.args[0] for c in fake_client.models.retrieve.call_args_list]
    assert probed == ["claude-x", "no-such-model"]
    failed = [r for r in caplog.records if r.event == "public_chat_model_probe_failed"]
    assert len(failed) == 1
    assert failed[0].levelname == "WARNING"
    assert "DOCSERVER_PUBLIC_CHAT_MODEL" in failed[0].getMessage()
    assert "no-such-model" in failed[0].getMessage()
    assert server_module._chat_model_valid is True
    assert server_module._chat_model_error is None


def test_public_chat_model_is_not_probed_twice(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    monkeypatch.setattr(server_module, "_chat_model_valid", True)
    fake_client = MagicMock()
    monkeypatch.setattr(server_module.anthropic, "Anthropic", lambda *a, **k: fake_client)
    server_module._probe_chat_models("claude-x", "claude-x")
    assert [c.args[0] for c in fake_client.models.retrieve.call_args_list] == ["claude-x"]
