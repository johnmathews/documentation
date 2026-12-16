"""One implementation of each documentation tool, shared by the chat agent and MCP.

The chat agent (``/api/chat``) and the MCP server expose the same five tools:
``search_docs``, ``query_docs``, ``get_document``, ``list_sources`` and
``get_bookmarks``. Both call the ``run_*`` functions here, so the two can't
drift apart. A :class:`ToolCaps` sets what differs between them:

- the chat agent runs inside a model context with a token budget, so it gets
  fewer results, short snippets and small document pages;
- MCP clients get full chunks and pages of up to 100 000 characters.

A caller mistake raises :class:`ToolError`. The MCP server re-raises it as
mcp's own ``ToolError`` (in ``server._run_tool``), which the client gets as an
error result with this text; the chat agent turns it back into the plain text
the model reads.

**Scope.** Every tool that reads documents takes ``allowed_sources`` (the request's
``Scope.allowed_sources``: None for every source) as a required keyword and hands it
to the knowledge base; the callers pass it in explicitly, so nothing here reads the
request context. ``get_bookmarks`` takes the whole ``Scope``: bookmarks are the
owner's, so a public scope gets :class:`NotInPublicScope`.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from docserver.knowledge_base import parent_doc_id

if TYPE_CHECKING:
    from docserver.access import Scope
    from docserver.bookmarks import BookmarkStore
    from docserver.knowledge_base import AllowedSources, KnowledgeBase, SearchOutcome

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolCaps:
    """How much one caller's tools may return.

    ``snippet_chars`` is None for full chunks. ``query_compact`` limits
    ``query_docs`` rows to ``doc_id``, ``title``, ``source`` and
    ``file_path``. ``caller`` labels the ``search`` log line.
    """

    caller: str
    search_default: int
    search_max: int
    snippet_chars: int | None
    doc_default_chars: int
    doc_max_chars: int
    query_max: int
    query_compact: bool
    json_indent: int | None


CHAT_CAPS = ToolCaps(
    caller="chat",
    search_default=3,
    search_max=10,
    snippet_chars=300,
    doc_default_chars=6_000,
    doc_max_chars=6_000,
    query_max=20,
    query_compact=True,
    json_indent=None,
)

# search_max is the most an MCP caller may ask for. run_search also caps it at
# the knowledge base's rerank candidates (DOCSERVER_RERANK_CANDIDATES, 40 by
# default): a search never returns more chunks than it reranks.
MCP_CAPS = ToolCaps(
    caller="mcp",
    search_default=10,
    search_max=50,
    snippet_chars=None,
    doc_default_chars=20_000,
    doc_max_chars=100_000,
    query_max=100,
    query_compact=False,
    json_indent=2,
)


class ToolError(Exception):
    """A tool call that cannot be answered as asked (bad ID, unknown name)."""


class DocumentNotFound(ToolError):
    """``get_document`` was given an ID that is not in the index.

    Also raised for an ID outside the caller's scope, with the same text, so a
    public caller cannot tell a private document from a missing one.
    """

    def __init__(self, doc_id: str) -> None:
        super().__init__(f"Document '{doc_id}' not found.")
        self.doc_id = doc_id


def public_refusal(what: str) -> str:
    """The one message every refusal in public scope uses, REST and MCP alike.

    *what* names the operation as the subject of the sentence, e.g.
    ``"Re-indexing"`` or ``"Viewing bookmarks"``.
    """
    return (
        f"{what} is not available in the public demo: the demo is read-only "
        "and shows only public documentation."
    )


class NotInPublicScope(ToolError):
    """A tool that writes, or reads the owner's data, called in public scope."""

    def __init__(self, what: str) -> None:
        super().__init__(public_refusal(what))


# ---- Search logging ----------------------------------------------------------

_PROC_STATUS = Path("/proc/self/status")


def _process_memory_mb(status_path: Path = _PROC_STATUS) -> tuple[float | None, float | None]:
    """Return this process's resident and swapped memory in MB, as ``(rss, swap)``.

    Read from ``VmRSS`` and ``VmSwap`` in ``/proc/self/status``; ``(None, None)``
    off Linux or when the file cannot be read or decoded. Never raises: a log
    field must not fail a search that worked.
    """
    try:
        text = status_path.read_text()
    except Exception:
        return None, None
    values: dict[str, float] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        if key in ("VmRSS", "VmSwap"):
            parts = rest.split()
            if parts and parts[0].isdigit():
                values[key] = round(int(parts[0]) / 1024, 1)
    return values.get("VmRSS"), values.get("VmSwap")


def search_log_extra(
    event: str,
    outcome: SearchOutcome[Any],  # pyright: ignore[reportExplicitAny]
    duration_ms: int,
    caller: str,
    ingestion_running: bool | None,
) -> dict[str, object]:
    """Fields for a search log line: stage timings plus process context.

    *caller* says which entry point ran the search: ``mcp`` (the MCP tool),
    ``chat`` (the chat agent's tool) or ``api`` (``/api/search``).
    """
    rss_mb, swap_mb = _process_memory_mb()
    return {
        "event": event,
        "duration_ms": duration_ms,
        **outcome.timings.as_log_fields(),
        "degraded": outcome.degraded,
        "ingestion_running": ingestion_running,
        "rss_mb": rss_mb,
        "swap_mb": swap_mb,
        "caller": caller,
    }


# ---- Tools -------------------------------------------------------------------


def _clamp(value: int | None, default: int, hi: int) -> int:
    return max(1, min(default if value is None else value, hi))


def _dumps(data: object, caps: ToolCaps) -> str:
    return json.dumps(data, indent=caps.json_indent, default=str)


def _exclude_list(exclude_types: list[str] | str | None) -> list[str] | None:
    """Accept a list or a comma-separated string; None when empty."""
    if isinstance(exclude_types, str):
        exclude_types = exclude_types.split(",")
    names = [t.strip() for t in exclude_types or [] if t.strip()]
    return names or None


def _format_hit(n: int, hit: dict[str, Any], snippet_chars: int | None) -> str:  # pyright: ignore[reportExplicitAny]
    """``[n] title — source:path § section``, a doc_id line, then the text."""
    meta: dict[str, Any] = hit.get("metadata", {})  # pyright: ignore[reportExplicitAny, reportAny]
    chunk_id = str(hit["doc_id"])
    header = f"[{n}] {meta.get('title') or 'Untitled'} — {meta.get('source', '?')}:{meta.get('file_path', '?')}"
    if meta.get("section_path"):
        header += f" § {meta['section_path']}"
    content = str(hit.get("content", ""))
    if snippet_chars is not None and len(content) > snippet_chars:
        content = content[:snippet_chars] + "..."
    score = float(hit.get("score", 0.0))  # pyright: ignore[reportAny]
    return (
        f"{header}\n"
        f"doc_id: {parent_doc_id(chunk_id)} | chunk: {chunk_id} | score: {score:.2f}\n"
        f"{content}"
    )


def run_search_docs(
    kb: KnowledgeBase,
    caps: ToolCaps,
    query: str,
    num_results: int | None = None,
    source: str | None = None,
    exclude_types: list[str] | str | None = None,
    *,
    allowed_sources: AllowedSources,
    ingestion_running: bool | None = None,
    rerank_candidates: int | None = None,
) -> str:
    """Hybrid search; one numbered result per block, blank-line separated.

    When a stage failed, a "Note: search degraded" line comes first.

    *rerank_candidates* is how many L1 chunks this search reranks, raised to the
    results asked for so it never reranks fewer chunks than it returns. The chat
    passes ``DOCSERVER_CHAT_RERANK_CANDIDATES``; None (MCP) keeps the knowledge
    base's own count.

    Logs the ``search`` event with stage timings and ``caps.caller``.
    """
    n_results = _clamp(
        num_results, caps.search_default, min(caps.search_max, kb.rerank_candidates)
    )
    t0 = time.monotonic()
    outcome = kb.search_detailed(
        query=query,
        n_results=n_results,
        source_filter=source or None,
        exclude_types=_exclude_list(exclude_types),
        allowed_sources=allowed_sources,
        rerank_candidates=None if rerank_candidates is None else max(rerank_candidates, n_results),
    )
    duration_ms = int((time.monotonic() - t0) * 1000)
    logger.info(
        "search_docs query=%r results=%d duration_ms=%d",
        query,
        len(outcome.results),
        duration_ms,
        extra=search_log_extra("search", outcome, duration_ms, caps.caller, ingestion_running),
    )
    if outcome.results:
        body = "\n\n".join(
            _format_hit(n, dict(hit), caps.snippet_chars)
            for n, hit in enumerate(outcome.results, start=1)
        )
    else:
        body = "No matching documents found."
    if outcome.degraded:
        note = (
            f"Note: search degraded — {', '.join(outcome.degraded)} failed; "
            "these results come from the stages that worked."
        )
        return f"{note}\n\n{body}"
    return body


def run_query_docs(
    kb: KnowledgeBase,
    caps: ToolCaps,
    *,
    allowed_sources: AllowedSources,
    source: str | None = None,
    file_path_contains: str | None = None,
    title_contains: str | None = None,
    created_after: str | None = None,
    created_before: str | None = None,
    limit: int | None = None,
    exclude_types: list[str] | str | None = None,
    modified_after: str | None = None,
    modified_before: str | None = None,
    order_by: str | None = None,
) -> str:
    """Parent-document metadata matching the filters, as JSON.

    Raises:
        ToolError: ``order_by`` is not one of ``QUERY_ORDERS``.
    """
    try:
        docs = kb.query_documents(
            source=source or None,
            file_path_contains=file_path_contains or None,
            title_contains=title_contains or None,
            created_after=created_after or None,
            created_before=created_before or None,
            limit=_clamp(limit, 20, caps.query_max),
            exclude_types=_exclude_list(exclude_types),
            modified_after=modified_after or None,
            modified_before=modified_before or None,
            order_by=order_by or "indexed",
            allowed_sources=allowed_sources,
        )
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    if not docs:
        return "No matching documents found."
    if caps.query_compact:
        keys = ("doc_id", "title", "source", "file_path")
        return _dumps([{k: d.get(k) for k in keys} for d in docs], caps)
    return _dumps(docs, caps)


def run_get_document(
    kb: KnowledgeBase,
    caps: ToolCaps,
    doc_id: str,
    offset: int = 0,
    max_chars: int | None = None,
    *,
    allowed_sources: AllowedSources,
) -> str:
    """One page of a document's text, with its metadata, as JSON.

    A parent whose own row is empty (a PDF) is rebuilt from its chunks. The
    page holds ``content[offset : offset + max_chars]``; ``next_offset`` is
    where the next page starts, or None at the end. Raises
    :class:`DocumentNotFound` for an unknown ID or one outside *allowed_sources*.
    """
    doc = kb.get_full_document(doc_id, allowed_sources=allowed_sources)
    if doc is None:
        raise DocumentNotFound(doc_id)
    content = str(doc.get("content") or "")
    total = len(content)
    start = max(0, min(offset, total))
    size = _clamp(max_chars, caps.doc_default_chars, caps.doc_max_chars)
    piece = content[start : start + size]
    end = start + len(piece)
    next_offset = end if end < total else None

    page: dict[str, object] = {k: v for k, v in doc.items() if k != "content"}
    page.update(
        total_chars=total,
        offset=start,
        returned_chars=len(piece),
        next_offset=next_offset,
    )
    if next_offset is not None:
        page["note"] = (
            f"Truncated: characters {start}-{end} of {total}. "
            f"Call get_document with offset={next_offset} for the next part."
        )
    page["content"] = piece
    return _dumps(page, caps)


def run_list_sources(kb: KnowledgeBase, caps: ToolCaps, *, allowed_sources: AllowedSources) -> str:
    """Indexed sources within *allowed_sources*, with file and chunk counts, as JSON."""
    summary = kb.get_sources_summary(allowed_sources=allowed_sources)
    if not summary:
        return "No sources have been indexed yet."
    return _dumps(summary, caps)


def run_get_bookmarks(
    kb: KnowledgeBase,
    caps: ToolCaps,
    bookmarks: BookmarkStore,
    user_id: str = "default",
    *,
    scope: Scope,
) -> str:
    """A user's bookmarks with each document's title, source and path, as JSON.

    Raises:
        NotInPublicScope: *scope* is not private. Bookmarks are the owner's.
    """
    if not scope.is_private:
        raise NotInPublicScope("Viewing bookmarks")
    rows = bookmarks.list_all(user_id or "default")
    if not rows:
        return "No bookmarked documents."
    enriched: list[dict[str, str | None]] = []
    for bm in rows:
        doc = kb.get_document(bm["doc_id"], allowed_sources=scope.allowed_sources)
        enriched.append(
            {
                "doc_id": bm["doc_id"],
                "bookmarked_at": bm["created_at"],
                "title": str(doc.get("title", "")) if doc else None,
                "source": str(doc.get("source", "")) if doc else None,
                "file_path": str(doc.get("file_path", "")) if doc else None,
            }
        )
    return _dumps(enriched, caps)
