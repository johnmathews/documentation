"""Tests for the shared tool implementations in docserver.tools."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

import pytest

from docserver.knowledge_base import KnowledgeBase, SearchOutcome, SearchTimings
from docserver.tools import (
    CHAT_CAPS,
    MCP_CAPS,
    DocumentNotFound,
    ToolError,
    run_get_document,
    run_list_sources,
    run_query_docs,
    run_search_docs,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def kb(tmp_path: Path) -> Iterator[KnowledgeBase]:
    store = KnowledgeBase(str(tmp_path / "data"))
    yield store
    store.close()


def _seed_parent(kb: KnowledgeBase, doc_id: str, content: str, **meta: Any) -> None:
    source, path = doc_id.split(":", 1)
    kb.upsert_document(
        doc_id,
        content,
        {
            "source": source,
            "file_path": path,
            "title": meta.get("title", "Doc"),
            "is_chunk": False,
            "total_chunks": meta.get("total_chunks", 1),
        },
    )


def _seed_chunk(kb: KnowledgeBase, parent: str, index: int, content: str) -> None:
    source, path = parent.split(":", 1)
    kb.upsert_document(
        f"{parent}#chunk{index}",
        content,
        {
            "source": source,
            "file_path": path,
            "title": "Doc",
            "chunk_index": index,
            "total_chunks": 2,
            "is_chunk": True,
        },
    )


class _FakeSearchKB:
    """Stands in for KnowledgeBase.search_detailed with fixed results."""

    def __init__(self, results: list[dict[str, Any]], rerank_candidates: int = 40) -> None:
        self._results = results
        self.rerank_candidates = rerank_candidates
        self.calls: list[dict[str, Any]] = []

    def search_detailed(self, **kwargs: Any) -> SearchOutcome[Any]:
        self.calls.append(kwargs)
        return SearchOutcome(results=self._results, timings=SearchTimings())


def _hit(n: int, content: str = "Body text.", section: str | None = "Setup > Ports") -> dict:
    return {
        "doc_id": f"docs:file{n}.md#chunk0",
        "content": content,
        "score": 1.5 - n,
        "metadata": {
            "title": f"Title {n}",
            "source": "docs",
            "file_path": f"file{n}.md",
            "section_path": section,
        },
    }


class TestGetDocument:
    def test_get_document_paging(self, kb: KnowledgeBase) -> None:
        content = "".join(chr(ord("a") + i % 26) for i in range(45_000))
        _seed_parent(kb, "docs:big.md", content)

        pages: list[dict[str, Any]] = []
        offset: int | None = 0
        while offset is not None:
            page = json.loads(
                run_get_document(kb, MCP_CAPS, "docs:big.md", offset=offset, allowed_sources=None)
            )
            pages.append(page)
            offset = page["next_offset"]

        assert [p["returned_chars"] for p in pages] == [20_000, 20_000, 5_000]
        assert all(p["total_chars"] == 45_000 for p in pages)
        assert [p["offset"] for p in pages] == [0, 20_000, 40_000]
        assert "".join(p["content"] for p in pages) == content
        assert "offset=20000" in pages[0]["note"]
        assert "note" not in pages[-1]
        assert pages[0]["title"] == "Doc"

    def test_get_document_max_chars_is_capped(self, kb: KnowledgeBase) -> None:
        _seed_parent(kb, "docs:big.md", "x" * 150_000)
        page = json.loads(
            run_get_document(kb, MCP_CAPS, "docs:big.md", max_chars=500_000, allowed_sources=None)
        )
        assert page["returned_chars"] == 100_000
        page = json.loads(
            run_get_document(kb, MCP_CAPS, "docs:big.md", max_chars=10, allowed_sources=None)
        )
        assert page["returned_chars"] == 10

    def test_get_document_chat_page_size(self, kb: KnowledgeBase) -> None:
        _seed_parent(kb, "docs:big.md", "y" * 20_000)
        page = json.loads(run_get_document(kb, CHAT_CAPS, "docs:big.md", allowed_sources=None))
        assert page["returned_chars"] == 6_000
        assert page["next_offset"] == 6_000

    def test_get_document_offset_past_end(self, kb: KnowledgeBase) -> None:
        _seed_parent(kb, "docs:small.md", "short")
        page = json.loads(
            run_get_document(kb, MCP_CAPS, "docs:small.md", offset=999, allowed_sources=None)
        )
        assert page["content"] == ""
        assert page["next_offset"] is None
        assert page["offset"] == 5

    def test_get_document_pdf_parent_reassembles(self, kb: KnowledgeBase) -> None:
        """A PDF parent row has empty content; the text lives in its chunks."""
        _seed_parent(kb, "docs:report.pdf", "", total_chunks=2)
        _seed_chunk(kb, "docs:report.pdf", 0, "First page text.")
        _seed_chunk(kb, "docs:report.pdf", 1, "Second page text.")
        page = json.loads(run_get_document(kb, MCP_CAPS, "docs:report.pdf", allowed_sources=None))
        assert "First page text." in page["content"]
        assert "Second page text." in page["content"]
        assert page["total_chars"] == len(page["content"])

    def test_get_document_reassembly_ignores_like_wildcards(self, kb: KnowledgeBase) -> None:
        """'_' and '%' in a path are literal: a_b.md must not collect axb.md's chunks."""
        _seed_parent(kb, "docs:a_b.md", "", total_chunks=1)
        _seed_chunk(kb, "docs:a_b.md", 0, "Own text.")
        _seed_parent(kb, "docs:axb.md", "", total_chunks=1)
        _seed_chunk(kb, "docs:axb.md", 0, "Other file's text.")
        _seed_parent(kb, "docs:100%.md", "", total_chunks=1)
        _seed_chunk(kb, "docs:100%.md", 0, "Percent text.")
        _seed_parent(kb, "docs:100%x.md", "", total_chunks=1)
        _seed_chunk(kb, "docs:100%x.md", 0, "Not mine.")
        page = json.loads(run_get_document(kb, MCP_CAPS, "docs:a_b.md", allowed_sources=None))
        assert page["content"] == "Own text."
        page = json.loads(run_get_document(kb, MCP_CAPS, "docs:100%.md", allowed_sources=None))
        assert page["content"] == "Percent text."

    def test_get_document_reassembly_is_case_sensitive(self, kb: KnowledgeBase) -> None:
        """SQLite LIKE ignores ASCII case; doc IDs do not."""
        _seed_parent(kb, "docs:README.md", "", total_chunks=1)
        _seed_chunk(kb, "docs:README.md", 0, "Upper.")
        _seed_parent(kb, "docs:readme.md", "", total_chunks=1)
        _seed_chunk(kb, "docs:readme.md", 0, "Lower.")
        page = json.loads(run_get_document(kb, MCP_CAPS, "docs:README.md", allowed_sources=None))
        assert page["content"] == "Upper."

    def test_get_document_not_found(self, kb: KnowledgeBase) -> None:
        with pytest.raises(DocumentNotFound, match=r"Document 'nope:x\.md' not found"):
            run_get_document(kb, MCP_CAPS, "nope:x.md", allowed_sources=None)
        assert issubclass(DocumentNotFound, ToolError)


class TestSearchFormat:
    def test_one_format_numbered(self) -> None:
        fake = _FakeSearchKB([_hit(1), _hit(2, section=None)])
        out = run_search_docs(fake, MCP_CAPS, "ports", allowed_sources=None)  # type: ignore[arg-type]
        assert out.startswith("[1] Title 1 — docs:file1.md § Setup > Ports\n")
        assert "doc_id: docs:file1.md | chunk: docs:file1.md#chunk0 | score: 0.50\n" in out
        assert "\n\n[2] Title 2 — docs:file2.md\n" in out
        assert "Body text." in out

    def test_chat_truncates_snippets_mcp_does_not(self) -> None:
        long = "z" * 500
        chat = run_search_docs(
            _FakeSearchKB([_hit(1, long)]), CHAT_CAPS, "q", allowed_sources=None
        )  # type: ignore[arg-type]
        mcp = run_search_docs(_FakeSearchKB([_hit(1, long)]), MCP_CAPS, "q", allowed_sources=None)  # type: ignore[arg-type]
        assert "z" * 300 + "..." in chat
        assert "z" * 301 not in chat
        assert long in mcp

    def test_result_count_defaults_and_caps(self) -> None:
        fake = _FakeSearchKB([])
        run_search_docs(fake, CHAT_CAPS, "q", allowed_sources=None)  # type: ignore[arg-type]
        run_search_docs(fake, CHAT_CAPS, "q", num_results=99, allowed_sources=None)  # type: ignore[arg-type]
        run_search_docs(fake, MCP_CAPS, "q", allowed_sources=None)  # type: ignore[arg-type]
        run_search_docs(fake, MCP_CAPS, "q", num_results=99, allowed_sources=None)  # type: ignore[arg-type]
        run_search_docs(fake, MCP_CAPS, "q", num_results=0, allowed_sources=None)  # type: ignore[arg-type]
        # MCP's 99 is capped at the 40 chunks a search reranks, not MCP's own 50.
        assert [c["n_results"] for c in fake.calls] == [3, 10, 10, 40, 1]

    def test_mcp_cap_follows_the_rerank_candidates(self) -> None:
        wide = _FakeSearchKB([], rerank_candidates=80)
        run_search_docs(wide, MCP_CAPS, "q", num_results=99, allowed_sources=None)  # type: ignore[arg-type]
        narrow = _FakeSearchKB([], rerank_candidates=5)
        run_search_docs(narrow, MCP_CAPS, "q", num_results=99, allowed_sources=None)  # type: ignore[arg-type]
        run_search_docs(narrow, CHAT_CAPS, "q", num_results=8, allowed_sources=None)  # type: ignore[arg-type]
        assert wide.calls[0]["n_results"] == MCP_CAPS.search_max == 50
        assert [c["n_results"] for c in narrow.calls] == [5, 5]

    def test_rerank_candidates_passed_per_call(self) -> None:
        """W2 (#48): the caller's count reaches the knowledge base; MCP passes none."""
        fake = _FakeSearchKB([])
        run_search_docs(fake, CHAT_CAPS, "q", rerank_candidates=30, allowed_sources=None)  # type: ignore[arg-type]
        run_search_docs(fake, MCP_CAPS, "q", allowed_sources=None)  # type: ignore[arg-type]
        assert fake.calls[0]["rerank_candidates"] == 30
        assert fake.calls[1]["rerank_candidates"] is None

    def test_rerank_candidates_never_below_the_results_asked_for(self) -> None:
        fake = _FakeSearchKB([])
        run_search_docs(
            fake,  # type: ignore[arg-type]
            CHAT_CAPS,
            "q",
            num_results=10,
            rerank_candidates=4,
            allowed_sources=None,
        )
        assert fake.calls[0]["n_results"] == 10
        assert fake.calls[0]["rerank_candidates"] == 10

    def test_empty(self) -> None:
        out = run_search_docs(_FakeSearchKB([]), MCP_CAPS, "q", allowed_sources=None)  # type: ignore[arg-type]
        assert out == "No matching documents found."

    def test_search_log_line_has_caller(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO, logger="docserver.tools"):
            run_search_docs(_FakeSearchKB([_hit(1)]), CHAT_CAPS, "q", allowed_sources=None)  # type: ignore[arg-type]
        events = [r for r in caplog.records if getattr(r, "event", None) == "search"]
        assert len(events) == 1
        assert events[0].caller == "chat"
        assert events[0].getMessage().startswith("search_docs query='q' results=1")


class TestQueryAndSources:
    def test_query_docs_chat_is_compact(self, kb: KnowledgeBase) -> None:
        _seed_parent(kb, "docs:a.md", "text")
        chat = json.loads(run_query_docs(kb, CHAT_CAPS, source="docs", allowed_sources=None))
        mcp = json.loads(run_query_docs(kb, MCP_CAPS, source="docs", allowed_sources=None))
        assert set(chat[0]) == {"doc_id", "title", "source", "file_path"}
        assert "created_at" in mcp[0]

    def test_query_docs_limit_capped(self, kb: KnowledgeBase) -> None:
        for i in range(25):
            _seed_parent(kb, f"docs:{i}.md", "text")
        assert (
            len(json.loads(run_query_docs(kb, CHAT_CAPS, limit=100, allowed_sources=None))) == 20
        )
        assert len(json.loads(run_query_docs(kb, MCP_CAPS, limit=100, allowed_sources=None))) == 25

    def test_query_docs_empty(self, kb: KnowledgeBase) -> None:
        assert (
            run_query_docs(kb, MCP_CAPS, source="none", allowed_sources=None)
            == "No matching documents found."
        )

    def test_list_sources(self, kb: KnowledgeBase) -> None:
        assert (
            run_list_sources(kb, MCP_CAPS, allowed_sources=None)
            == "No sources have been indexed yet."
        )
        _seed_parent(kb, "docs:a.md", "text")
        assert (
            json.loads(run_list_sources(kb, CHAT_CAPS, allowed_sources=None))[0]["source"]
            == "docs"
        )
