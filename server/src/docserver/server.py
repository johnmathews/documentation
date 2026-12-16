"""MCP server exposing documentation search and query tools via the mcp SDK's MCPServer."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import unquote

import anthropic
import uvicorn
from anthropic.types import MessageParam, TextBlock, ToolUseBlock
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as MCPToolError
from mcp.types import ToolAnnotations
from sse_starlette.sse import EventSourceResponse, ServerSentEvent
from starlette.responses import FileResponse, JSONResponse

from docserver.access import (
    AccessMiddleware,
    AccessPolicy,
    Scope,
    access_from_request,
    current_scope,
)
from docserver.bookmarks import BookmarkStore
from docserver.config import Config, RepoSource, load_config, load_doc_types_config_and_path
from docserver.conversations import ConversationStore

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from starlette.applications import Starlette
    from starlette.requests import Request

    from docserver.knowledge_base import AllowedSources
from docserver import tools
from docserver.ingestion import Ingester
from docserver.ingestion_supervisor import (
    IngesterSupervisor,
    IngestionAlreadyRunning,
    IngestionTimeout,
)
from docserver.knowledge_base import (
    QUERY_ORDERS,
    KnowledgeBase,
    SearchHealth,
    SearchOutcome,
    SearchTimings,
    SourceStatus,
    SourceSummary,
)
from docserver.logging_config import setup_logging
from docserver.public_limits import PublicChatLimiter, SearchBusy, SearchGate
from docserver.reranker import configure_reranker
from docserver.tools import CHAT_CAPS, MCP_CAPS

# Scalar type alias matching knowledge_base.Scalar
Scalar = str | int | float | bool | None

logger = logging.getLogger(__name__)


CHAT_MODEL = "claude-opus-4-7"
CHAT_MAX_TOKENS = 2048

# Updated by _probe_chat_model() at server startup. Defaults to True so the
# /api/chat handler does not block when the probe is skipped (no API key).
# Set to False if the probe definitively confirms the configured model is
# not resolvable; the chat handlers short-circuit with 503 in that case.
_chat_model_valid: bool = True
_chat_model_error: str | None = None


def _probe_chat_model(chat_model: str) -> None:
    """Verify the configured chat model resolves on the Anthropic API.

    Updates module-level ``_chat_model_valid`` / ``_chat_model_error`` so the
    /health endpoint can surface the result and the chat handlers can
    short-circuit cleanly. No-op if ``ANTHROPIC_API_KEY`` is unset — without
    a key we cannot probe and must assume the configuration is valid until
    a real request arrives. A rejected key (401/403) marks chat unavailable.
    A network failure or any other API error is treated as transient and does
    not. No Anthropic error escapes, so a bad key cannot stop the server.
    """
    global _chat_model_valid, _chat_model_error
    if not os.environ.get("ANTHROPIC_API_KEY"):
        logger.info(
            "Chat model probe skipped: ANTHROPIC_API_KEY not set.",
            extra={"event": "chat_model_probe_skipped", "model": chat_model},
        )
        return
    try:
        client = anthropic.Anthropic()
        client.models.retrieve(chat_model)
    except anthropic.NotFoundError as exc:
        _chat_model_valid = False
        _chat_model_error = exc.message
        logger.error(
            "Chat model probe failed: '%s' is not a valid Anthropic model — "
            "/api/chat will return 503 until the configuration is corrected. "
            "Set DOCSERVER_CHAT_MODEL to a valid model ID and restart.",
            chat_model,
            extra={
                "event": "chat_model_probe_failed",
                "model": chat_model,
                "error": exc.message,
            },
        )
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
        _chat_model_valid = False
        _chat_model_error = f"Anthropic API rejected the API key: {exc.message}"
        logger.error(
            "Chat model probe failed: the Anthropic API rejected ANTHROPIC_API_KEY — "
            "/api/chat will return 503 until the key is corrected and the server restarted.",
            extra={
                "event": "chat_model_probe_auth_failed",
                "model": chat_model,
                "status_code": exc.status_code,
            },
        )
    except anthropic.APIConnectionError as exc:
        logger.warning(
            "Chat model probe could not reach Anthropic API: %s — assuming valid.",
            exc,
            extra={"event": "chat_model_probe_network_error", "model": chat_model},
        )
    except anthropic.APIError as exc:
        logger.warning(
            "Chat model probe got an API error: %s — assuming valid.",
            exc,
            extra={"event": "chat_model_probe_api_error", "model": chat_model},
        )
    else:
        _chat_model_valid = True
        _chat_model_error = None
        logger.info(
            "Chat model probe ok: %s",
            chat_model,
            extra={"event": "chat_model_probe_ok", "model": chat_model},
        )


def _probe_public_chat_model(public_model: str) -> None:
    """Check at startup that ``DOCSERVER_PUBLIC_CHAT_MODEL`` resolves on the Anthropic API.

    Only logs: a wrong public model is a warning naming the setting, and leaves
    ``_chat_model_valid`` alone, so private chat stays available (public chats then
    fail with the API's error until the setting is fixed). Skipped without
    ``ANTHROPIC_API_KEY``; network and other API errors are treated as transient,
    and a rejected key is already reported by :func:`_probe_chat_model`.
    """
    if not os.environ.get("ANTHROPIC_API_KEY"):
        logger.info(
            "Public chat model probe skipped: ANTHROPIC_API_KEY not set.",
            extra={"event": "public_chat_model_probe_skipped", "model": public_model},
        )
        return
    try:
        anthropic.Anthropic().models.retrieve(public_model)
    except anthropic.NotFoundError as exc:
        logger.warning(
            "Public chat model probe failed: '%s' is not a valid Anthropic model — "
            "public (demo) chat will fail until the configuration is corrected. "
            "Set DOCSERVER_PUBLIC_CHAT_MODEL to a valid model ID and restart.",
            public_model,
            extra={
                "event": "public_chat_model_probe_failed",
                "model": public_model,
                "error": exc.message,
            },
        )
    except anthropic.APIError as exc:
        logger.warning(
            "Public chat model probe could not check '%s': %s — assuming valid.",
            public_model,
            exc,
            extra={"event": "public_chat_model_probe_error", "model": public_model},
        )
    else:
        logger.info(
            "Public chat model probe ok: %s",
            public_model,
            extra={"event": "public_chat_model_probe_ok", "model": public_model},
        )


def _probe_chat_models(chat_model: str, public_model: str) -> None:
    """The startup probes: the private chat model, then the public one when it differs."""
    _probe_chat_model(chat_model)
    if public_model != chat_model:
        _probe_public_chat_model(public_model)


# ---- Chat prompt building (pure functions, testable) -------------------------

# The chat instructions in public scope: no get_bookmarks there (bookmarks are the
# owner's), so no guideline that sends the model to it.
CHAT_SYSTEM_INSTRUCTIONS_PUBLIC = (
    "You are a documentation assistant for a home server infrastructure project. "
    "You have access to tools to search, query, and retrieve documents across all "
    "indexed sources.\n\n"
    "Guidelines:\n"
    "- The inventory summary below shows source names and document counts. "
    "Use list_sources for detailed indexing status.\n"
    "- For structural questions ('what journal entries exist', 'list documents'), "
    "use query_docs to list documents by source, path, title, or date range.\n"
    "- For content questions, use search_docs to find relevant chunks, then "
    "get_document to read full documents. Search proactively — don't guess.\n"
    "- You can search across ALL indexed sources. Every source is part of the "
    "same unified documentation server.\n"
    "- Be concise and direct."
)

CHAT_SYSTEM_INSTRUCTIONS = (
    CHAT_SYSTEM_INSTRUCTIONS_PUBLIC
    + "\n- Users can bookmark/favourite documents. When they mention 'bookmarks', "
    "'starred docs', 'favourites', or 'saved documents', use get_bookmarks to "
    "retrieve their bookmarked documents."
)

# Chat tools a public-scope request may not have.
_PRIVATE_ONLY_CHAT_TOOLS = frozenset({"get_bookmarks"})


def chat_instructions(scope: Scope) -> str:
    """The chat system instructions for *scope*."""
    return CHAT_SYSTEM_INSTRUCTIONS if scope.is_private else CHAT_SYSTEM_INSTRUCTIONS_PUBLIC


def _read_tool(title: str) -> dict[str, Any]:
    """MCPServer tool() arguments for a tool that only reads the corpus."""
    hints = ToolAnnotations(title=title, readOnlyHint=True, openWorldHint=False)
    return {"title": title, "annotations": hints}


def _reindex_tool(title: str) -> dict[str, Any]:
    """MCPServer tool() arguments for reindex: it changes the index from the
    sources' git remotes, adds nothing destructive, and repeats safely."""
    hints = ToolAnnotations(
        title=title,
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
    return {"title": title, "annotations": hints}


CHAT_TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_docs",
        "description": "Semantic search across indexed documentation.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query."},
                "num_results": {
                    "type": "integer",
                    "description": "Max results (default 3, max 10).",
                },
                "source": {"type": "string", "description": "Source name filter."},
                "exclude_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Document types to exclude. Common values: "
                        "'not-docs', 'journal', 'prompt'. The host UI may also "
                        "apply an exclusion that's merged with this list."
                    ),
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "query_docs",
        "description": (
            "List documents by source, path, title, or date range. Dates are UTC; "
            "a bound with an offset is converted."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Source name filter."},
                "file_path_contains": {"type": "string", "description": "Path substring."},
                "title_contains": {"type": "string", "description": "Title substring."},
                "created_after": {"type": "string", "description": "ISO date."},
                "created_before": {"type": "string", "description": "ISO date."},
                "modified_after": {
                    "type": "string",
                    "description": "ISO date; the file's last change in the clone.",
                },
                "modified_before": {"type": "string", "description": "ISO date."},
                "order_by": {
                    "type": "string",
                    "enum": list(QUERY_ORDERS),
                    "description": "Sort: newest first for dates, A-Z for path (default indexed).",
                },
                "limit": {"type": "integer", "description": "Max results (default 20)."},
                "exclude_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Document types to exclude (see search_docs).",
                },
            },
        },
    },
    {
        "name": "get_document",
        "description": (
            "Retrieve a document by ID (format: 'source:path'). Returns up to "
            "6000 characters; when next_offset is set, call again with "
            "offset=next_offset for the next part."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string", "description": "Document ID."},
                "offset": {
                    "type": "integer",
                    "description": "Character offset to start from (default 0).",
                },
            },
            "required": ["doc_id"],
        },
    },
    {
        "name": "list_sources",
        "description": "List indexed sources with file counts and status.",
        "input_schema": {"type": "object", "properties": {}},
        "cache_control": {"type": "ephemeral"},
    },
    {
        "name": "get_bookmarks",
        "description": "Get the user's bookmarked/starred/favourite documents.",
        "input_schema": {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "string",
                    "description": "User ID (default: 'default').",
                },
            },
        },
    },
]

CHAT_MAX_TOOL_ITERATIONS = 10
# Added after the tool results on the call that follows the last allowed tool round.
# With tool use off and a last turn of tool results only, the model may end its turn
# with no text (production, 2026-12-16), so the turn also asks for the answer.
CHAT_FINAL_ANSWER_PROMPT = (
    "No more tool calls are available. Answer the question now from the results "
    "above. If they do not hold the answer, say what they do show and what is missing."
)
# The history a chat request may carry: its last messages, whatever the scope.
CHAT_HISTORY_MESSAGES = 10

# The public demo's chat: fewer tool rounds, a cap on the visitor's message, and an
# ``x-llm-user`` header so llm-gateway books the call to ``demo``, never to the
# docs app's default user. The model is ``Config.public_chat_model``.
PUBLIC_CHAT_MAX_TOOL_ITERATIONS = 3
PUBLIC_CHAT_MAX_INPUT_CHARS = 2000
# The text of the history a public chat carries (its last CHAT_HISTORY_MESSAGES
# messages), summed. Bounds what one demo request can send to the model.
PUBLIC_CHAT_MAX_HISTORY_CHARS = 20_000
PUBLIC_CHAT_EXTRA_HEADERS: dict[str, str] = {"x-llm-user": "demo"}


def _history_text_chars(history: list[dict[str, Any]]) -> int:  # pyright: ignore[reportExplicitAny]
    """The characters of text in the history messages a chat request sends to the
    model: its last :data:`CHAT_HISTORY_MESSAGES` user and assistant messages. A
    message's ``content`` is a string, or a list of blocks whose ``text`` counts."""
    total = 0
    for item in history[-CHAT_HISTORY_MESSAGES:]:
        if item.get("role") not in ("user", "assistant"):
            continue
        content: object = item.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for block in cast("list[object]", content):
                if isinstance(block, dict):
                    text = cast("dict[str, object]", block).get("text")
                    if isinstance(text, str):
                        total += len(text)
    return total


def chat_tools_for(scope: Scope) -> list[dict[str, Any]]:  # pyright: ignore[reportExplicitAny]
    """The chat tools offered to the model in *scope*: all of them when private,
    without ``get_bookmarks`` when public."""
    if scope.is_private:
        return CHAT_TOOLS
    return [t for t in CHAT_TOOLS if t["name"] not in _PRIVATE_ONLY_CHAT_TOOLS]


# Type alias for the nested tree structure returned by KnowledgeBase.get_document_tree()
_TreeNode = dict[str, "Scalar | list[dict[str, Scalar]]"]

# Category key → display label mapping for inventory context
_CATEGORY_LABELS: list[tuple[str, str]] = [
    ("root_docs", "root"),
    ("docs", "docs"),
    ("journal", "journal"),
    ("engineering_team", "engineering"),
    ("skills", "skills"),
    ("runbooks", "runbooks"),
]


def build_inventory_context(
    doc_tree: list[_TreeNode],
    source_stats: Mapping[str, SourceSummary],
) -> str:
    """Build a compact inventory summary for the system prompt.

    Returns only per-source category counts — no per-document listings.
    The model should use query_docs/search_docs for document details.
    """
    total_files = 0
    total_chunks = 0
    source_lines: list[str] = []

    for src in doc_tree:
        src_name = str(src["source"])
        stats = source_stats.get(src_name)
        file_count = stats["file_count"] if stats else 0
        chunk_count = stats["chunk_count"] if stats else 0
        total_files += file_count
        total_chunks += chunk_count

        # Count documents per category
        categories: list[str] = []
        for key, label in _CATEGORY_LABELS:
            raw = src.get(key, [])
            count = len(raw) if isinstance(raw, list) else 0
            if count:
                categories.append(f"{count} {label}")

        cat_str = ", ".join(categories) if categories else "empty"
        source_lines.append(f"  {src_name}: {file_count} files ({cat_str})")

    header = (
        f"Documentation inventory: {len(doc_tree)} sources, "
        f"{total_files} files, {total_chunks} vector chunks."
    )
    if not source_lines:
        return header
    return header + "\n" + "\n".join(source_lines)


def build_system_prompt(context_parts: list[str]) -> str:
    """Combine system instructions with context parts into the full system prompt."""
    prompt = CHAT_SYSTEM_INSTRUCTIONS
    if context_parts:
        prompt += "\n\n" + "\n\n---\n\n".join(context_parts)
    return prompt


def _str_arg(tool_input: dict[str, Any], key: str, default: str = "") -> str:  # pyright: ignore[reportExplicitAny]
    """A model-supplied argument as a string; a missing key or a JSON null gives *default*."""
    value = tool_input.get(key)
    return default if value is None else str(value)


def _safe_int(value: Any, *, default: int, lo: int, hi: int) -> int:  # pyright: ignore[reportExplicitAny]
    """Coerce a model-supplied value to int within [lo, hi], falling back to default."""
    try:
        return max(lo, min(int(value), hi))
    except (TypeError, ValueError):
        return default


_TOOL_RESULT_COMPACT_THRESHOLD = 200  # Compact old tool results above this size


def _ingestion_running() -> bool | None:
    """Whether an ingestion cycle is running now; None before init_app."""
    return _supervisor.ingestion_running if _supervisor is not None else None


def _compact_old_tool_results(messages: list[MessageParam]) -> None:
    """Replace tool_result content from all but the latest tool-use round.

    After the model has consumed tool results and produced new tool calls,
    the verbose raw results from earlier rounds are no longer needed.
    Replacing them with short summaries prevents linear token accumulation.
    Mutates the messages list in-place.
    """
    # Find user messages containing tool_result lists (not plain text user messages)
    tool_msg_indices = [i for i, m in enumerate(messages) if isinstance(m.get("content"), list)]
    # Compact all except the most recent tool_result message
    for idx in tool_msg_indices[:-1]:
        content = messages[idx]["content"]
        for item in content:  # type: ignore[union-attr]
            if isinstance(item, dict) and item.get("type") == "tool_result":
                orig = str(item.get("content", ""))
                if len(orig) > _TOOL_RESULT_COMPACT_THRESHOLD:
                    item["content"] = f"[Prior result: {len(orig)} chars]"


def _parse_exclude_types(comma_lists: list[str], singles: list[str]) -> list[str] | None:
    """Merge ``exclude_types`` (comma-separated) and repeated ``exclude_type`` values.

    Values are trimmed, empty ones dropped and duplicates removed, keeping the
    first-seen order. Returns None when nothing is left.
    """
    merged: list[str] = []
    for value in [part for raw in comma_lists for part in raw.split(",")] + singles:
        name = value.strip()
        if name and name not in merged:
            merged.append(name)
    return merged or None


def _merge_exclude_types(
    model_supplied: object,
    request_excludes: list[str] | None,
) -> list[str] | None:
    """Union the model's exclude_types (if any) with the request-level policy.

    The model can pass either a list (preferred, per the tool schema) or a
    comma-separated string. We accept both and dedupe against the
    ``request_excludes`` set so a UI-enforced exclusion is always honoured
    regardless of what the model passes. Returns ``None`` when the union is
    empty so downstream callers can short-circuit cleanly.
    """
    model_list: list[str] = []
    if isinstance(model_supplied, list):
        model_list = [str(x) for x in cast("list[Any]", model_supplied) if x]
    elif isinstance(model_supplied, str) and model_supplied.strip():
        model_list = [t.strip() for t in model_supplied.split(",") if t.strip()]

    merged = list({*model_list, *(request_excludes or [])})
    return merged or None


def _chat_rerank_candidates() -> int:
    """``DOCSERVER_CHAT_RERANK_CANDIDATES``: the chunks a chat search reranks.

    Falls back to the default before :func:`init_app` has run, as in tests that
    call :func:`_execute_chat_tool` directly.
    """
    return (_config or Config(sources=[])).chat_rerank_candidates


def _execute_chat_tool(
    kb: KnowledgeBase,
    tool_name: str,
    tool_input: dict[str, Any],  # pyright: ignore[reportExplicitAny]
    request_exclude_types: list[str] | None = None,
    *,
    scope: Scope,
) -> str:
    """Run one chat tool call through :mod:`docserver.tools` and return its text.

    The model's input is coerced here (it may send strings or nothing for
    numbers); the tool itself is the same function the MCP server calls,
    with :data:`~docserver.tools.CHAT_CAPS`. A :class:`~docserver.tools.ToolError`
    comes back as its message, which the model reads as the result.

    *request_exclude_types* is the policy supplied in the HTTP request body
    (UI-driven exclusion). It is unioned with any exclude_types the model
    passes, so a UI-enforced policy always wins.

    *scope* is the chat request's: every tool reads only its sources, and
    ``get_bookmarks`` refuses a public scope (it is not offered there either,
    see :func:`chat_tools_for`).
    """
    allowed = scope.allowed_sources
    try:
        if tool_name == "search_docs":
            # A public search queues at the public search gate; when it is full the
            # model reads the busy message as the result.
            with _search_slot(scope):
                return tools.run_search_docs(
                    kb,
                    CHAT_CAPS,
                    _str_arg(tool_input, "query"),
                    num_results=_safe_int(
                        tool_input.get("num_results"),
                        default=CHAT_CAPS.search_default,
                        lo=1,
                        hi=CHAT_CAPS.search_max,
                    ),
                    source=_str_arg(tool_input, "source") or None,
                    exclude_types=_merge_exclude_types(
                        tool_input.get("exclude_types"), request_exclude_types
                    ),
                    allowed_sources=allowed,
                    ingestion_running=_ingestion_running(),
                    rerank_candidates=_chat_rerank_candidates(),
                )
        if tool_name == "query_docs":
            return tools.run_query_docs(
                kb,
                CHAT_CAPS,
                allowed_sources=allowed,
                source=_str_arg(tool_input, "source") or None,
                file_path_contains=_str_arg(tool_input, "file_path_contains") or None,
                title_contains=_str_arg(tool_input, "title_contains") or None,
                created_after=_str_arg(tool_input, "created_after") or None,
                created_before=_str_arg(tool_input, "created_before") or None,
                modified_after=_str_arg(tool_input, "modified_after") or None,
                modified_before=_str_arg(tool_input, "modified_before") or None,
                order_by=_str_arg(tool_input, "order_by") or None,
                limit=_safe_int(tool_input.get("limit"), default=20, lo=1, hi=CHAT_CAPS.query_max),
                exclude_types=_merge_exclude_types(
                    tool_input.get("exclude_types"), request_exclude_types
                ),
            )
        if tool_name == "get_document":
            return tools.run_get_document(
                kb,
                CHAT_CAPS,
                _str_arg(tool_input, "doc_id"),
                offset=_safe_int(tool_input.get("offset"), default=0, lo=0, hi=sys.maxsize),
                allowed_sources=allowed,
            )
        if tool_name == "list_sources":
            return tools.run_list_sources(kb, CHAT_CAPS, allowed_sources=allowed)
        if tool_name == "get_bookmarks":
            return tools.run_get_bookmarks(
                kb,
                CHAT_CAPS,
                _get_bookmarks(),
                _str_arg(tool_input, "user_id", "default") or "default",
                scope=scope,
            )
    except (tools.ToolError, SearchBusy) as exc:
        return str(exc)
    return f"Unknown tool: {tool_name}"


def _log_token_usage(response: Any, *, iteration: int) -> None:  # pyright: ignore[reportExplicitAny]
    """Log token usage from an Anthropic API response."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return
    logger.info(
        "Chat API tokens: input=%d output=%d cache_read=%d cache_create=%d (iteration %d)",
        getattr(usage, "input_tokens", 0),
        getattr(usage, "output_tokens", 0),
        getattr(usage, "cache_read_input_tokens", 0),
        getattr(usage, "cache_creation_input_tokens", 0),
        iteration,
        extra={"event": "chat_token_usage", "iteration": iteration},
    )


# Module-level references, initialized by init_app() or run_server().
_kb: KnowledgeBase | None = None
_ingester: Ingester | None = None
_supervisor: IngesterSupervisor | None = None
_config: Config | None = None
_conversations: ConversationStore | None = None
_bookmarks: BookmarkStore | None = None
# Public chat allowances, built from the config in init_app().
_public_chat_limiter: PublicChatLimiter | None = None
# Public searches (REST, MCP, chat tool) queue here, one running and two waiting,
# before they reach INFERENCE_SLOT. Private searches skip it.
_public_search_gate = SearchGate(in_flight=1, waiting=2)


# How often /api/search asks whether its client is still connected.
_DISCONNECT_POLL_S = 0.1
# The status /api/search answers when its client has gone (nginx's "client closed
# request"). Nobody reads it; uvicorn's access log shows it.
_CLIENT_GONE_STATUS = 499


async def _flag_when_disconnected(request: Request, gone: threading.Event) -> None:
    """Set *gone* once *request*'s client has disconnected, asking every 100 ms.

    Runs as a task beside a search thread, which checks *gone* between stages. Under
    uvicorn ``is_disconnected()`` sees the ``http.disconnect`` that a closed connection
    queues; its first call takes the GET's empty request body. If asking fails, the
    watch stops and the search runs to the end.
    """
    try:
        while not await request.is_disconnected():
            await asyncio.sleep(_DISCONNECT_POLL_S)
    except Exception:
        logger.warning(
            "Could not watch for a disconnected client; the search runs to the end.",
            exc_info=True,
            extra={"event": "disconnect_watch_failed"},
        )
        return
    gone.set()


@contextlib.contextmanager
def _search_slot(scope: Scope) -> Iterator[None]:
    """Hold the public search gate for a public *scope*; nothing for a private one.

    Raises :class:`~docserver.public_limits.SearchBusy` when the gate is full.
    """
    if scope.is_private:
        yield
        return
    with _public_search_gate.admit():
        yield


# Cache for the chat system prompt's inventory context. Each chat request
# would otherwise scan the documents table and re-render the tree; under
# bursty chat that re-allocates without changing the result. A short TTL
# (60s) trades a small staleness window — bounded by the ingestion cadence
# of ~30 min — for a per-request shortcut.
#
# One entry per scope, keyed by the scope's allowed sources (None for private):
# the private inventory names every source, so it must never reach a public chat.
_INVENTORY_CACHE_TTL_SECONDS = 60.0
_inventory_cache_lock = threading.Lock()
# allowed_sources -> (rendered_inventory, expires_at_monotonic)
_inventory_cache: dict[frozenset[str] | None, tuple[str, float]] = {}


def _get_cached_inventory(kb: KnowledgeBase, allowed_sources: AllowedSources) -> str:
    """Return the chat-system-prompt inventory of *allowed_sources*, with a short TTL cache."""
    now = time.monotonic()
    with _inventory_cache_lock:
        cached = _inventory_cache.get(allowed_sources)
        if cached is not None and cached[1] > now:
            return cached[0]
    # Build outside the lock so concurrent chat requests don't serialize
    # on the table scan; the worst case is a few duplicate builds during
    # a cache miss, which is harmless.
    doc_tree = kb.get_document_tree(allowed_sources=allowed_sources)
    source_stats = {
        s["source"]: s for s in kb.get_sources_summary(allowed_sources=allowed_sources)
    }
    inventory = build_inventory_context(doc_tree, source_stats)
    with _inventory_cache_lock:
        _inventory_cache[allowed_sources] = (
            inventory,
            time.monotonic() + _INVENTORY_CACHE_TTL_SECONDS,
        )
    return inventory


def _invalidate_inventory_cache() -> None:
    """Clear every cached inventory string. Called after a successful ingest."""
    with _inventory_cache_lock:
        _inventory_cache.clear()


# /health's per-source summary (a GROUP BY over every documents row) only
# changes when an ingestion cycle writes, so it is computed once and kept until
# the supervisor reports a finished cycle (issue 23). One entry holds every
# source, tagged with the knowledge base it came from; a public /health filters
# it to its scope's sources, the same rows the scoped query returns. The
# generation counter stops a build that started before an invalidation from
# storing its stale result.
_summary_cache_lock = threading.Lock()
_summary_cache: tuple[KnowledgeBase, list[SourceSummary]] | None = None
_summary_cache_generation = 0


def _cached_sources_summary(
    kb: KnowledgeBase, allowed_sources: AllowedSources
) -> list[SourceSummary]:
    """``kb.get_sources_summary`` for *allowed_sources*, from the cache when it holds *kb*'s."""
    global _summary_cache
    with _summary_cache_lock:
        cached = _summary_cache
        generation = _summary_cache_generation
    if cached is not None and cached[0] is kb:
        summary = cached[1]
    else:
        summary = kb.get_sources_summary(allowed_sources=None)
        with _summary_cache_lock:
            if generation == _summary_cache_generation:
                _summary_cache = (kb, summary)
    if allowed_sources is None:
        return list(summary)
    return [s for s in summary if s["source"] in allowed_sources]


def _invalidate_sources_summary_cache() -> None:
    """Drop the cached per-source summary; the next /health recomputes it."""
    global _summary_cache, _summary_cache_generation
    with _summary_cache_lock:
        _summary_cache = None
        _summary_cache_generation += 1


def _on_ingestion_cycle_success() -> None:
    """The supervisor's hook after a cycle that finished: drop what it may have changed."""
    _invalidate_inventory_cache()
    _invalidate_sources_summary_cache()


# Single shared Anthropic client. The SDK's underlying httpx client holds a
# connection pool; creating a new instance per request leaks sockets and
# grows memory over time. Created lazily on first use inside
# _get_anthropic_client so that tests and CLI commands that never touch the
# chat endpoint do not require ANTHROPIC_API_KEY to be set.
#
# The client is also keyed on the current ``anthropic.Anthropic`` class
# object. Tests patch that attribute to swap in mock clients; if the class
# has been replaced since the cached client was built, we rebuild so the
# new patch takes effect.
_anthropic_client: anthropic.Anthropic | None = None
_anthropic_client_class: type | None = None


def _get_anthropic_client(api_key: str) -> anthropic.Anthropic:
    """Return a process-wide Anthropic client, creating it on first call.

    In production, ``anthropic.Anthropic`` is stable for the life of the
    process so the client is built exactly once and all chat requests share
    the same httpx connection pool. In tests that patch the class, the
    identity check rebuilds the cache whenever the class is swapped.
    """
    global _anthropic_client, _anthropic_client_class
    cls = anthropic.Anthropic
    if _anthropic_client is None or _anthropic_client_class is not cls:
        _anthropic_client = cls(api_key=api_key)
        _anthropic_client_class = cls
    return _anthropic_client


def _get_kb() -> KnowledgeBase:
    assert _kb is not None, "Server not initialized — call init_app() first"
    return _kb


def _get_ingester() -> Ingester:
    assert _ingester is not None, "Server not initialized — call init_app() first"
    return _ingester


def _get_supervisor() -> IngesterSupervisor:
    assert _supervisor is not None, "Server not initialized — call init_app() first"
    return _supervisor


def _get_config() -> Config:
    assert _config is not None, "Server not initialized — call init_app() first"
    return _config


def _get_conversations() -> ConversationStore:
    assert _conversations is not None, "Server not initialized — call init_app() first"
    return _conversations


def _get_bookmarks() -> BookmarkStore:
    assert _bookmarks is not None, "Server not initialized — call init_app() first"
    return _bookmarks


# /health reads "degraded" for a degraded last search only this long after
# it, so one blip on a quiet server does not leave it degraded indefinitely.
_SEARCH_DEGRADED_WINDOW_S = 15 * 60


def _search_degraded_now(search: SearchHealth) -> bool:
    """Whether the last search was degraded and ran within the window."""
    degraded_at = search["last_degraded_at"]
    if not search["last_search_degraded"] or degraded_at is None:
        return False
    age = datetime.now(UTC) - datetime.fromisoformat(degraded_at)
    return age.total_seconds() <= _SEARCH_DEGRADED_WINDOW_S


def _json(
    data: object, status_code: int = 200, headers: dict[str, str] | None = None
) -> JSONResponse:
    """A JSON response. The webapp calls the API server-side, same-origin, so
    there are no CORS headers."""
    return JSONResponse(data, status_code=status_code, headers=headers)


@dataclass
class _ChatRequest:
    """Parsed and validated chat request shared by /api/chat and /api/chat/stream."""

    system_blocks: list[dict[str, Any]]  # pyright: ignore[reportExplicitAny]
    messages: list[MessageParam]
    conversation_id: str | None
    page_context: dict[str, str] | None
    history: list[dict[str, str]]
    user_message: str
    model: str
    client: anthropic.Anthropic
    # Stage 2 W2.4: caller-provided document-type exclusion list. Applied to
    # every search_docs / query_docs tool invocation regardless of what the
    # model passes — the UI toggle controls policy, not the model.
    exclude_types: list[str]
    # The request's scope: the tools read only its sources, and the inventory,
    # instructions and tool list are the ones for it.
    scope: Scope
    tools: list[dict[str, Any]]  # pyright: ignore[reportExplicitAny]
    # Tool rounds allowed after the first model call (fewer in public scope).
    max_tool_iterations: int = CHAT_MAX_TOOL_ITERATIONS
    # Sent with every model call; public chat names its user for llm-gateway.
    extra_headers: dict[str, str] | None = None

    def model_call_kwargs(self, final: bool = False) -> dict[str, Any]:  # pyright: ignore[reportExplicitAny]
        """The arguments of each ``messages.create`` call for this request.

        ``extra_headers`` is passed only when set, so a private call is exactly
        what it was before public chat existed. With *final* the call also sets
        ``tool_choice`` to ``none``, so the model must answer in text: the call
        after the last allowed tool round. ``tools`` stays, because the history
        holds ``tool_use`` blocks.
        """
        kwargs: dict[str, Any] = {  # pyright: ignore[reportExplicitAny]
            "model": self.model,
            "max_tokens": CHAT_MAX_TOKENS,
            "system": self.system_blocks,
            "messages": self.messages,
            "tools": self.tools,
        }
        if final:
            kwargs["tool_choice"] = {"type": "none"}
        if self.extra_headers:
            kwargs["extra_headers"] = self.extra_headers
        return kwargs

    def ask_for_answer(self) -> None:
        """Ask for the answer in the last user turn, after its tool results.

        Called once, before the final call: ``tool_choice`` ``none`` stops tool use,
        but alone it does not make the model write (``CHAT_FINAL_ANSWER_PROMPT``).
        """
        content = self.messages[-1]["content"]
        if isinstance(content, list):
            content.append({"type": "text", "text": CHAT_FINAL_ANSWER_PROMPT})  # type: ignore[arg-type]

    def log_round_cap(self, iterations: int, *, stream: bool) -> None:
        """Log that the next model call is the final one, made with tool use off."""
        logger.info(
            "Chat round cap: %d tool rounds done, final call without tools.",
            iterations,
            extra={
                "event": "chat_round_cap",
                "iterations": iterations,
                "max_tool_iterations": self.max_tool_iterations,
                "stream": stream,
            },
        )


def _public_chat_refusal(access_ip: str) -> JSONResponse | None:
    """Count one public chat from *access_ip*, or the 429 that refuses it."""
    limiter = _public_chat_limiter
    assert limiter is not None, "Server not initialized — call init_app() first"
    refusal = limiter.try_acquire(access_ip)
    if refusal is None:
        return None
    logger.warning(
        "Public chat refused: %s.",
        refusal.reason,
        extra={
            "event": "public_chat_limited",
            "reason": refusal.reason,
            "client_ip": access_ip,
            "retry_after_seconds": refusal.retry_after_seconds,
        },
    )
    return _json(
        {"error": refusal.message},
        429,
        headers={"Retry-After": str(refusal.retry_after_seconds)},
    )


async def _prepare_chat_request(request: Request) -> _ChatRequest | JSONResponse:
    """Parse and validate a chat request body, build system blocks and messages.

    Returns a _ChatRequest on success, or a JSONResponse error to return directly.

    In public scope the chat is the demo's: a stored conversation is neither read
    nor written (a ``conversation_id`` in the body is ignored; the history comes
    only from the body), the message may be at most
    :data:`PUBLIC_CHAT_MAX_INPUT_CHARS` long and the history's text at most
    :data:`PUBLIC_CHAT_MAX_HISTORY_CHARS` (400 otherwise), the visitor's allowance is
    counted last, once the request is otherwise good (429 when used up), and the
    model, tool rounds and ``x-llm-user`` header are the public ones.
    """
    kb = _get_kb()
    access = access_from_request(request)
    scope = access.scope
    public = not scope.is_private
    body: dict[str, Any] = await request.json()  # pyright: ignore[reportExplicitAny, reportAny]
    message: str = body.get("message", "")  # pyright: ignore[reportAny]
    if not message:
        return _json({"error": "Missing 'message'"}, 400)
    if public and len(message) > PUBLIC_CHAT_MAX_INPUT_CHARS:
        return _json(
            {
                "error": f"Your message is {len(message):,} characters long; the demo chat "
                f"accepts at most {PUBLIC_CHAT_MAX_INPUT_CHARS:,}. Shorten it and send it again."
            },
            400,
        )

    current_doc_id: str | None = body.get("doc_id")  # pyright: ignore[reportAny]
    page_context: dict[str, str] | None = body.get("page_context")  # pyright: ignore[reportAny]
    history: list[dict[str, str]] = body.get("history", [])  # pyright: ignore[reportAny]
    if public and _history_text_chars(history) > PUBLIC_CHAT_MAX_HISTORY_CHARS:
        return _json(
            {
                "error": "This conversation is too long for the demo chat (limit: "
                f"{PUBLIC_CHAT_MAX_HISTORY_CHARS:,} characters of history). Start a new chat."
            },
            400,
        )
    conversation_id: str | None = (
        body.get("conversation_id") if scope.persist_chat else None  # pyright: ignore[reportAny]
    )
    raw_excludes: object = body.get("exclude_types", [])  # pyright: ignore[reportAny]
    exclude_types: list[str] = (
        [str(x) for x in cast("list[Any]", raw_excludes) if x]
        if isinstance(raw_excludes, list)
        else []
    )

    # Build system prompt as content blocks for caching
    current_date = datetime.now(UTC).strftime("%Y-%m-%d")
    system_blocks: list[dict[str, Any]] = [  # pyright: ignore[reportExplicitAny]
        {
            "type": "text",
            "text": f"Today's date is {current_date} (UTC).\n\n{chat_instructions(scope)}",
            "cache_control": {"type": "ephemeral"},
        },
    ]

    inventory = await asyncio.to_thread(_get_cached_inventory, kb, scope.allowed_sources)

    page_hint = ""
    if current_doc_id:
        page_hint = (
            f"The user is viewing document '{current_doc_id}'. "
            "Use get_document to read it if relevant."
        )
    elif page_context:
        ctx_source = page_context.get("source", "")
        ctx_category = page_context.get("category", "")
        if ctx_source and ctx_category:
            page_hint = f"The user is browsing '{ctx_category}' in '{ctx_source}'."
        elif ctx_source:
            page_hint = f"The user is browsing source '{ctx_source}'."

    dynamic_parts = [inventory]
    if page_hint:
        dynamic_parts.append(page_hint)
    system_blocks.append({"type": "text", "text": "\n\n".join(dynamic_parts)})

    messages: list[MessageParam] = []
    for h in history[-CHAT_HISTORY_MESSAGES:]:
        role = h["role"]
        if role in ("user", "assistant"):
            messages.append({"role": role, "content": h["content"]})
    messages.append({"role": "user", "content": message})

    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        return _json({"error": "ANTHROPIC_API_KEY not configured on server"}, 503)

    if public:
        refused = _public_chat_refusal(access.client_ip)
        if refused is not None:
            return refused
        model = _get_config().public_chat_model
    else:
        model = os.environ.get("DOCSERVER_CHAT_MODEL", CHAT_MODEL)
    client = _get_anthropic_client(api_key)

    return _ChatRequest(
        system_blocks=system_blocks,
        messages=messages,
        conversation_id=conversation_id,
        page_context=page_context,
        history=history,
        user_message=message,
        model=model,
        client=client,
        exclude_types=exclude_types,
        scope=scope,
        tools=chat_tools_for(scope),
        max_tool_iterations=(
            PUBLIC_CHAT_MAX_TOOL_ITERATIONS if public else CHAT_MAX_TOOL_ITERATIONS
        ),
        extra_headers=dict(PUBLIC_CHAT_EXTRA_HEADERS) if public else None,
    )


async def _persist_conversation(req: _ChatRequest, reply: str) -> str:
    """Store the exchange in ``conversations.db`` (private scope only) and return its ID:
    the request's ``conversation_id`` updated, or a new conversation."""
    assert req.scope.persist_chat, "a public chat must never reach conversations.db"
    conversations = _get_conversations()
    chat_messages = [h for h in req.history if h.get("role") in ("user", "assistant")]
    chat_messages.append({"role": "user", "content": req.user_message})
    chat_messages.append({"role": "assistant", "content": reply})
    if req.conversation_id:
        await asyncio.to_thread(
            conversations.update, req.conversation_id, chat_messages, req.page_context
        )
        return req.conversation_id
    return await asyncio.to_thread(conversations.create, chat_messages, req.page_context)


# The first line of each search_docs result: "[n] title — source:path".
_SEARCH_RESULT_HEADER = re.compile(r"^\[\d+\] ", re.MULTILINE)


def _tool_result_summary(tool_name: str, result_text: str) -> str:
    """Return a concise human-readable summary of a tool result."""
    if "No matching documents found" in result_text or "not found" in result_text:
        return "No results"
    if tool_name == "search_docs":
        count = len(_SEARCH_RESULT_HEADER.findall(result_text))
        return f"{count} result{'s' if count != 1 else ''} found"
    if tool_name == "query_docs":
        try:
            docs = json.loads(result_text)
            return f"Found {len(docs)} document{'s' if len(docs) != 1 else ''}"
        except (json.JSONDecodeError, TypeError):
            return "Results returned"
    if tool_name == "get_document":
        return f"Document retrieved ({len(result_text):,} chars)"
    if tool_name == "list_sources":
        try:
            sources = json.loads(result_text)
            return f"Listed {len(sources)} source{'s' if len(sources) != 1 else ''}"
        except (json.JSONDecodeError, TypeError):
            return "Sources listed"
    if tool_name == "get_bookmarks":
        if "No bookmarked" in result_text:
            return "No bookmarks"
        try:
            bookmarks = json.loads(result_text)
            return f"{len(bookmarks)} bookmark{'s' if len(bookmarks) != 1 else ''}"
        except (json.JSONDecodeError, TypeError):
            return "Bookmarks retrieved"
    return f"{len(result_text):,} chars"


async def _run_tool[**P](
    name: str,
    fn: Callable[P, str],
    *args: P.args,
    **kwargs: P.kwargs,
) -> str:
    """Run an MCP tool's body on a worker thread and log one ``mcp_tool_call``.

    The bodies make blocking calls (SQLite, Chroma, ONNX inference). Run on
    the event loop, one slow search stalls every other request, /health
    included. A failure is logged and re-raised; MCPServer turns it into an
    error result for the client.

    A :class:`~docserver.tools.ToolError` (a caller mistake: bad ID, unknown
    name) is re-raised as mcp's own ``ToolError``. mcp 2 passes only that
    class's text to the client; anything else reaches it as a bare "Error
    executing tool <name>", and the calling model could not correct itself.

    Cancellation counts as a failure too: when a client drops a slow call,
    the handler is cancelled (``asyncio.CancelledError``, a BaseException)
    and the event says ``ok=false``. The worker thread itself cannot be
    stopped and runs to the end of its body.
    """
    t0 = time.monotonic()
    error: BaseException | None = None
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except tools.ToolError as exc:
        error = exc
        raise MCPToolError(str(exc)) from exc
    except BaseException as exc:
        error = exc
        raise
    finally:
        duration_ms = int((time.monotonic() - t0) * 1000)
        logger.log(
            logging.INFO if error is None else logging.WARNING,
            "mcp_tool_call tool=%s ok=%s duration_ms=%d",
            name,
            error is None,
            duration_ms,
            extra={
                "event": "mcp_tool_call",
                "tool": name,
                "duration_ms": duration_ms,
                "ok": error is None,
                "error_type": type(error).__name__ if error is not None else None,
            },
        )


def _start_background_cycle(
    supervisor: IngesterSupervisor,
    sources: list[str] | None,
    force: bool,
    origin: str,
) -> dict[str, object]:
    """Start one ingestion cycle on a daemon thread and return at once.

    Shared by ``POST /rescan`` and the ``reindex`` tool; ``origin`` names
    the caller in log messages and events (``rescan``, ``rescan_timeout``,
    ...). Returns ``{"status": "already_running"}`` when a cycle is in
    flight, else ``{"status": "started", "force", "sources"}``. The cycle's
    outcome lands in the supervisor's ``last_ingestion`` /
    ``last_failure``, which ``/health`` and ``ingestion_status`` report.

    Concurrency is owned by the supervisor: only one cycle runs at a time,
    whoever triggered it. The ``ingestion_running`` check here is a cheap
    pre-check; the supervisor enforces the rule inside its spawn.
    """
    label = origin.capitalize()
    if supervisor.ingestion_running:
        logger.info(
            "%s trigger ignored: ingestion already running.",
            label,
            extra={
                "event": f"{origin}_noop_already_running",
                "force": force,
                "sources": sources or "all",
            },
        )
        return {"status": "already_running"}

    def _run() -> None:
        try:
            t0 = time.monotonic()
            stats = supervisor.run_subprocess_cycle(sources=sources, force=force)
            duration_ms = int((time.monotonic() - t0) * 1000)
            logger.info(
                "%s completed in %dms: stats=%s",
                label,
                duration_ms,
                stats,
                extra={"event": origin, "duration_ms": duration_ms, "stats": stats},
            )
        except IngestionAlreadyRunning:
            # Another cycle (scheduler or an earlier trigger) raced with us
            # between the pre-check and the subprocess spawn; nothing to do.
            logger.info(
                "%s skipped: supervisor reports another cycle in flight.",
                label,
                extra={"event": f"{origin}_skipped_overlap"},
            )
        except IngestionTimeout as exc:
            logger.error(
                "%s worker timed out: %s",
                label,
                exc,
                extra={"event": f"{origin}_timeout"},
            )
        except Exception:
            logger.exception("%s failed.", label, extra={"event": f"{origin}_failed"})

    threading.Thread(target=_run, name=f"{origin}-cycle", daemon=True).start()
    return {"status": "started", "force": force, "sources": sources or "all"}


def create_mcp(config: Config) -> MCPServer:
    """Create and return the MCPServer instance with all tools registered.

    Every route and tool reads the request's scope (``AccessMiddleware``): the
    REST routes through :func:`~docserver.access.access_from_request`, the tool
    shells through :func:`~docserver.access.current_scope`, which they pass to
    their bodies. A public scope sees only its sources, gets the same 404 for a
    private name as for a missing one, and is refused every write and every
    read of the owner's data (bookmarks, conversations, ingestion state).
    """

    def _visible_sources(scope: Scope) -> list[RepoSource]:
        """The configured sources *scope* may see, in config order."""
        allowed = scope.allowed_sources
        return [s for s in config.sources if allowed is None or s.name in allowed]

    def _refuse_public(what: str) -> JSONResponse:
        """The one REST refusal of a public-scope request (``tools.public_refusal``)."""
        return _json({"error": tools.public_refusal(what)}, 403)

    def _require_private(scope: Scope, what: str) -> None:
        """Raise :class:`~docserver.tools.NotInPublicScope` unless *scope* is private."""
        if not scope.is_private:
            raise tools.NotInPublicScope(what)

    server = MCPServer(
        "Documentation Server",
        instructions=(
            "Personal documentation server for John's home server infrastructure "
            "and software projects. Contains indexed markdown documentation, dev "
            "journals, learning notes, and engineering team reports from multiple "
            "git repositories.\n\n"
            "Use these tools when you need information about:\n"
            "- Home server setup (Proxmox, Docker, VMs, networking, storage)\n"
            "- Monitoring and observability (Prometheus, Grafana, Loki, exporters)\n"
            "- Self-hosted services and their configuration\n"
            "- Project architecture, design decisions, and development history\n"
            "- Past debugging sessions, incident notes, and operational runbooks\n\n"
            # No source names here: every client gets these instructions, whatever
            # its scope. list_sources names the sources the caller may search.
            "Start with search_docs for natural language questions, or list_sources "
            "to see which documentation sources you can search."
        ),
    )

    # ---- Health endpoint ------------------------------------------------

    def _compute_source_status(
        status_row: SourceStatus | None,
        poll_interval: int,
    ) -> str:
        """Derive a per-source health label from its status record.

        Returns one of: ``"healthy"``, ``"warning"``, ``"error"``, ``"unknown"``.
        """
        if status_row is None:
            return "unknown"

        # Any consecutive failures -> escalate based on count.
        failures = status_row["consecutive_failures"]
        if failures >= 2:
            return "error"
        if failures == 1:
            return "warning"

        last_checked = status_row["last_checked"]
        if last_checked is None:
            return "unknown"

        # Check staleness relative to poll interval.
        from datetime import UTC, datetime

        try:
            checked_dt = datetime.fromisoformat(last_checked)
            age_seconds = (datetime.now(UTC) - checked_dt).total_seconds()
        except (ValueError, TypeError):
            return "unknown"

        if age_seconds > poll_interval * 5:
            return "error"
        if age_seconds > poll_interval * 2:
            return "warning"
        return "healthy"

    def _overall_status(chroma_ok: bool, labels: list[str], search: SearchHealth) -> str:
        """``error`` if every source is error/unknown, ``degraded`` if any is
        warning/error, Chroma is down or a recent search was degraded, else
        ``healthy``."""
        if not chroma_ok:
            overall = "degraded"
        elif not labels:
            overall = "healthy"
        elif all(s in ("error", "unknown") for s in labels):
            overall = "error"
        elif any(s in ("warning", "error") for s in labels):
            overall = "degraded"
        else:
            overall = "healthy"
        if _search_degraded_now(search) and overall == "healthy":
            overall = "degraded"
        return overall

    def _chat_available() -> bool:
        return _chat_model_valid and bool(os.environ.get("ANTHROPIC_API_KEY"))

    def _public_health(scope: Scope) -> dict[str, object]:
        """``/health`` for a public scope: the overall status of its sources, whether
        chat is available, and each visible source's name, ``repo_url`` and
        ``branch`` (public repositories; the webapp's "View on GitHub" link).
        No counts, errors, stats, ingestion progress or Chroma error."""
        kb = _get_kb()
        summary = _cached_sources_summary(kb, scope.allowed_sources)
        statuses = kb.get_source_statuses()
        labels = [
            _compute_source_status(statuses.get(s["source"]), config.poll_interval_seconds)
            for s in summary
        ]
        chroma_ok, _ = kb.ping_chroma()
        return {
            "status": _overall_status(chroma_ok, labels, kb.search_health()),
            "chat_available": _chat_available(),
            "sources": [
                {"source": s.name, "repo_url": s.github_url, "branch": s.branch}
                for s in _visible_sources(scope)
            ],
        }

    @server.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        try:
            scope = access_from_request(request).scope
            if not scope.is_private:
                return JSONResponse(await asyncio.to_thread(_public_health, scope))
            kb = _get_kb()
            ingester = _get_ingester()
            summary, last_check_times, source_statuses = await asyncio.to_thread(
                lambda: (
                    _cached_sources_summary(kb, None),
                    ingester.get_last_check_times(),
                    kb.get_source_statuses(),
                )
            )
            poll_interval = config.poll_interval_seconds

            # Live-ping Chroma so we don't keep returning healthy when the
            # sidecar is unreachable. Run on a worker thread so the event
            # loop stays free; chromadb's HttpClient has its own httpx-level
            # timeout so the call returns within seconds even if Chroma is
            # unresponsive.
            chroma_ok, chroma_error = await asyncio.to_thread(kb.ping_chroma)

            sources_out: list[dict[str, str | int | None]] = []
            per_source_labels: list[str] = []
            repo_by_name = {s.name: s for s in config.sources}

            for src in summary:
                name = src["source"]
                st = source_statuses.get(name)
                label = _compute_source_status(st, poll_interval)
                per_source_labels.append(label)

                repo = repo_by_name.get(name)
                sources_out.append(
                    {
                        "source": name,
                        "source_status": label,
                        "file_count": src["file_count"],
                        "chunk_count": src["chunk_count"],
                        "last_indexed": src["last_indexed"],
                        "last_checked": last_check_times.get(name),
                        "last_error": st["last_error"] if st else None,
                        "last_error_at": st["last_error_at"] if st else None,
                        "consecutive_failures": st["consecutive_failures"] if st else 0,
                        "repo_url": repo.github_url if repo else None,
                        "branch": repo.branch if repo else None,
                    }
                )

            search = kb.search_health()
            overall = _overall_status(chroma_ok, per_source_labels, search)

            return JSONResponse(
                {
                    "status": overall,
                    "total_sources": len(summary),
                    "total_chunks": sum(s.get("chunk_count", 0) for s in summary),
                    "poll_interval_seconds": poll_interval,
                    "sources": sources_out,
                    "chroma_alive": chroma_ok,
                    "chroma_error": chroma_error,
                    "last_ingestion": _get_supervisor().last_ingestion,
                    "last_ingestion_failure": _get_supervisor().last_failure,
                    "last_stats": _get_supervisor().last_stats,
                    "ingestion_running": _get_supervisor().ingestion_running,
                    "current_progress": _get_supervisor().current_progress,
                    "chat_model_valid": _chat_model_valid,
                    "chat_model_error": _chat_model_error,
                    "chat_available": _chat_available(),
                    "search": search,
                }
            )
        except Exception:
            logger.exception("Health check failed.")
            return JSONResponse({"status": "error"}, status_code=503)

    # ---- Session endpoint -----------------------------------------------

    @server.custom_route("/api/session", methods=["GET"])
    async def session(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        """The caller's scope as ``AccessMiddleware`` decided it: ``private`` or ``public``.

        The webapp reads it to hide write controls and show the demo banner.
        """
        return JSONResponse({"scope": access_from_request(request).scope.name})

    # ---- Rescan endpoint ------------------------------------------------

    @server.custom_route("/rescan", methods=["POST"])
    async def rescan(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        """Trigger an out-of-band ingestion cycle via the supervisor.

        Optional query params: ``?source=name&force=true``.

        Concurrency is owned by the supervisor — only one cycle runs at a
        time, and it does not matter whether the cycle was triggered by
        the scheduler or by this endpoint. A second /rescan during an
        in-flight cycle returns 409. A public scope gets 403.
        """
        if not access_from_request(request).scope.can_write:
            return _refuse_public("Rescanning sources")
        try:
            source = request.query_params.get("source", "")
            force = request.query_params.get("force", "").lower() == "true"
            sources = [source] if source else None
            result = _start_background_cycle(_get_supervisor(), sources, force, "rescan")
            if result["status"] == "already_running":
                return JSONResponse(result, status_code=409)
            return JSONResponse(result)
        except Exception:
            logger.exception("Rescan failed to start.")
            return JSONResponse({"status": "error"}, status_code=500)

    # ---- REST API for Web UI -------------------------------------------

    @server.custom_route("/api/tree", methods=["GET"])
    async def api_tree(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        """Return document tree: sources → categories → documents (the scope's sources)."""
        try:
            kb = _get_kb()
            allowed = access_from_request(request).scope.allowed_sources
            tree = await asyncio.to_thread(kb.get_document_tree, allowed_sources=allowed)
            return _json(tree)
        except Exception:
            logger.exception("API tree failed.")
            return _json({"error": "Internal error"}, 500)

    @server.custom_route("/api/sources/tree", methods=["GET"])
    async def api_sources_tree(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        """Return per-source file lists for every configured source the scope may see.

        The webapp builds the nested folder tree client-side by splitting
        each ``file_path`` on ``/``. One network round-trip serves the
        whole sidebar.
        """
        try:
            kb = _get_kb()
            scope = access_from_request(request).scope
            # Iterate configured sources rather than only those with rows in
            # the KB so newly-configured but not-yet-indexed sources still
            # appear in the webapp sidebar.
            payload = await asyncio.to_thread(
                lambda: [
                    {
                        "source": src.name,
                        "files": kb.get_source_files(
                            src.name, allowed_sources=scope.allowed_sources
                        ),
                    }
                    for src in _visible_sources(scope)
                ]
            )
            return _json({"sources": payload})
        except Exception:
            logger.exception("API sources tree (bulk) failed.")
            return _json({"error": "Internal error"}, 500)

    @server.custom_route("/api/sources/{name}/tree", methods=["GET"])
    async def api_source_tree(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        """Return parent-doc file list for one source.

        404 if the source is not configured or the scope may not see it (the
        same body for both). An empty file list (configured source with
        nothing indexed yet) returns 200 with ``"files": []``.
        """
        try:
            kb = _get_kb()
            scope = access_from_request(request).scope
            raw_name: str = str(request.path_params["name"])  # pyright: ignore[reportAny]
            name = unquote(raw_name)
            if name not in {src.name for src in _visible_sources(scope)}:
                return _json({"error": "Source not found"}, 404)
            files = await asyncio.to_thread(
                kb.get_source_files, name, allowed_sources=scope.allowed_sources
            )
            return _json({"source": name, "files": files})
        except Exception:
            logger.exception("API source tree failed.")
            return _json({"error": "Internal error"}, 500)

    @server.custom_route("/api/documents/{doc_id:path}", methods=["GET"])
    async def api_get_document(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        """Return a single document by ID (URL-encoded); 404 outside the scope."""
        try:
            kb = _get_kb()
            allowed = access_from_request(request).scope.allowed_sources
            raw_doc_id: str = str(request.path_params["doc_id"])  # pyright: ignore[reportAny]
            doc_id = unquote(raw_doc_id)
            doc = kb.get_document(doc_id, allowed_sources=allowed)
            if doc is None:
                return _json({"error": "Not found"}, 404)
            return _json(doc)
        except Exception:
            logger.exception("API get_document failed.")
            return _json({"error": "Internal error"}, 500)

    @server.custom_route("/api/files/{doc_id:path}", methods=["GET"])
    async def api_get_file(request: Request) -> JSONResponse | FileResponse:  # pyright: ignore[reportUnusedFunction]
        """Serve a raw file from disk by doc_id (e.g. for PDFs); 404 outside the scope."""
        try:
            kb = _get_kb()
            scope = access_from_request(request).scope
            raw_file_doc_id: str = str(request.path_params["doc_id"])  # pyright: ignore[reportAny]
            doc_id = unquote(raw_file_doc_id)
            doc = kb.get_document(doc_id, allowed_sources=scope.allowed_sources)
            if doc is None:
                return _json({"error": "Not found"}, 404)

            source_name = str(doc["source"])
            file_path = str(doc["file_path"])

            # Find the matching source config to resolve the repo root.
            repo_source = None
            for src in _visible_sources(scope):
                if src.name == source_name:
                    repo_source = src
                    break
            if repo_source is None:
                return _json({"error": "Not found"}, 404)

            # Resolve the absolute path on disk.
            if repo_source.is_remote:
                repo_root = Path(config.data_dir) / "clones" / source_name
            else:
                repo_root = Path(repo_source.path)

            absolute_path = repo_root / file_path

            # Security: ensure the resolved path is within the repo root.
            try:
                _ = absolute_path.resolve().relative_to(repo_root.resolve())
            except ValueError:
                return _json({"error": "Invalid path"}, 400)

            if not absolute_path.is_file():
                return _json({"error": "File not found on disk"}, 404)

            media_type = mimetypes.guess_type(str(absolute_path))[0] or "application/octet-stream"
            return FileResponse(
                str(absolute_path),
                media_type=media_type,
                filename=absolute_path.name,
                content_disposition_type="inline",
            )
        except Exception:
            logger.exception("API get_file failed.")
            return _json({"error": "Internal error"}, 500)

    @server.custom_route("/api/search", methods=["GET"])
    async def api_search(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        """Search documents (contract C1).

        Query params: ``q`` (required), ``source``, ``limit`` (default 20,
        clamped to 1..100 and to the rerank candidates, since no search returns
        more parents than it reranks chunks; a non-integer is a 400), and the types to leave
        out, as ``exclude_types`` (comma-separated) and/or repeated
        ``exclude_type``. Both forms are merged, trimmed and de-duplicated;
        type names are exact and case-sensitive. Each row is
        ``doc_id, source, file_path, title, created_at, modified_at, score,
        snippet, type``. Only the scope's sources are searched, inside both L1
        legs; a ``source`` outside the scope gives no rows, like an unknown one.
        A public search queues at the public search gate; when that is full it
        gets 429 at once.

        A watcher task polls whether the client is still connected while the search
        runs. A search whose client has gone stops at its next check (after the
        gate admits it, before the query embedding, on getting ``INFERENCE_SLOT``,
        before the rerank), runs no more model work, logs ``search_abandoned`` and
        answers 499.
        """
        try:
            kb = _get_kb()
            scope = access_from_request(request).scope
            allowed = scope.allowed_sources
            params = request.query_params
            query = params.get("q", "")
            if not query:
                return _json({"error": "Missing 'q' parameter"}, 400)
            source = params.get("source", "") or None
            raw_limit = params.get("limit", "20")
            try:
                limit = max(1, min(int(raw_limit), 100, kb.rerank_candidates))
            except ValueError:
                return _json({"error": f"'limit' must be an integer, got {raw_limit!r}"}, 400)
            exclude_types = _parse_exclude_types(
                params.getlist("exclude_types"), params.getlist("exclude_type")
            )

            gone = threading.Event()

            def _search() -> SearchOutcome[dict[str, Scalar]]:
                with _search_slot(scope):
                    if gone.is_set():
                        return SearchOutcome([], SearchTimings(), abandoned="gate")
                    return kb.search_documents_detailed(
                        query,
                        n_results=limit,
                        source_filter=source,
                        exclude_types=exclude_types,
                        allowed_sources=allowed,
                        abandoned=gone,
                    )

            t0 = time.monotonic()
            watcher = asyncio.create_task(_flag_when_disconnected(request, gone))
            try:
                outcome = await asyncio.to_thread(_search)
            except SearchBusy as exc:
                logger.warning(
                    "Public search refused: the gate is full.",
                    extra={"event": "public_search_busy", "where": "api_search"},
                )
                return _json({"error": str(exc)}, 429, headers={"Retry-After": "5"})
            finally:
                watcher.cancel()
                _ = await asyncio.wait({watcher})
            duration_ms = int((time.monotonic() - t0) * 1000)
            if outcome.abandoned is not None:
                logger.info(
                    "api_search abandoned query=%r stage=%s duration_ms=%d",
                    query,
                    outcome.abandoned,
                    duration_ms,
                    extra={
                        "event": "search_abandoned",
                        "stage": outcome.abandoned,
                        "where": "api_search",
                        "duration_ms": duration_ms,
                        "slot_wait_ms": outcome.timings.slot_wait_ms,
                    },
                )
                return _json([], _CLIENT_GONE_STATUS)
            logger.info(
                "api_search query=%r results=%d duration_ms=%d",
                query,
                len(outcome.results),
                duration_ms,
                extra=tools.search_log_extra(
                    "api_search", outcome, duration_ms, "api", _ingestion_running()
                ),
            )
            headers = (
                {"X-Search-Degraded": ",".join(outcome.degraded)} if outcome.degraded else None
            )
            return _json(outcome.results, headers=headers)
        except Exception:
            logger.exception("API search failed.")
            return _json({"error": "Internal error"}, 500)

    @server.custom_route("/api/chat", methods=["POST"])
    async def api_chat(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        """Agentic chat endpoint with tool use and prompt caching.

        Body: {message, doc_id?, page_context?, history?, conversation_id?}
        """

        if not _chat_model_valid:
            logger.warning(
                "Chat request rejected: chat_model_valid=False (%s).",
                _chat_model_error,
                extra={"event": "chat_rejected_misconfigured", "error": _chat_model_error},
            )
            return _json(
                {"error": f"Chat is misconfigured: {_chat_model_error or 'invalid model'}"},
                503,
            )

        try:
            req = await _prepare_chat_request(request)
            if isinstance(req, JSONResponse):
                return req

            t0 = time.monotonic()
            logger.info(
                "Chat request: message=%r conversation=%s model=%s history=%d",
                req.user_message[:80],
                req.conversation_id or "(new)",
                req.model,
                len(req.history),
                extra={
                    "event": "chat_request",
                    "conversation_id": req.conversation_id,
                    "model": req.model,
                    "history_len": len(req.history),
                },
            )

            kb = _get_kb()
            response = await asyncio.to_thread(
                req.client.messages.create, **req.model_call_kwargs()
            )
            _log_token_usage(response, iteration=0)

            # Agentic loop: keep going while the model wants to use tools
            iterations = 0
            tool_call_count = 0
            while response.stop_reason == "tool_use" and iterations < req.max_tool_iterations:
                iterations += 1
                req.messages.append({"role": "assistant", "content": response.content})  # type: ignore[arg-type]

                tool_results: list[dict[str, Any]] = []  # pyright: ignore[reportExplicitAny]
                for block in response.content:
                    if isinstance(block, ToolUseBlock):
                        tool_input = block.input if isinstance(block.input, dict) else {}
                        tool_t0 = time.monotonic()
                        result_text = await asyncio.to_thread(
                            _execute_chat_tool,
                            kb,
                            block.name,
                            tool_input,
                            request_exclude_types=req.exclude_types,
                            scope=req.scope,
                        )
                        tool_duration_ms = int((time.monotonic() - tool_t0) * 1000)
                        tool_call_count += 1
                        logger.info(
                            "Chat tool call: %s(%r) -> %d chars (%dms)",
                            block.name,
                            tool_input,
                            len(result_text),
                            tool_duration_ms,
                            extra={
                                "event": "chat_tool_call",
                                "tool": block.name,
                                "duration_ms": tool_duration_ms,
                                "result_len": len(result_text),
                            },
                        )
                        tool_results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": block.id,
                                "content": result_text,
                            }
                        )

                if not tool_results:
                    break

                req.messages.append({"role": "user", "content": tool_results})  # type: ignore[arg-type]
                _compact_old_tool_results(req.messages)

                at_cap = iterations >= req.max_tool_iterations
                if at_cap:
                    req.log_round_cap(iterations, stream=False)
                    req.ask_for_answer()
                response = await asyncio.to_thread(
                    req.client.messages.create, **req.model_call_kwargs(final=at_cap)
                )
                _log_token_usage(response, iteration=iterations)

            # Extract final text response
            reply = "\n".join(
                block.text for block in response.content if isinstance(block, TextBlock)
            )

            # Persist the conversation (never in public scope: conversation_id stays None)
            if req.scope.persist_chat:
                req.conversation_id = await _persist_conversation(req, reply)

            duration_ms = int((time.monotonic() - t0) * 1000)
            logger.info(
                "Chat complete: conversation=%s iterations=%d tools=%d reply_len=%d duration=%dms",
                req.conversation_id,
                iterations,
                tool_call_count,
                len(reply),
                duration_ms,
                extra={
                    "event": "chat_complete",
                    "conversation_id": req.conversation_id,
                    "iterations": iterations,
                    "tool_call_count": tool_call_count,
                    "reply_len": len(reply),
                    "stop_reason": response.stop_reason,
                    "duration_ms": duration_ms,
                },
            )

            return _json({"reply": reply, "conversation_id": req.conversation_id})

        except anthropic.RateLimitError:
            logger.warning("Anthropic rate limit hit in chat.", extra={"event": "chat_rate_limit"})
            return _json(
                {"error": "Rate limit reached — please wait a moment and try again."}, 429
            )
        except (anthropic.NotFoundError, anthropic.BadRequestError) as exc:
            logger.exception("Anthropic config error in chat.")
            return _json({"error": f"AI service config error: {exc.message}"}, 500)
        except (anthropic.APIConnectionError, anthropic.InternalServerError) as exc:
            logger.exception("Anthropic upstream unreachable in chat.")
            return _json({"error": f"AI service unreachable: {exc.message}"}, 502)
        except anthropic.APIError as exc:
            logger.exception("Anthropic API error in chat.")
            return _json({"error": f"AI service error: {exc.message}"}, 500)
        except Exception:
            logger.exception("API chat failed.")
            return _json({"error": "Internal error"}, 500)

    # ---- Streaming Chat (SSE) --------------------------------------------

    @server.custom_route("/api/chat/stream", methods=["POST"])
    async def api_chat_stream(request: Request) -> JSONResponse | EventSourceResponse:  # pyright: ignore[reportUnusedFunction]
        """Streaming chat endpoint using Server-Sent Events.

        Sends tool-use progress events during the agentic loop, then the
        final reply. Same request body as /api/chat.
        """

        if not _chat_model_valid:
            logger.warning(
                "Chat stream request rejected: chat_model_valid=False (%s).",
                _chat_model_error,
                extra={"event": "chat_rejected_misconfigured", "error": _chat_model_error},
            )
            return _json(
                {"error": f"Chat is misconfigured: {_chat_model_error or 'invalid model'}"},
                503,
            )

        req = await _prepare_chat_request(request)
        if isinstance(req, JSONResponse):
            return req

        t0 = time.monotonic()
        logger.info(
            "Chat stream request: message=%r conversation=%s model=%s history=%d",
            req.user_message[:80],
            req.conversation_id or "(new)",
            req.model,
            len(req.history),
            extra={
                "event": "chat_stream_request",
                "conversation_id": req.conversation_id,
                "model": req.model,
                "history_len": len(req.history),
            },
        )

        kb = _get_kb()

        async def event_generator():
            call_index = 0
            try:
                yield ServerSentEvent(
                    data=json.dumps({"status": "thinking"}),
                    event="status",
                )

                response = await asyncio.to_thread(
                    req.client.messages.create, **req.model_call_kwargs()
                )
                _log_token_usage(response, iteration=0)

                iterations = 0
                while response.stop_reason == "tool_use" and iterations < req.max_tool_iterations:
                    iterations += 1
                    req.messages.append({"role": "assistant", "content": response.content})  # type: ignore[arg-type]

                    tool_results: list[dict[str, Any]] = []  # pyright: ignore[reportExplicitAny]
                    for block in response.content:
                        if isinstance(block, ToolUseBlock):
                            tool_input = block.input if isinstance(block.input, dict) else {}

                            yield ServerSentEvent(
                                data=json.dumps(
                                    {"index": call_index, "tool": block.name, "input": tool_input}
                                ),
                                event="tool_call",
                            )

                            tool_t0 = time.monotonic()
                            result_text = await asyncio.to_thread(
                                _execute_chat_tool,
                                kb,
                                block.name,
                                tool_input,
                                req.exclude_types,
                                scope=req.scope,
                            )
                            tool_duration_ms = int((time.monotonic() - tool_t0) * 1000)
                            logger.info(
                                "Chat tool call: %s(%r) -> %d chars (%dms)",
                                block.name,
                                tool_input,
                                len(result_text),
                                tool_duration_ms,
                                extra={
                                    "event": "chat_tool_call",
                                    "tool": block.name,
                                    "duration_ms": tool_duration_ms,
                                    "result_len": len(result_text),
                                },
                            )
                            summary = _tool_result_summary(block.name, result_text)

                            yield ServerSentEvent(
                                data=json.dumps(
                                    {"index": call_index, "tool": block.name, "summary": summary}
                                ),
                                event="tool_result",
                            )
                            call_index += 1

                            tool_results.append(
                                {
                                    "type": "tool_result",
                                    "tool_use_id": block.id,
                                    "content": result_text,
                                }
                            )

                    if not tool_results:
                        break

                    req.messages.append({"role": "user", "content": tool_results})  # type: ignore[arg-type]
                    _compact_old_tool_results(req.messages)

                    yield ServerSentEvent(
                        data=json.dumps({"status": "thinking", "iteration": iterations}),
                        event="status",
                    )

                    at_cap = iterations >= req.max_tool_iterations
                    if at_cap:
                        req.log_round_cap(iterations, stream=True)
                        req.ask_for_answer()
                    response = await asyncio.to_thread(
                        req.client.messages.create, **req.model_call_kwargs(final=at_cap)
                    )
                    _log_token_usage(response, iteration=iterations)

                # Extract final reply
                reply = "\n".join(
                    block.text for block in response.content if isinstance(block, TextBlock)
                )

                # Persist the conversation (never in public scope: conversation_id stays None)
                if req.scope.persist_chat:
                    req.conversation_id = await _persist_conversation(req, reply)

                duration_ms = int((time.monotonic() - t0) * 1000)
                logger.info(
                    "Chat stream complete: conversation=%s iterations=%d tools=%d reply_len=%d duration=%dms",
                    req.conversation_id,
                    iterations,
                    call_index,
                    len(reply),
                    duration_ms,
                    extra={
                        "event": "chat_stream_complete",
                        "conversation_id": req.conversation_id,
                        "iterations": iterations,
                        "tool_call_count": call_index,
                        "reply_len": len(reply),
                        "stop_reason": response.stop_reason,
                        "duration_ms": duration_ms,
                    },
                )

                yield ServerSentEvent(
                    data=json.dumps({"reply": reply, "conversation_id": req.conversation_id}),
                    event="reply",
                )

            except anthropic.RateLimitError:
                logger.warning(
                    "Anthropic rate limit hit in chat stream.", extra={"event": "chat_rate_limit"}
                )
                yield ServerSentEvent(
                    data=json.dumps(
                        {"error": "Rate limit reached — please wait a moment and try again."}
                    ),
                    event="error",
                )
            except (anthropic.NotFoundError, anthropic.BadRequestError) as exc:
                logger.exception("Anthropic config error in chat stream.")
                yield ServerSentEvent(
                    data=json.dumps({"error": f"AI service config error: {exc.message}"}),
                    event="error",
                )
            except (anthropic.APIConnectionError, anthropic.InternalServerError) as exc:
                logger.exception("Anthropic upstream unreachable in chat stream.")
                yield ServerSentEvent(
                    data=json.dumps({"error": f"AI service unreachable: {exc.message}"}),
                    event="error",
                )
            except anthropic.APIError as exc:
                logger.exception("Anthropic API error in chat stream.")
                yield ServerSentEvent(
                    data=json.dumps({"error": f"AI service error: {exc.message}"}),
                    event="error",
                )
            except Exception:
                logger.exception("Chat stream failed.")
                yield ServerSentEvent(
                    data=json.dumps({"error": "Internal error"}),
                    event="error",
                )

        return EventSourceResponse(
            content=event_generator(),
            ping=15,
        )

    # ---- Conversation API ------------------------------------------------
    #
    # Stored conversations are the owner's: a public scope can neither list,
    # read nor delete them (403 with the public-demo message).

    @server.custom_route("/api/conversations", methods=["GET"])
    async def api_list_conversations(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        """List saved conversations, most recent first."""
        if not access_from_request(request).scope.is_private:
            return _refuse_public("Viewing saved conversations")
        try:
            conversations = _get_conversations()
            return _json(conversations.list_all())
        except Exception:
            logger.exception("API list conversations failed.")
            return _json({"error": "Internal error"}, 500)

    @server.custom_route("/api/conversations/{conv_id}", methods=["GET", "DELETE"])
    async def api_conversation(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        """Get or delete a conversation."""
        if not access_from_request(request).scope.is_private:
            if request.method == "DELETE":
                return _refuse_public("Deleting a conversation")
            return _refuse_public("Viewing saved conversations")
        try:
            conversations = _get_conversations()
            raw_conv_id: str = str(request.path_params["conv_id"])  # pyright: ignore[reportAny]
            conv_id = unquote(raw_conv_id)

            if request.method == "DELETE":
                if conversations.delete(conv_id):
                    return _json({"deleted": True})
                return _json({"error": "Not found"}, 404)

            conv = conversations.get(conv_id)
            if conv is None:
                return _json({"error": "Not found"}, 404)
            return _json(conv)
        except Exception:
            logger.exception("API conversation failed.")
            return _json({"error": "Internal error"}, 500)

    # ---- Bookmarks API --------------------------------------------------
    #
    # Bookmarks are the owner's: every bookmark route, read or write, refuses a
    # public scope (403 with the public-demo message).

    @server.custom_route("/api/bookmarks", methods=["GET"])
    async def api_list_bookmarks(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        """List bookmarked documents, enriched with doc metadata."""
        scope = access_from_request(request).scope
        if not scope.is_private:
            return _refuse_public("Viewing bookmarks")
        try:
            bookmarks_store = _get_bookmarks()
            kb = _get_kb()
            user_id = request.query_params.get("user_id", "default")
            bookmarks = bookmarks_store.list_all(user_id)

            enriched: list[dict[str, Scalar]] = []
            for bm in bookmarks:
                doc = kb.get_document(bm["doc_id"], allowed_sources=scope.allowed_sources)
                enriched.append(
                    {
                        "doc_id": bm["doc_id"],
                        "user_id": bm["user_id"],
                        "bookmarked_at": bm["created_at"],
                        "title": doc.get("title") if doc else None,
                        "source": doc.get("source") if doc else None,
                        "file_path": doc.get("file_path") if doc else None,
                        "created_at": doc.get("created_at") if doc else None,
                        "modified_at": doc.get("modified_at") if doc else None,
                        "size_bytes": doc.get("size_bytes") if doc else None,
                        "type": doc.get("type") if doc else None,
                    }
                )
            return _json(enriched)
        except Exception:
            logger.exception("API list bookmarks failed.")
            return _json({"error": "Internal error"}, 500)

    @server.custom_route("/api/bookmarks", methods=["POST"])
    async def api_add_bookmark(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        """Add a bookmark. Body: {doc_id, user_id?}"""
        if not access_from_request(request).scope.can_write:
            return _refuse_public("Bookmarking a document")
        try:
            bookmarks_store = _get_bookmarks()
            body: dict[str, Any] = await request.json()  # pyright: ignore[reportExplicitAny, reportAny]
            doc_id: str = body.get("doc_id", "")  # pyright: ignore[reportAny]
            if not doc_id:
                return _json({"error": "Missing 'doc_id'"}, 400)
            user_id: str = body.get("user_id", "default")  # pyright: ignore[reportAny]
            bookmark = bookmarks_store.add(doc_id, user_id)
            return _json(bookmark, 201)
        except Exception:
            logger.exception("API add bookmark failed.")
            return _json({"error": "Internal error"}, 500)

    @server.custom_route("/api/bookmarks/check", methods=["POST"])
    async def api_check_bookmarks(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        """Bulk-check bookmark status. Body: {doc_ids: [...], user_id?}"""
        if not access_from_request(request).scope.is_private:
            return _refuse_public("Viewing bookmarks")
        try:
            bookmarks_store = _get_bookmarks()
            body: dict[str, Any] = await request.json()  # pyright: ignore[reportExplicitAny, reportAny]
            doc_ids: list[str] = body.get("doc_ids", [])  # pyright: ignore[reportAny]
            user_id: str = body.get("user_id", "default")  # pyright: ignore[reportAny]
            result = bookmarks_store.bulk_check(doc_ids, user_id)
            return _json(result)
        except Exception:
            logger.exception("API check bookmarks failed.")
            return _json({"error": "Internal error"}, 500)

    @server.custom_route("/api/bookmarks/{doc_id:path}", methods=["DELETE"])
    async def api_remove_bookmark(request: Request) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        """Remove a bookmark by doc_id."""
        if not access_from_request(request).scope.can_write:
            return _refuse_public("Removing a bookmark")
        try:
            bookmarks_store = _get_bookmarks()
            raw_doc_id: str = str(request.path_params["doc_id"])  # pyright: ignore[reportAny]
            doc_id = unquote(raw_doc_id)
            user_id = request.query_params.get("user_id", "default")
            if bookmarks_store.remove(doc_id, user_id):
                return _json({"deleted": True})
            return _json({"error": "Not found"}, 404)
        except Exception:
            logger.exception("API remove bookmark failed.")
            return _json({"error": "Internal error"}, 500)

    # ---- Tools ----------------------------------------------------------
    #
    # Each tool is an async shell that hands its sync ``_<tool>_body`` to _run_tool,
    # which runs it on a worker thread and logs an mcp_tool_call event. The
    # shells carry the signatures and docstrings MCPServer publishes to
    # clients; the bodies do the blocking work.
    #
    # Each shell reads the request's scope (current_scope(), set by
    # AccessMiddleware; it raises outside a request) and passes it to its body:
    # the read tools see only the scope's sources, and ingestion_status, reindex
    # and get_bookmarks refuse a public scope with NotInPublicScope, which
    # _run_tool turns into an MCP error result.

    def _search_docs_body(
        scope: Scope, query: str, num_results: int, source: str, exclude_types: str
    ) -> str:
        try:
            with _search_slot(scope):
                return tools.run_search_docs(
                    _get_kb(),
                    MCP_CAPS,
                    query,
                    num_results=num_results,
                    source=source or None,
                    exclude_types=exclude_types,
                    allowed_sources=scope.allowed_sources,
                    ingestion_running=_ingestion_running(),
                )
        except SearchBusy as exc:
            logger.warning(
                "Public search refused: the gate is full.",
                extra={"event": "public_search_busy", "where": "mcp"},
            )
            raise tools.ToolError(str(exc)) from exc

    @server.tool(**_read_tool("Search documentation"))
    async def search_docs(  # pyright: ignore[reportUnusedFunction]
        query: str,
        num_results: int = 10,
        source: str = "",
        exclude_types: str = "",
    ) -> str:
        """Semantic search across all indexed documentation from John's home
        server infrastructure and software projects.

        Use this to find documentation relevant to a natural language question,
        e.g. "how does service X communicate with service Y", "what ports
        are used on the foo VM", or "how is Prometheus configured".

        Covers: project docs, dev journals, learning notes, engineering team
        reports, runbooks, and architecture decision records.

        Args:
            query: Natural language search query.
            num_results: Maximum number of results to return (default 10,
                at most 50, and never more than the chunks reranked per
                search: 40 by default).
            source: Optional source name to filter results to a specific
                repository. Use list_sources to see available source names.
            exclude_types: Comma-separated document types to exclude (e.g.
                "not-docs" or "journal,not-docs"). Known types:
                documentation, journal, prompt, not-docs.
        """
        return await _run_tool(
            "search_docs",
            _search_docs_body,
            current_scope(),
            query,
            num_results,
            source,
            exclude_types,
        )

    def _query_docs_body(
        scope: Scope,
        source: str,
        file_path_contains: str,
        title_contains: str,
        created_after: str,
        created_before: str,
        limit: int,
        exclude_types: str,
        modified_after: str,
        modified_before: str,
        order_by: str,
    ) -> str:
        return tools.run_query_docs(
            _get_kb(),
            MCP_CAPS,
            allowed_sources=scope.allowed_sources,
            source=source,
            file_path_contains=file_path_contains,
            title_contains=title_contains,
            created_after=created_after,
            created_before=created_before,
            limit=limit,
            exclude_types=exclude_types,
            modified_after=modified_after,
            modified_before=modified_before,
            order_by=order_by,
        )

    @server.tool(**_read_tool("Query document metadata"))
    async def query_docs(  # pyright: ignore[reportUnusedFunction]
        source: str = "",
        file_path_contains: str = "",
        title_contains: str = "",
        created_after: str = "",
        created_before: str = "",
        limit: int = 20,
        exclude_types: str = "",
        modified_after: str = "",
        modified_before: str = "",
        order_by: str = "indexed",
    ) -> str:
        """Structured query for document metadata across indexed sources.

        Use this to answer questions like "when was documentation about X created",
        "list all docs in source Y", or "what files were added after date Z".

        Args:
            source: Filter by source name. Use list_sources to see available names.
            file_path_contains: Filter by substring in file path.
            title_contains: Filter by substring in title.
            created_after: ISO 8601 date, e.g. "2024-01-01". Dates are
                stored and compared in UTC: a bound with an offset (such as
                "+02:00" or "Z") is converted, and a bare date or naive time
                is read as UTC. A bare date includes its day in *_after and
                excludes it in *_before.
            created_before: ISO 8601 date.
            limit: Max results (default 20).
            exclude_types: Comma-separated document types to exclude (e.g.
                "not-docs"). Known types: documentation, journal, prompt,
                not-docs.
            modified_after: ISO date. modified_at is the file's mtime in the
                server's clone: when it last changed there.
            modified_before: ISO date. Anything that is not ISO 8601 (such
                as "yesterday") is an error.
            order_by: "indexed" (default), "modified" or "created" (newest
                first), or "path" (A-Z). Any other value is an error.
        """
        return await _run_tool(
            "query_docs",
            _query_docs_body,
            current_scope(),
            source,
            file_path_contains,
            title_contains,
            created_after,
            created_before,
            limit,
            exclude_types,
            modified_after,
            modified_before,
            order_by,
        )

    def _get_document_body(scope: Scope, doc_id: str, offset: int, max_chars: int) -> str:
        return tools.run_get_document(
            _get_kb(),
            MCP_CAPS,
            doc_id,
            offset=offset,
            max_chars=max_chars,
            allowed_sources=scope.allowed_sources,
        )

    @server.tool(**_read_tool("Get a document"))
    async def get_document(  # pyright: ignore[reportUnusedFunction]
        doc_id: str,
        offset: int = 0,
        max_chars: int = MCP_CAPS.doc_default_chars,
    ) -> str:
        """Retrieve a document by its ID, one page of text at a time.

        Document IDs have the format "source_name:relative/path" for parent
        documents, or "source_name:relative/path#chunkN" for chunks; search
        results give both. Returns JSON: the document's metadata plus
        ``total_chars``, ``offset``, ``returned_chars``, ``next_offset`` and
        ``content``. When ``next_offset`` is not null, call again with
        ``offset=next_offset`` for the next page. An unknown ID is an error.

        Args:
            doc_id: The document ID to retrieve.
            offset: Character offset to start from (default 0).
            max_chars: Characters per page (default 20000, at most 100000).
        """
        return await _run_tool(
            "get_document", _get_document_body, current_scope(), doc_id, offset, max_chars
        )

    def _list_sources_body(scope: Scope) -> str:
        return tools.run_list_sources(_get_kb(), MCP_CAPS, allowed_sources=scope.allowed_sources)

    @server.tool(**_read_tool("List sources"))
    async def list_sources() -> str:  # pyright: ignore[reportUnusedFunction]
        """List the documentation sources you can search and their indexing status.

        Returns source names, file counts, chunk counts, and last indexed time.
        """
        return await _run_tool("list_sources", _list_sources_body, current_scope())

    def _ingestion_status_body(scope: Scope) -> str:
        _require_private(scope, "Ingestion status")
        summary = _get_kb().get_sources_summary(allowed_sources=None)
        supervisor = _get_supervisor()
        configured = [s.name for s in config.sources]

        indexed_names = {s["source"] for s in summary}
        missing = [n for n in configured if n not in indexed_names]

        result = {
            "configured_sources": configured,
            "indexed_sources": summary,
            "total_files": sum(s.get("file_count", 0) for s in summary),
            "total_chunks": sum(s.get("chunk_count", 0) for s in summary),
            "missing_sources": missing,
            "fully_indexed": len(missing) == 0
            and all(s.get("file_count", 0) > 0 for s in summary),
            "ingestion_running": supervisor.ingestion_running,
            "last_ingestion": supervisor.last_ingestion,
            "last_ingestion_failure": supervisor.last_failure,
            "current_progress": supervisor.current_progress,
        }
        return json.dumps(result, indent=2, default=str)

    @server.tool(**_read_tool("Ingestion status"))
    async def ingestion_status() -> str:  # pyright: ignore[reportUnusedFunction]
        """Get detailed indexing status for all documentation sources.

        Returns per-source stats including file counts, chunk counts,
        last indexed time, and configured source names. Use this to
        answer questions about whether sources are fully indexed.

        Also reports the ingestion cycle: whether one is running now
        (``ingestion_running``, with ``current_progress``), and the last
        success (``last_ingestion``) and failure
        (``last_ingestion_failure``). Poll this after ``reindex``.
        """
        return await _run_tool("ingestion_status", _ingestion_status_body, current_scope())

    def _reindex_body(scope: Scope, source: str, force: bool) -> str:
        # Refused before the name check, so a public caller learns no source names.
        _require_private(scope, "Re-indexing")
        configured = [s.name for s in config.sources]
        if source and source not in configured:
            raise tools.ToolError(
                f"Unknown source {source!r}. Configured sources: "
                + (", ".join(configured) or "none")
                + "."
            )
        # Route through the supervisor so the cycle runs in the worker
        # subprocess. Calling Ingester.run_once() directly here would load
        # the ONNX embedding model into the server's RSS, defeating the
        # subprocess isolation that protects the request loop.
        result = _start_background_cycle(
            _get_supervisor(), [source] if source else None, force, "reindex"
        )
        return json.dumps(result, indent=2)

    @server.tool(**_reindex_tool("Re-index sources"))
    async def reindex(source: str = "", force: bool = False) -> str:  # pyright: ignore[reportUnusedFunction]
        """Start a re-index of documentation sources in the background.

        Returns at once with ``{"status": "started", ...}``, or
        ``{"status": "already_running"}`` when a cycle is in flight. A cycle
        takes minutes; poll ingestion_status for progress and the outcome.

        Args:
            source: Optional source name to re-index only that source.
                If empty, re-indexes all sources. An unknown name is an
                error.
            force: Re-embed every file, even unchanged ones.
        """
        return await _run_tool("reindex", _reindex_body, current_scope(), source, force)

    def _get_bookmarks_body(scope: Scope, user_id: str) -> str:
        return tools.run_get_bookmarks(_get_kb(), MCP_CAPS, _get_bookmarks(), user_id, scope=scope)

    @server.tool(**_read_tool("Get bookmarks"))
    async def get_bookmarks(user_id: str = "default") -> str:  # pyright: ignore[reportUnusedFunction]
        """Get the user's bookmarked/starred/favourite documents.

        Returns document metadata for all bookmarked documents. Use this
        when the user mentions their bookmarks, starred docs, or favourites.

        Args:
            user_id: User ID (default: 'default').
        """
        return await _run_tool("get_bookmarks", _get_bookmarks_body, current_scope(), user_id)

    return server


def init_app(config: Config | None = None) -> MCPServer:
    """Initialize the application: KB, ingester, conversation store, and MCP server.

    Useful for testing — pass a custom Config to avoid touching real state.
    """
    global _kb, _ingester, _supervisor, _config, _conversations, _bookmarks
    global _public_chat_limiter

    if config is None:
        config = load_config()
    _config = config
    _public_chat_limiter = PublicChatLimiter(
        per_hour=config.public_chat_per_hour, per_day=config.public_chat_per_day
    )

    _kb = KnowledgeBase(
        config.data_dir,
        chroma_host=config.chroma_host,
        chroma_port=config.chroma_port,
        rerank_candidates=config.rerank_candidates,
        query_pad_tokens=config.query_pad_tokens,
        ort_threads=config.ort_threads,
    )
    configure_reranker(max_tokens=config.rerank_max_tokens, ort_threads=config.ort_threads)
    _invalidate_sources_summary_cache()

    # Stage 2: load doc-type classifier config and reclassify on startup only
    # when the config's content hash differs from the previous run. The KB
    # owns the hash bookkeeping in its ``meta`` table; missing config → all
    # docs fall through to the default 'documentation' type. Classification
    # and the hash both use the resolved path (None for a directory or a
    # missing file), so a directory left by a Docker bind mount cannot crash
    # startup (F10, F15).
    known_source_names = {s.name for s in config.sources}
    doc_types_config, doc_types_path = load_doc_types_config_and_path(
        known_source_names=known_source_names
    )
    _kb.backfill_types_if_needed(doc_types_config, doc_types_path)

    _ingester = Ingester(config, _kb, doc_types_config=doc_types_config)
    _supervisor = IngesterSupervisor(
        config,
        on_cycle_success=_on_ingestion_cycle_success,
    )
    _conversations = ConversationStore(config.data_dir)
    _bookmarks = BookmarkStore(config.data_dir)

    return create_mcp(config)


def build_app(mcp: MCPServer, config: Config | None = None) -> Starlette:
    """Return the ASGI app the server runs: ``/mcp`` and every custom route, on one port.

    This is the one place the HTTP app is built; :func:`run_server` serves it
    with uvicorn and the tests drive it with a ``TestClient``, so both see the
    same transport options. Wrap the returned app here to add HTTP middleware
    that must cover ``/mcp`` and the REST routes alike. Its lifespan runs the
    MCP session manager, so a wrapper must pass lifespan events through.

    ``stateless_http=True``: no MCP session state, each POST stands alone (no
    ``mcp-session-id``). Nothing here needs a session, and a stateful session's
    standalone SSE stream logged "Error in standalone SSE writer" on every
    client disconnect.

    ``host`` is the bind address. mcp turns on DNS-rebinding protection only
    for a loopback bind (``127.0.0.1``, ``localhost``, ``::1``), and then
    accepts only loopback ``Host`` headers. Production binds ``0.0.0.0``.

    *config* defaults to the one :func:`init_app` loaded.

    :class:`~docserver.access.AccessMiddleware` wraps every route, ``/mcp``
    included: it decides each request's identity and scope once and logs an
    ``access_decision``. It is added with ``add_middleware``, so the return
    value stays the Starlette app (``app.routes`` lists every route). Building
    the policy re-checks the access settings: ``log`` or ``enforce`` without a
    team domain and an AUD raises ``ValueError`` here too.
    """
    cfg = config if config is not None else _config
    if cfg is None:
        raise RuntimeError("build_app() needs a config: call init_app() first or pass one")
    policy = AccessPolicy.from_config(cfg)
    app = mcp.streamable_http_app(stateless_http=True, host=cfg.server_host)
    app.add_middleware(AccessMiddleware, policy=policy)
    return app


def _check_port(host: str, port: int) -> None:
    """Raise OSError if *host*:*port* cannot be bound.

    Opens and immediately closes a TCP socket to detect conflicts before
    uvicorn tries — giving us the chance to log a clear error message.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, port))
    finally:
        sock.close()


def run_server() -> None:
    """Start the ingestion scheduler and run the MCP server."""
    json_output = os.environ.get("DOCSERVER_LOG_FORMAT", "json") == "json"
    log_level = os.environ.get("DOCSERVER_LOG_LEVEL", "INFO")
    setup_logging(level=log_level, json_output=json_output)

    try:
        loaded_config = load_config()
    except ValueError as exc:
        # The message names the setting and how to fix it; a traceback adds nothing.
        logger.critical("Cannot start: %s", exc, extra={"event": "config_invalid"})
        sys.exit(1)
    mcp = init_app(loaded_config)
    assert _config is not None
    assert _ingester is not None
    assert _kb is not None
    cfg = _config
    ingester = _ingester
    kb = _kb

    # Log server configuration
    logger.info(
        "Starting documentation MCP server on %s:%d",
        cfg.server_host,
        cfg.server_port,
        extra={"event": "startup"},
    )
    logger.info(
        "Configured %d source(s): %s",
        len(cfg.sources),
        [s.name for s in cfg.sources],
        extra={"event": "startup"},
    )

    # Log LLM and embedding configuration
    chat_model = os.environ.get("DOCSERVER_CHAT_MODEL", CHAT_MODEL)
    has_api_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    logger.info(
        "Chat LLM: provider=anthropic, model=%s, api_key_set=%s",
        chat_model,
        has_api_key,
        extra={"event": "startup", "provider": "anthropic", "model": chat_model},
    )
    _probe_chat_models(chat_model, cfg.public_chat_model)
    logger.info(
        "Embedding model: sentence-transformers/all-mpnet-base-v2 (ONNX Runtime, local inference)",
        extra={"event": "startup"},
    )

    # Log non-secret environment variables
    env_vars = {
        "DOCSERVER_DATA_DIR": cfg.data_dir,
        "DOCSERVER_POLL_INTERVAL": str(cfg.poll_interval_seconds),
        "DOCSERVER_INGEST_ON_START": str(cfg.ingest_on_start),
        "DOCSERVER_HOST": cfg.server_host,
        "DOCSERVER_PORT": str(cfg.server_port),
        "DOCSERVER_LOG_FORMAT": os.environ.get("DOCSERVER_LOG_FORMAT", "json"),
        "DOCSERVER_LOG_LEVEL": os.environ.get("DOCSERVER_LOG_LEVEL", "INFO"),
        "DOCSERVER_MODEL_DIR": os.environ.get("DOCSERVER_MODEL_DIR", "(default)"),
        "DOCSERVER_CHAT_MODEL": chat_model,
        "DOCSERVER_PUBLIC_CHAT_MODEL": cfg.public_chat_model,
        "DOCSERVER_PUBLIC_CHAT_PER_HOUR": str(cfg.public_chat_per_hour),
        "DOCSERVER_PUBLIC_CHAT_PER_DAY": str(cfg.public_chat_per_day),
    }
    logger.info(
        "Environment: %s",
        env_vars,
        extra={"event": "startup", "env": env_vars},
    )

    # Pre-flight check: verify the port is available before starting background
    # work.  Without this, uvicorn silently fails to bind and the process looks
    # like it exits after indexing finishes (because ingester.stop(wait=True)
    # keeps the process alive until the current job completes).
    try:
        _check_port(cfg.server_host, cfg.server_port)
    except OSError as exc:
        logger.critical(
            "Cannot bind to %s:%d — %s. "
            "Is another instance already running? "
            "(Use DOCSERVER_PORT to choose a different port.)",
            cfg.server_host,
            cfg.server_port,
            exc,
            extra={"event": "port_unavailable"},
        )
        sys.exit(1)

    assert _supervisor is not None
    supervisor = _supervisor
    supervisor.start()

    app = build_app(mcp, cfg)
    try:
        # proxy_headers=False: the socket peer stays the real one. The access
        # check trusts a loopback peer, and with proxy headers on uvicorn would
        # take the client from X-Forwarded-For whenever the peer is listed in
        # FORWARDED_ALLOW_IPS.
        uvicorn.run(
            app,
            host=cfg.server_host,
            port=cfg.server_port,
            log_level="info",
            proxy_headers=False,
        )
    finally:
        supervisor.stop()
        ingester.stop()  # no-op if Ingester.start() was never called
        kb.close()
