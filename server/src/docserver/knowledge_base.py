"""Knowledge base layer combining SQLite (structured + BM25) and ChromaDB (dense vectors).

Search is a two-stage hybrid pipeline:

* **L1**: SQLite FTS5 BM25 over chunk content/title and ChromaDB cosine over chunk
  embeddings, fused with Reciprocal Rank Fusion (k=60). The top
  ``rerank_candidates`` chunks (default 40, ``DOCSERVER_RERANK_CANDIDATES``) pass
  to L2. ``search_detailed`` and ``search_documents_detailed`` take a keyword
  ``rerank_candidates`` that lowers it for one call: the chat agent passes
  ``DOCSERVER_CHAT_RERANK_CANDIDATES`` (ADR 0004, note of 2026-12-16).
* **L2**: cross-encoder rerank (see :mod:`docserver.reranker`).

``search_detailed`` and ``search_documents_detailed`` also return a
:class:`SearchTimings` (per-stage milliseconds, candidate counts, cold-start
flags) and the stages that failed and were skipped; ``search`` and
``search_documents`` are thin wrappers that return the results only.

**Abandoned searches.** ``search_documents_detailed`` takes an ``abandoned`` event,
which ``/api/search`` sets when its client disconnects. The search checks it before
the query embedding (stage ``embed``), on getting ``INFERENCE_SLOT`` for it
(``embed_slot``), before the rerank (``rerank``) and on getting the slot for it
(``rerank_slot``). Once it is set the search runs no more model work, returns no
results with :attr:`SearchOutcome.abandoned` naming the stage, and is not counted in
:meth:`KnowledgeBase.search_health`.

The legacy ``_keyword_search_title_path`` synthetic-score fallback was deleted —
FTS5 with a title-weighted BM25 query subsumes it without the score-scale hack.

**Source scope.** Every read method a request reaches takes ``allowed_sources`` as a
required keyword with no default (:data:`AllowedSources`): ``None`` reads every
source, a frozenset reads only those, and an empty frozenset reads nothing. The
filter is on the ``source`` column and the Chroma ``source`` metadata key, never on
the doc-ID prefix (a source name may contain ``:``), and in search it sits inside
both L1 legs, before fusion, so private chunks that rank high cannot crowd public
ones out of the candidate lists. Methods only ingestion calls (upserts, deletes,
content hashes, ``get_source_statuses``) stay unscoped.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar, TypedDict, cast

import chromadb

from docserver.config import (
    DEFAULT_QUERY_PAD_TOKENS,
    DEFAULT_RERANK_CANDIDATES,
    DocTypesConfig,
    classify_doc_type,
)
from docserver.embedding import OnnxEmbeddingFunction, SearchAbandoned, SlotWait
from docserver.reranker import rerank_detailed, reranker_is_loaded

if TYPE_CHECKING:
    from collections.abc import Iterator

    from chromadb.api.types import Metadata, Where

logger = logging.getLogger(__name__)

# Scalar types stored in SQLite columns and document metadata dicts.
_Scalar = str | int | float | bool | None


class SearchResult(TypedDict):
    doc_id: str
    content: str
    metadata: dict[str, _Scalar]
    score: float


@dataclass
class SearchTimings:
    """Where one search spent its time, in milliseconds, and how many candidates
    each L1 leg produced.

    The five stage fields cover the pipeline; ``total_ms`` is the whole call,
    including the parent-metadata lookup that ``search_documents_detailed``
    adds. ``*_cold`` is True when that model had to load its ONNX session
    during this call (a cold start dominates the stage it lands in).

    ``slot_wait_ms`` is the time the query embedding and the rerank waited for
    ``INFERENCE_SLOT``, summed, without the work itself. ``embed_ms`` and
    ``rerank_ms`` include that wait.
    """

    embed_ms: float = 0.0
    dense_ms: float = 0.0
    bm25_ms: float = 0.0
    fuse_ms: float = 0.0
    rerank_ms: float = 0.0
    slot_wait_ms: float = 0.0
    total_ms: float = 0.0
    dense_n: int = 0
    bm25_n: int = 0
    l1_n: int = 0
    embed_cold: bool = False
    rerank_cold: bool = False

    def as_log_fields(self) -> dict[str, float | int | bool]:
        """Return the fields as a flat dict for a log record's ``extra``."""
        return asdict(self)


@dataclass
class SearchOutcome[T]:
    """Results of one search plus its timings.

    ``degraded`` names the stages that failed and were skipped (``embed``,
    ``dense``, ``bm25``, ``rerank``); the results are then built from the
    stages that worked. ``errors`` maps each of those stages to
    ``"<ExceptionType>: <message>"``.

    ``abandoned`` is None for a search that ran, or the stage at which it stopped
    because its caller had gone (``gate``, ``embed``, ``embed_slot``, ``rerank``,
    ``rerank_slot``); its results are then empty.
    """

    results: list[T]
    timings: SearchTimings
    degraded: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    abandoned: str | None = None


def _stage_error(exc: BaseException) -> str:
    """One line naming a failed stage's exception, for ``SearchOutcome.errors``."""
    return f"{type(exc).__name__}: {exc}"[:300]


def _ms_since(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 2)


def parent_doc_id(chunk_id: str) -> str:
    """Return the parent doc ID of a chunk ID (``{source}:{path}#chunk{N}``).

    A parent ID is returned unchanged.
    """
    return chunk_id.split("#chunk")[0] if "#chunk" in chunk_id else chunk_id


class SearchHealth(TypedDict):
    searches: int
    degraded_searches: int
    last_search_at: str | None
    last_search_degraded: bool
    last_degraded_at: str | None
    last_degraded_stages: list[str]
    last_errors: dict[str, str]


class SourceSummary(TypedDict):
    source: str
    file_count: int
    chunk_count: int
    last_indexed: str | None


class SourceStatus(TypedDict):
    source: str
    last_checked: str | None
    last_error: str | None
    last_error_at: str | None
    consecutive_failures: int


_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    doc_id        TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    file_path     TEXT NOT NULL,
    title         TEXT,
    content       TEXT,
    chunk_index   INTEGER,
    total_chunks  INTEGER,
    created_at    TEXT,
    modified_at   TEXT,
    indexed_at    TEXT,
    size_bytes    INTEGER,
    is_chunk      BOOLEAN DEFAULT FALSE,
    section_path  TEXT DEFAULT '',
    content_hash  TEXT DEFAULT '',
    type          TEXT DEFAULT 'documentation'
);

CREATE INDEX IF NOT EXISTS idx_documents_source ON documents (source);
CREATE INDEX IF NOT EXISTS idx_documents_file_path ON documents (file_path);
CREATE INDEX IF NOT EXISTS idx_documents_is_chunk ON documents (is_chunk);
-- Covers get_sources_summary (GROUP BY source over is_chunk, chunk_index,
-- indexed_at), so /health reads the index alone instead of every row, whose
-- content spills onto overflow pages. All four columns are in the original
-- table, so it is safe here; on an existing database it is built on first boot.
CREATE INDEX IF NOT EXISTS idx_documents_source_summary
    ON documents (source, is_chunk, chunk_index, indexed_at);
-- idx_documents_type lives in _MIGRATIONS so it runs AFTER the ALTER TABLE
-- that adds the column. Putting it here would fail on the first restart
-- against an existing DB: the index references `type`, but the table created
-- by CREATE TABLE IF NOT EXISTS on the legacy schema doesn't have that
-- column yet — the migration that adds it hasn't run.

CREATE TABLE IF NOT EXISTS source_status (
    source               TEXT PRIMARY KEY,
    last_checked         TEXT,
    last_error           TEXT,
    last_error_at        TEXT,
    consecutive_failures INTEGER DEFAULT 0
);

-- Single-row-per-key key/value store. Currently used by W2.3's conditional
-- backfill to remember the SHA256 of document-types.yml the last time
-- classifications were reapplied, so restarts without config changes are an
-- O(1) no-op.
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Full-text BM25 index over chunk content. ``title`` is included so that
-- title-only matches still surface (BM25 weights it 2x via bm25(title,content)).
-- Tokenizer choice: ``unicode61`` (case + accent insensitive, no stemming) so
-- proper-noun queries like "strava" match the surface form rather than a
-- stemmed root.
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    title,
    content,
    doc_id UNINDEXED,
    source UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 2'
);
"""

_MIGRATIONS = [
    "ALTER TABLE documents ADD COLUMN content_hash TEXT DEFAULT ''",
    "ALTER TABLE documents ADD COLUMN type TEXT DEFAULT 'documentation'",
    # Index on the new type column. Must run AFTER the ALTER above —
    # see the _SCHEMA comment.
    "CREATE INDEX IF NOT EXISTS idx_documents_type ON documents (type)",
]

_CHROMA_COLLECTION = "documents"

# Hybrid search tuning. _RRF_CANDIDATE_K = top-K from each L1 leg before fusion.
# The candidates handed to L2 rerank are KnowledgeBase.rerank_candidates
# (DOCSERVER_RERANK_CANDIDATES). _RRF_K = standard RRF
# damping (Cormack et al. 2009). _BM25_TITLE_WEIGHT > _BM25_CONTENT_WEIGHT lets
# title-only matches outrank weak content matches without crowding out strong
# content matches.
_RRF_CANDIDATE_K = 100
_RRF_K = 60
_BM25_TITLE_WEIGHT = 2.0
_BM25_CONTENT_WEIGHT = 1.0

# Words too common to help a BM25 match. Dropped from a query unless that
# would leave nothing.
_STOP_WORDS = frozenset(
    {
        "a", "an", "the", "and", "or", "but", "of", "to", "in", "on", "at", "by",
        "for", "with", "from", "as", "is", "are", "was", "were", "be", "been",
        "do", "does", "did", "how", "what", "which", "who", "when", "where",
        "why", "this", "that", "these", "those", "it", "its", "i", "we", "you",
        "can", "there",
    }
)  # fmt: skip
_MAX_FTS_TOKENS = 16
_EDGE_NON_WORD_RE = re.compile(r"^\W+|\W+$")


def _sanitize_fts_query(query: str) -> str:
    """Convert a free-text query to an FTS5 MATCH expression: quoted tokens joined by OR.

    - Split on whitespace; remove ``"`` and any punctuation at either end of a
      token; drop tokens left with no word character.
    - Drop English stop-words, unless every token is one.
    - Keep at most ``_MAX_FTS_TOKENS`` tokens.
    - Quote each token and join with `` OR ``.

    Quoting makes FTS5 read every token as text: punctuation inside a token
    (``infra.vm``, ``192.168.2.106``, ``a/b``) becomes a phrase of its parts,
    and keywords such as ``NOT`` or ``NEAR`` are plain words, so no user
    query can raise a syntax error. OR, not FTS5's implicit AND, because L1
    wants recall: a chunk matching some of the words is a candidate, and BM25
    still ranks chunks matching more words higher. RRF and the reranker do
    the precision work.

    An empty result is ``'""'``, which matches nothing without raising.
    """
    tokens: list[str] = []
    # FTS5 rejects a NUL byte even inside a quoted string; treat it as a space.
    for raw in query.replace("\x00", " ").split():
        token = _EDGE_NON_WORD_RE.sub("", raw.replace('"', ""))
        if re.search(r"\w", token):
            tokens.append(token)
    content = [t for t in tokens if t.lower() not in _STOP_WORDS]
    kept = (content or tokens)[:_MAX_FTS_TOKENS]
    return " OR ".join(f'"{t}"' for t in kept) if kept else '""'


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# query_documents' order_by values and their SQL. Only these strings reach
# the query: the caller's value picks a key, never builds SQL.
QUERY_ORDERS: dict[str, str] = {
    "indexed": "indexed_at DESC, doc_id",
    "modified": "modified_at DESC, doc_id",
    "created": "created_at DESC, doc_id",
    "path": "file_path, source",
}


# Chroma records per get/update when syncing or reconciling chunk types.
_CHROMA_RECONCILE_PAGE = 500


# The extended ISO 8601 form the stored timestamps use, so bounds compare
# correctly as strings. fromisoformat alone also takes "20261201", week dates
# and a space separator, which would compare wrongly.
_ISO_EXTENDED = re.compile(
    r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})?)?"
)


def _require_iso_date(name: str, value: str) -> None:
    """Raise ValueError unless *value* is an extended-form ISO 8601 date or datetime."""
    valid = _ISO_EXTENDED.fullmatch(value) is not None
    if valid:
        try:
            datetime.fromisoformat(value)
        except ValueError:
            valid = False
    if not valid:
        raise ValueError(
            f"{name} must be an ISO 8601 date such as 2026-12-01 or "
            f"2026-12-01T08:00:00+00:00; got {value!r}"
        )


def to_utc_iso(value: str | None) -> str | None:
    """Return *value*, an ISO 8601 timestamp, as UTC in the stored form.

    ``2026-12-01T23:30:00-05:00`` and ``2026-12-02T04:30:00Z`` both become
    ``2026-12-02T04:30:00+00:00``, the form ``modified_at`` already uses. A
    naive timestamp is taken as UTC. None stays None, and a value that is
    not ISO 8601 comes back unchanged, so a bad value is never lost. So does
    one whose UTC instant falls outside years 1-9999, such as
    ``9999-12-31T23:59:59-05:00``: as a query bound it still works as an
    open-ended limit.
    """
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat()
    except (ValueError, OverflowError):
        return value


def _utc_bound(value: str) -> str:
    """Convert a validated date bound that carries an offset (or ``Z``) to UTC.

    Bare dates and naive times stay as they are: they compare as prefixes of
    the stored UTC timestamps, which is already right.
    """
    match = _ISO_EXTENDED.fullmatch(value)
    if match is None or match.group(4) is None:
        return value
    return to_utc_iso(value) or value


def _escape_like(text: str) -> str:
    """Escape LIKE's wildcards so *text* matches itself (with ESCAPE '\\')."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, _Scalar]]:
    """Convert sqlite3.Row list to typed dicts."""
    return [cast("dict[str, _Scalar]", dict(row)) for row in rows]


def _row_to_dict(row: sqlite3.Row) -> dict[str, _Scalar]:
    """Convert a single sqlite3.Row to a typed dict."""
    return cast("dict[str, _Scalar]", dict(row))


type AllowedSources = frozenset[str] | None
"""The sources a read may return: ``None`` for every source, an empty set for none."""


def _allowed_names(allowed_sources: AllowedSources) -> list[str] | None:
    """*allowed_sources* as a sorted list (None for every source).

    A bare string is refused: iterating it would scope the read to its letters.
    """
    if allowed_sources is None:
        return None
    if isinstance(allowed_sources, str) or not isinstance(allowed_sources, frozenset):
        raise TypeError(
            f"allowed_sources must be a frozenset of source names or None, "
            f"got {type(allowed_sources).__name__}"
        )
    return sorted(allowed_sources)


def _source_clause(column: str, allowed_sources: AllowedSources) -> tuple[str, list[str]]:
    """A SQL condition limiting *column* to *allowed_sources*, and its parameters.

    ``1 = 1`` for every source; ``1 = 0`` for an empty set, so a scope with no
    sources reads nothing rather than everything (``IN ()`` is not valid SQL).
    """
    names = _allowed_names(allowed_sources)
    if names is None:
        return "1 = 1", []
    if not names:
        return "1 = 0", []
    return f"{column} IN ({','.join('?' * len(names))})", names


class KnowledgeBase:
    """Combines SQLite for structured metadata and ChromaDB for semantic search."""

    _db_path: str
    _chroma_client: chromadb.ClientAPI
    _collection: chromadb.Collection
    _embedding_fn: OnnxEmbeddingFunction

    _CHROMA_BATCH_SIZE: ClassVar[int] = 64  # max chunks per ChromaDB upsert call

    def __init__(
        self,
        data_dir: str,
        *,
        chroma_host: str | None = None,
        chroma_port: int = 8000,
        rerank_candidates: int = DEFAULT_RERANK_CANDIDATES,
        query_pad_tokens: int = DEFAULT_QUERY_PAD_TOKENS,
        ort_threads: int | None = None,
    ) -> None:
        """Initialise the knowledge base.

        *rerank_candidates* is how many fused L1 chunks the cross-encoder
        reranks; *query_pad_tokens* and *ort_threads* go to the embedding
        function (see :mod:`docserver.embedding`). The ingestion worker keeps
        the defaults: it embeds chunks, which always pad to 384 tokens.

        SQLite always lives at ``{data_dir}/documents.db``. ChromaDB has two
        backends:
          - When ``chroma_host`` is set, uses ``chromadb.HttpClient`` against
            the sidecar service. This is the production path: the docserver
            and ingestion worker can both connect to the same Chroma server
            without corrupting the store.
          - When ``chroma_host`` is None, falls back to
            ``chromadb.PersistentClient`` at ``{data_dir}/chroma``. This is
            single-process only and used by the test suite.
        """
        logger.info(
            "Initializing knowledge base in %s",
            data_dir,
            extra={"event": "kb_init"},
        )
        os.makedirs(data_dir, exist_ok=True)
        if rerank_candidates < 1:
            raise ValueError(f"rerank_candidates must be 1 or more, got {rerank_candidates}")
        self._rerank_candidates = rerank_candidates

        self._db_path = os.path.join(data_dir, "documents.db")
        self._init_sqlite()
        self._search_health_lock = threading.Lock()
        self._search_health: SearchHealth = {
            "searches": 0,
            "degraded_searches": 0,
            "last_search_at": None,
            "last_search_degraded": False,
            "last_degraded_at": None,
            "last_degraded_stages": [],
            "last_errors": {},
        }
        logger.info("SQLite initialized at %s", self._db_path, extra={"event": "kb_init"})

        self._embedding_fn = OnnxEmbeddingFunction(
            query_pad_tokens=query_pad_tokens, ort_threads=ort_threads
        )
        if chroma_host:
            self._chroma_client = chromadb.HttpClient(
                host=chroma_host,
                port=chroma_port,
            )
            logger.info(
                "ChromaDB connected via HttpClient to %s:%d",
                chroma_host,
                chroma_port,
                extra={
                    "event": "kb_init",
                    "chroma_host": chroma_host,
                    "chroma_port": chroma_port,
                },
            )
        else:
            chroma_dir = os.path.join(data_dir, "chroma")
            os.makedirs(chroma_dir, exist_ok=True)
            self._chroma_client = chromadb.PersistentClient(path=chroma_dir)
            logger.info(
                "ChromaDB initialized as PersistentClient at %s",
                chroma_dir,
                extra={"event": "kb_init"},
            )

        self._collection = self._chroma_client.get_or_create_collection(
            name=_CHROMA_COLLECTION,
            embedding_function=self._embedding_fn,
        )
        logger.info(
            "ChromaDB collection ready: %s",
            _CHROMA_COLLECTION,
            extra={"event": "kb_init"},
        )

    @property
    def rerank_candidates(self) -> int:
        """Fused L1 chunks the cross-encoder reranks per search.

        No search returns more chunks than this, nor more parents, so callers
        cap what they ask for at it. A call may rerank fewer
        (:meth:`_candidate_count`), never more.
        """
        return self._rerank_candidates

    def _candidate_count(self, per_call: int | None) -> int:
        """The L1 chunks one search reranks: *per_call*, cut to :attr:`rerank_candidates`.

        None keeps :attr:`rerank_candidates`. Raises ``ValueError`` below 1.
        """
        if per_call is None:
            return self._rerank_candidates
        if per_call < 1:
            raise ValueError(f"rerank_candidates must be 1 or more, got {per_call}")
        return min(per_call, self._rerank_candidates)

    def unload_embedding_model(self) -> bool:
        """Unload the embedding model to reclaim memory.

        The model will be transparently reloaded on the next search or upsert.
        Returns True if the model was actually unloaded.
        """
        return self._embedding_fn.unload()

    def ping_chroma(self) -> tuple[bool, str | None]:
        """Best-effort liveness check against the Chroma backend.

        Returns ``(True, None)`` on success and ``(False, error_message)``
        on failure. Wraps ``ClientAPI.heartbeat()`` and converts any
        exception into a structured result so the caller (typically the
        ``/health`` handler) can degrade gracefully without try/except
        plumbing at the call site. Synchronous: callers that need a hard
        wall-clock bound should run this via ``asyncio.to_thread`` with
        ``asyncio.wait_for``.
        """
        try:
            _ = self._chroma_client.heartbeat()
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"
        return True, None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _init_sqlite(self) -> None:
        with self._connect() as conn:
            # WAL mode lets the ingestion worker write to documents.db while
            # the server reads from it concurrently. This is a per-database
            # persistent setting (stored in the file header) so it survives
            # restarts and only needs to be set once, but setting it on every
            # init is idempotent and cheap.
            _ = conn.execute("PRAGMA journal_mode=WAL")
            _ = conn.execute("PRAGMA synchronous=NORMAL")
            _ = conn.executescript(_SCHEMA)
            self._run_migrations(conn)
            self._backfill_fts(conn)
            self._backfill_created_utc(conn)

    @staticmethod
    def _backfill_created_utc(conn: sqlite3.Connection) -> int:
        """Rewrite every ``created_at`` that is not yet UTC to ``+00:00`` (issue 26).

        Before 2026-12-10 the ingester stored git's ``%aI``, which keeps each
        author's offset, so string sorting and bounds misplaced documents.
        Only candidate rows are read (non-NULL, not ending ``+00:00``), so once
        the database is clean this is one cheap query. NULL stays NULL. A value
        that won't parse is left as it was and named in one warning; it stays a
        candidate, so the warning repeats on each init until a re-ingest
        replaces it. Parent and chunk rows are both converted; Chroma metadata
        has no ``created_at``. Returns the number of rows changed.
        """
        rows = conn.execute(
            """
            SELECT doc_id, created_at FROM documents
            WHERE created_at IS NOT NULL AND created_at NOT LIKE '%+00:00'
            """
        ).fetchall()
        updates: list[tuple[str, str]] = []
        unparseable: list[str] = []
        for doc_id, created_at in rows:
            converted = to_utc_iso(created_at)
            if converted is None or converted == created_at:
                unparseable.append(str(doc_id))
            else:
                updates.append((converted, doc_id))
        if updates:
            _ = conn.executemany("UPDATE documents SET created_at = ? WHERE doc_id = ?", updates)
        if unparseable:
            logger.warning(
                "created_at: %d value(s) are not ISO 8601 and were left as they are: %s",
                len(unparseable),
                ", ".join(unparseable[:10]),
                extra={"event": "created_at_utc_unparseable", "unparseable": len(unparseable)},
            )
        logger.log(
            logging.INFO if rows else logging.DEBUG,
            "created_at UTC backfill: %d row(s) converted",
            len(updates),
            extra={
                "event": "created_at_utc_backfill",
                "updated": len(updates),
                "unparseable": len(unparseable),
            },
        )
        return len(updates)

    @staticmethod
    def _backfill_fts(conn: sqlite3.Connection) -> None:
        """Populate ``chunks_fts`` from existing chunk rows on first init.

        Idempotent: if the FTS table already has rows, this is a no-op. On a
        fresh database both tables are empty and the INSERT...SELECT yields
        zero rows, also a no-op. Only needs to do real work on the first
        deploy after the schema lands on a populated database.
        """
        row = conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()
        if row and row[0] > 0:
            return
        _ = conn.execute(
            """
            INSERT INTO chunks_fts (title, content, doc_id, source)
            SELECT COALESCE(title, ''), COALESCE(content, ''), doc_id, source
            FROM documents
            WHERE is_chunk = TRUE AND content IS NOT NULL AND content != ''
            """
        )

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Open a connection, commit on success, roll back on error, always close.

        ``with sqlite3.connect(...)`` only ends the transaction; it never closes
        the connection, so each call leaked one until garbage collection.
        """
        conn = sqlite3.connect(self._db_path)
        try:
            conn.row_factory = sqlite3.Row
            # Re-assert busy timeout per connection — WAL still serialises writers,
            # so a 5s wait gives concurrent transactions room before we surface
            # SQLITE_BUSY to the caller.
            _ = conn.execute("PRAGMA busy_timeout=5000")
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _run_migrations(conn: sqlite3.Connection) -> None:
        """Apply schema migrations idempotently."""
        for sql in _MIGRATIONS:
            with contextlib.suppress(sqlite3.OperationalError):
                _ = conn.execute(sql)

    def _fetchall(self, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
        """Execute a query and return all rows as sqlite3.Row objects."""
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return cast("list[sqlite3.Row]", rows)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def upsert_document(self, doc_id: str, content: str, metadata: dict[str, _Scalar]) -> None:
        """Insert or replace a document in SQLite; also index chunks in ChromaDB."""
        indexed_at = _now_iso()
        is_chunk = bool(metadata.get("is_chunk", False))

        with self._connect() as conn:
            _ = conn.execute(
                """
                INSERT OR REPLACE INTO documents
                    (doc_id, source, file_path, title, content, chunk_index,
                     total_chunks, created_at, modified_at, indexed_at, size_bytes, is_chunk,
                     section_path, content_hash, type)
                VALUES
                    (:doc_id, :source, :file_path, :title, :content, :chunk_index,
                     :total_chunks, :created_at, :modified_at, :indexed_at, :size_bytes, :is_chunk,
                     :section_path, :content_hash, :type)
                """,
                {
                    "doc_id": doc_id,
                    "source": metadata.get("source", ""),
                    "file_path": metadata.get("file_path", ""),
                    "title": metadata.get("title"),
                    "content": content,
                    "chunk_index": metadata.get("chunk_index"),
                    "total_chunks": metadata.get("total_chunks"),
                    "created_at": metadata.get("created_at"),
                    "modified_at": metadata.get("modified_at"),
                    "indexed_at": indexed_at,
                    "size_bytes": metadata.get("size_bytes"),
                    "is_chunk": is_chunk,
                    "section_path": metadata.get("section_path", ""),
                    "content_hash": metadata.get("content_hash", ""),
                    "type": metadata.get("type", "documentation"),
                },
            )

            if content and is_chunk:
                # Keep FTS5 in sync. Standard FTS5 (no content= option) owns
                # its data, so DELETE-then-INSERT is the upsert pattern.
                _ = conn.execute("DELETE FROM chunks_fts WHERE doc_id = ?", (doc_id,))
                _ = conn.execute(
                    "INSERT INTO chunks_fts (title, content, doc_id, source) VALUES (?, ?, ?, ?)",
                    (
                        str(metadata.get("title") or ""),
                        content,
                        doc_id,
                        str(metadata.get("source", "")),
                    ),
                )

        if content and is_chunk:
            chroma_meta: Metadata = {
                "source": str(metadata.get("source", "")),
                "file_path": str(metadata.get("file_path", "")),
                "title": str(metadata.get("title") or ""),
                "chunk_index": int(metadata.get("chunk_index", 0) or 0),
                "total_chunks": int(metadata.get("total_chunks", 1) or 1),
                "is_chunk": True,
                "section_path": str(metadata.get("section_path", "")),
                "type": str(metadata.get("type", "documentation")),
            }
            self._collection.upsert(
                ids=[doc_id],
                documents=[content],
                metadatas=[chroma_meta],
            )

    def upsert_documents_batch(
        self,
        items: list[tuple[str, str, dict[str, _Scalar]]],
    ) -> None:
        """Batch-upsert documents: SQLite in one transaction, ChromaDB in batches.

        *items* is a list of ``(doc_id, content, metadata)`` tuples — the same
        arguments as :meth:`upsert_document`.  Batching ChromaDB upserts lets the
        embedding model process many documents at once (batch_size=32 internally),
        which is dramatically faster than one-at-a-time.

        ChromaDB calls are capped at :attr:`_CHROMA_BATCH_SIZE` chunks per call
        to keep memory usage bounded regardless of input size.
        """
        if not items:
            return

        indexed_at = _now_iso()

        # --- SQLite: single transaction ---
        rows: list[dict[str, _Scalar]] = []
        for doc_id, content, metadata in items:
            rows.append(
                {
                    "doc_id": doc_id,
                    "source": metadata.get("source", ""),
                    "file_path": metadata.get("file_path", ""),
                    "title": metadata.get("title"),
                    "content": content,
                    "chunk_index": metadata.get("chunk_index"),
                    "total_chunks": metadata.get("total_chunks"),
                    "created_at": metadata.get("created_at"),
                    "modified_at": metadata.get("modified_at"),
                    "indexed_at": indexed_at,
                    "size_bytes": metadata.get("size_bytes"),
                    "is_chunk": bool(metadata.get("is_chunk", False)),
                    "section_path": metadata.get("section_path", ""),
                    "content_hash": metadata.get("content_hash", ""),
                    "type": metadata.get("type", "documentation"),
                }
            )

        # Pre-compute the FTS5 chunk rows so we can do them in the same
        # transaction as the documents table write.
        fts_chunk_rows: list[tuple[str, str, str, str]] = [
            (
                str(metadata.get("title") or ""),
                content,
                doc_id,
                str(metadata.get("source", "")),
            )
            for doc_id, content, metadata in items
            if content and metadata.get("is_chunk", False)
        ]

        with self._connect() as conn:
            _ = conn.executemany(
                """
                INSERT OR REPLACE INTO documents
                    (doc_id, source, file_path, title, content, chunk_index,
                     total_chunks, created_at, modified_at, indexed_at, size_bytes, is_chunk,
                     section_path, content_hash, type)
                VALUES
                    (:doc_id, :source, :file_path, :title, :content, :chunk_index,
                     :total_chunks, :created_at, :modified_at, :indexed_at, :size_bytes, :is_chunk,
                     :section_path, :content_hash, :type)
                """,
                rows,
            )
            if fts_chunk_rows:
                fts_doc_ids = [(row[2],) for row in fts_chunk_rows]
                _ = conn.executemany("DELETE FROM chunks_fts WHERE doc_id = ?", fts_doc_ids)
                _ = conn.executemany(
                    "INSERT INTO chunks_fts (title, content, doc_id, source) VALUES (?, ?, ?, ?)",
                    fts_chunk_rows,
                )

        # --- ChromaDB: batch upsert for chunks only ---
        chroma_ids: list[str] = []
        chroma_docs: list[str] = []
        chroma_metas: list[Metadata] = []

        for doc_id, content, metadata in items:
            if not content or not metadata.get("is_chunk", False):
                continue
            chroma_ids.append(doc_id)
            chroma_docs.append(content)
            chroma_metas.append(
                {
                    "source": str(metadata.get("source", "")),
                    "file_path": str(metadata.get("file_path", "")),
                    "title": str(metadata.get("title") or ""),
                    "chunk_index": int(metadata.get("chunk_index", 0) or 0),
                    "total_chunks": int(metadata.get("total_chunks", 1) or 1),
                    "is_chunk": True,
                    "section_path": str(metadata.get("section_path", "")),
                    "type": str(metadata.get("type", "documentation")),
                }
            )

        # Send to ChromaDB in capped batches to bound memory for embeddings.
        bs = self._CHROMA_BATCH_SIZE
        for i in range(0, len(chroma_ids), bs):
            self._collection.upsert(
                ids=chroma_ids[i : i + bs],
                documents=chroma_docs[i : i + bs],
                metadatas=chroma_metas[i : i + bs],
            )

    def delete_document(self, doc_id: str) -> None:
        """Delete a document from SQLite (incl. FTS5) and ChromaDB."""
        with self._connect() as conn:
            _ = conn.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
            _ = conn.execute("DELETE FROM chunks_fts WHERE doc_id = ?", (doc_id,))

        with contextlib.suppress(Exception):
            # ChromaDB raises if the ID doesn't exist; that's fine.
            _ = self._collection.delete(ids=[doc_id])

    def delete_source_documents(self, source_name: str) -> int:
        """Delete all documents for a source. Returns the count deleted."""
        ids_to_delete = list(self.get_all_doc_ids_for_source(source_name))

        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM documents WHERE source = ?", (source_name,))
            count = cursor.rowcount
            _ = conn.execute("DELETE FROM chunks_fts WHERE source = ?", (source_name,))

        if ids_to_delete:
            with contextlib.suppress(Exception):
                _ = self._collection.delete(ids=ids_to_delete)

        return count

    def get_all_doc_ids_for_source(self, source_name: str) -> set[str]:
        """Return all doc_ids belonging to a source."""
        rows = self._fetchall("SELECT doc_id FROM documents WHERE source = ?", (source_name,))
        return {str(row["doc_id"]) for row in rows}

    def _dense_search(
        self,
        query: str,
        n_results: int = 10,
        source_filter: str | None = None,
        exclude_types: list[str] | None = None,
        timings: SearchTimings | None = None,
        degraded: list[str] | None = None,
        errors: dict[str, str] | None = None,
        *,
        allowed_sources: AllowedSources,
        slot: SlotWait | None = None,
    ) -> list[SearchResult]:
        """Dense leg of L1: ChromaDB cosine over chunk embeddings.

        Returns chunk-level results ordered by cosine distance ascending
        (lower = more similar). The score field holds the raw distance.

        The query is embedded here and passed as ``query_embeddings``, so the
        embedding and the Chroma lookup are timed apart (``embed_ms``,
        ``dense_ms`` in *timings*). A failure in either is logged, named in
        *degraded* (``embed`` or ``dense``) with its error in *errors*, and
        gives an empty leg.

        *allowed_sources* becomes a ``source $in`` clause in the Chroma
        ``where``, ANDed with the other filters; an empty set returns no
        results without querying.

        *slot* goes to the query embedding (:class:`~docserver.embedding.SlotWait`);
        a search whose caller has gone raises ``SearchAbandoned`` before it.
        """
        timings = timings if timings is not None else SearchTimings()
        degraded = degraded if degraded is not None else []
        errors = errors if errors is not None else {}
        allowed = _allowed_names(allowed_sources)
        if allowed is not None and not allowed:
            return []
        clauses: list[Where] = []
        if allowed is not None:
            clauses.append({"source": {"$in": allowed}})
        if source_filter:
            clauses.append({"source": source_filter})
        if exclude_types:
            clauses.append({"type": {"$nin": list(exclude_types)}})

        where: Where | None
        if not clauses:
            where = None
        elif len(clauses) == 1:
            where = clauses[0]
        else:
            where = {"$and": clauses}

        if slot is not None:
            slot.check("embed")
        timings.embed_cold = not self._embedding_fn.is_loaded
        started = time.perf_counter()
        try:
            query_embeddings = self._embedding_fn.embed_query(query, slot=slot)
        except SearchAbandoned:
            raise
        except Exception as exc:
            timings.embed_ms = _ms_since(started)
            logger.exception(
                "Query embedding failed; the dense leg returns no results.",
                extra={"event": "embed_failed"},
            )
            degraded.append("embed")
            errors["embed"] = _stage_error(exc)
            return []
        timings.embed_ms = _ms_since(started)

        started = time.perf_counter()
        try:
            results = self._collection.query(
                query_embeddings=query_embeddings,
                n_results=n_results,
                where=where,
                include=["documents", "metadatas", "distances"],
            )
        except Exception as exc:
            timings.dense_ms = _ms_since(started)
            logger.exception(
                "ChromaDB search failed; returning empty results.",
                extra={"event": "dense_search_failed"},
            )
            degraded.append("dense")
            errors["dense"] = _stage_error(exc)
            return []
        timings.dense_ms = _ms_since(started)

        output: list[SearchResult] = []
        ids = results["ids"][0] if results["ids"] else []
        raw_documents = results.get("documents")
        raw_metadatas = results.get("metadatas")
        raw_distances = results.get("distances")
        documents = raw_documents[0] if raw_documents else []
        metadatas = raw_metadatas[0] if raw_metadatas else []
        distances = raw_distances[0] if raw_distances else []

        for doc_id, doc_text, meta, dist in zip(ids, documents, metadatas, distances, strict=True):
            output.append(
                SearchResult(
                    doc_id=str(doc_id),
                    content=str(doc_text),
                    metadata=cast("dict[str, _Scalar]", dict(meta)),
                    score=float(dist),
                )
            )

        return output

    def _bm25_search_chunks(
        self,
        query: str,
        n_results: int = _RRF_CANDIDATE_K,
        source_filter: str | None = None,
        exclude_types: list[str] | None = None,
        timings: SearchTimings | None = None,
        degraded: list[str] | None = None,
        errors: dict[str, str] | None = None,
        *,
        allowed_sources: AllowedSources,
    ) -> list[SearchResult]:
        """Lexical leg of L1: SQLite FTS5 BM25 over chunk content + title.

        Returns chunk-level results ordered by BM25 ascending (FTS5's
        ``bm25()`` returns negative floats; lower = better match). The score
        field holds the raw BM25 value.

        ``exclude_types`` filters chunks whose parent doc's ``type`` is in the
        list. FTS5 supports joining the virtual table to a regular one as long
        as the FTS table is the leftmost FROM table and the MATCH operator
        binds to it — the ``bm25()`` auxiliary keeps its score ordering across
        the JOIN.

        Time spent goes to ``bm25_ms`` in *timings*; a query error is logged
        and named in *degraded* as ``bm25``, with its error in *errors*.

        *allowed_sources* adds ``chunks_fts.source IN (...)`` to the query,
        so the ``LIMIT`` counts allowed chunks only.
        """
        timings = timings if timings is not None else SearchTimings()
        degraded = degraded if degraded is not None else []
        errors = errors if errors is not None else {}
        match_expr = _sanitize_fts_query(query)
        if match_expr == '""':
            return []
        scope_sql, scope_params = _source_clause("chunks_fts.source", allowed_sources)

        # Always JOIN ``documents`` so result metadata can carry ``type``
        # (W2.5). The JOIN cost on the small documents table is negligible
        # compared to the FTS scan, and a single SQL path is cheaper to
        # maintain than branching on ``exclude_types``.
        sql = (
            "SELECT chunks_fts.doc_id, chunks_fts.source, chunks_fts.title, "
            "chunks_fts.content, documents.type, documents.file_path, "
            "documents.section_path, documents.chunk_index, documents.total_chunks, "
            "bm25(chunks_fts, ?, ?) AS score "
            "FROM chunks_fts "
            "JOIN documents ON documents.doc_id = chunks_fts.doc_id "
            f"WHERE chunks_fts MATCH ? AND {scope_sql}"
        )
        params: list[object] = [_BM25_TITLE_WEIGHT, _BM25_CONTENT_WEIGHT, match_expr]
        params.extend(scope_params)
        if source_filter:
            sql += " AND chunks_fts.source = ?"
            params.append(source_filter)
        if exclude_types:
            placeholders = ",".join("?" * len(exclude_types))
            sql += f" AND documents.type NOT IN ({placeholders})"
            params.extend(exclude_types)
        sql += " ORDER BY score LIMIT ?"
        params.append(n_results)

        started = time.perf_counter()
        try:
            with self._connect() as conn:
                rows = cast("list[sqlite3.Row]", conn.execute(sql, params).fetchall())
        except sqlite3.OperationalError as exc:
            # Defensive: an unexpected FTS5 syntax error. Should not happen
            # after _sanitize_fts_query but fail safe rather than 500ing.
            timings.bm25_ms = _ms_since(started)
            logger.exception(
                "FTS5 BM25 query failed; returning empty results.",
                extra={"event": "bm25_search_failed", "query": query},
            )
            degraded.append("bm25")
            errors["bm25"] = _stage_error(exc)
            return []
        timings.bm25_ms = _ms_since(started)

        return [
            SearchResult(
                doc_id=str(row["doc_id"]),
                content=str(row["content"] or ""),
                # The same keys the dense leg's Chroma metadata carries, so a
                # chunk found only by BM25 renders like any other.
                metadata={
                    "source": str(row["source"] or ""),
                    "file_path": str(row["file_path"] or ""),
                    "title": str(row["title"] or ""),
                    "chunk_index": int(row["chunk_index"] or 0),
                    "total_chunks": int(row["total_chunks"] or 1),
                    "section_path": str(row["section_path"] or ""),
                    "type": str(row["type"] or "documentation"),
                },
                score=float(row["score"]),
            )
            for row in rows
        ]

    @staticmethod
    def _rrf_fuse(
        ranked_lists: list[list[SearchResult]],
        k: int = _RRF_K,
    ) -> list[tuple[str, float]]:
        """Reciprocal Rank Fusion of multiple ranked candidate lists.

        Each list is assumed to be ordered best-first. RRF score for a doc_id
        is ``sum(1 / (k + rank))`` over every list it appears in (1-indexed).
        Returns ``[(doc_id, rrf_score)]`` sorted by score descending.

        k=60 is the standard default (Cormack et al. 2009). Sidesteps the
        score-scale problem between cosine distance and BM25 logits — only
        rank position matters.
        """
        scores: dict[str, float] = {}
        for ranked in ranked_lists:
            for rank, result in enumerate(ranked, start=1):
                doc_id = result["doc_id"]
                scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank)
        return sorted(scores.items(), key=lambda item: item[1], reverse=True)

    def _l1_candidates(
        self,
        query: str,
        source_filter: str | None,
        exclude_types: list[str] | None,
        timings: SearchTimings,
        degraded: list[str],
        errors: dict[str, str] | None = None,
        *,
        allowed_sources: AllowedSources,
        slot: SlotWait | None = None,
        candidates: int | None = None,
    ) -> list[SearchResult]:
        """L1: both legs, fused with RRF; the top *candidates* chunks.

        *candidates* defaults to :attr:`rerank_candidates`; callers pass
        :meth:`_candidate_count`'s result.

        ``exclude_types`` and ``allowed_sources`` are applied inside both legs,
        so the dense and BM25 candidate sets are filtered the same way before
        fusion: never filter the fused list instead, or high-ranking chunks of
        other sources would use up the candidate slots. Each chunk keeps its
        content and metadata, with the RRF score as ``score``.
        """
        dense = self._dense_search(
            query,
            n_results=_RRF_CANDIDATE_K,
            source_filter=source_filter,
            exclude_types=exclude_types,
            timings=timings,
            degraded=degraded,
            errors=errors,
            allowed_sources=allowed_sources,
            slot=slot,
        )
        bm25 = self._bm25_search_chunks(
            query,
            n_results=_RRF_CANDIDATE_K,
            source_filter=source_filter,
            exclude_types=exclude_types,
            timings=timings,
            degraded=degraded,
            errors=errors,
            allowed_sources=allowed_sources,
        )
        if exclude_types and dense:
            dense = self._drop_excluded_by_sqlite_type(dense, exclude_types, allowed_sources)
        timings.dense_n = len(dense)
        timings.bm25_n = len(bm25)

        started = time.perf_counter()
        # Prefer the dense entry for content/metadata when a chunk is in both
        # lists: its content is the text Chroma indexed.
        by_id: dict[str, SearchResult] = {r["doc_id"]: r for r in bm25}
        by_id.update({r["doc_id"]: r for r in dense})

        l1_top: list[SearchResult] = []
        limit = self._rerank_candidates if candidates is None else candidates
        for doc_id, rrf_score in self._rrf_fuse([dense, bm25])[:limit]:
            base = by_id.get(doc_id)
            if base is None:
                continue
            l1_top.append(
                SearchResult(
                    doc_id=base["doc_id"],
                    content=base["content"],
                    metadata=base["metadata"],
                    score=rrf_score,
                )
            )
        timings.fuse_ms = _ms_since(started)
        timings.l1_n = len(l1_top)
        return l1_top

    def _drop_excluded_by_sqlite_type(
        self, hits: list[SearchResult], exclude_types: list[str], allowed_sources: AllowedSources
    ) -> list[SearchResult]:
        """Drop dense hits whose parent's SQLite ``type`` is excluded.

        Chroma's ``$nin`` keeps records with no ``type`` key, and chunks
        embedded before type sync have none, so SQLite decides. The BM25 leg
        already filters on ``documents.type`` in its SQL.
        """
        parents = self._get_parent_metadata(
            {parent_doc_id(h["doc_id"]) for h in hits}, allowed_sources=allowed_sources
        )
        excluded = set(exclude_types)
        kept: list[SearchResult] = []
        for hit in hits:
            parent = parents.get(parent_doc_id(hit["doc_id"]))
            doc_type = str(parent["type"] or "documentation") if parent else None
            if doc_type not in excluded:
                kept.append(hit)
        return kept

    @staticmethod
    def _rerank_stage(
        query: str,
        l1_top: list[SearchResult],
        top_k: int,
        timings: SearchTimings,
        degraded: list[str],
        errors: dict[str, str],
        slot: SlotWait | None = None,
    ) -> list[SearchResult]:
        """L2: rerank *l1_top*, recording ``rerank_ms`` and ``rerank_cold``.

        A search whose caller has gone raises ``SearchAbandoned`` (via *slot*)
        before the rerank and on getting ``INFERENCE_SLOT`` for it.
        """
        if slot is not None:
            slot.check("rerank")
        if not l1_top:
            return []
        timings.rerank_cold = not reranker_is_loaded()
        started = time.perf_counter()
        results, error = rerank_detailed(query, l1_top, top_k=top_k, slot=slot)
        timings.rerank_ms = _ms_since(started)
        if error is not None:
            degraded.append("rerank")
            errors["rerank"] = error
        return results

    def _record_search(self, degraded: list[str], errors: dict[str, str]) -> None:
        """Count one finished search in :meth:`search_health`."""
        now = _now_iso()
        with self._search_health_lock:
            health = self._search_health
            health["searches"] += 1
            health["last_search_at"] = now
            health["last_search_degraded"] = bool(degraded)
            if degraded:
                health["degraded_searches"] += 1
                health["last_degraded_at"] = now
                health["last_degraded_stages"] = list(degraded)
                health["last_errors"] = dict(errors)

    def search_health(self) -> SearchHealth:
        """Counters and the last degradation since this process started.

        ``last_search_degraded`` describes the most recent search; the
        ``last_degraded_*`` fields keep the most recent degraded one, so they
        outlive a later healthy search. Returns a copy.
        """
        with self._search_health_lock:
            health = self._search_health
            return {
                **health,
                "last_degraded_stages": list(health["last_degraded_stages"]),
                "last_errors": dict(health["last_errors"]),
            }

    def search(
        self,
        query: str,
        n_results: int = 10,
        source_filter: str | None = None,
        exclude_types: list[str] | None = None,
        *,
        allowed_sources: AllowedSources,
    ) -> list[SearchResult]:
        """Hybrid chunk-level search; see :meth:`search_detailed`."""
        return self.search_detailed(
            query, n_results, source_filter, exclude_types, allowed_sources=allowed_sources
        ).results

    def search_detailed(
        self,
        query: str,
        n_results: int = 10,
        source_filter: str | None = None,
        exclude_types: list[str] | None = None,
        *,
        allowed_sources: AllowedSources,
        rerank_candidates: int | None = None,
    ) -> SearchOutcome[SearchResult]:
        """Hybrid chunk-level search: BM25 + dense, fused with RRF, then L2 rerank.

        Used by the ``search_docs`` tools. Results are chunk-level, ordered by
        cross-encoder logit descending, and ``score`` holds the logit (higher
        = better). If the reranker fails, the L1-fused order is returned with
        RRF scores and ``rerank`` is listed in ``degraded``.

        ``exclude_types`` removes chunks whose parent doc's ``type`` matches;
        ``allowed_sources`` limits both L1 legs (module docstring).
        *rerank_candidates* reranks that many L1 chunks for this call instead
        of :attr:`rerank_candidates` (never more; ``ValueError`` below 1).
        """
        candidates = self._candidate_count(rerank_candidates)
        started = time.perf_counter()
        timings = SearchTimings()
        degraded: list[str] = []
        errors: dict[str, str] = {}
        slot = SlotWait()
        l1_top = self._l1_candidates(
            query,
            source_filter,
            exclude_types,
            timings,
            degraded,
            errors,
            allowed_sources=allowed_sources,
            slot=slot,
            candidates=candidates,
        )
        results = self._rerank_stage(query, l1_top, n_results, timings, degraded, errors, slot)
        timings.slot_wait_ms = round(slot.ms, 2)
        timings.total_ms = _ms_since(started)
        self._record_search(degraded, errors)
        return SearchOutcome(results, timings, degraded, errors)

    def query_documents(
        self,
        source: str | None = None,
        file_path_contains: str | None = None,
        title_contains: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        limit: int = 20,
        exclude_types: list[str] | None = None,
        modified_after: str | None = None,
        modified_before: str | None = None,
        order_by: str = "indexed",
        *,
        allowed_sources: AllowedSources,
    ) -> list[dict[str, _Scalar]]:
        """Structured SQL query returning parent docs only (no chunks).

        Returns a list of metadata dicts (no content field). The contains
        filters match their text literally ("_" and "%" are not wildcards),
        ignoring ASCII case. ``order_by`` is one of ``QUERY_ORDERS``: newest
        first for the dates, A-Z for ``path``.

        Dates must be ISO 8601 (``2026-12-01``, ``2026-12-01T08:00``,
        ``2026-12-01T08:00:00+00:00``). Every stored timestamp is UTC
        (``+00:00``), and a bound that carries an offset or ``Z`` is converted
        to UTC first; bare dates and naive times are read as UTC. Bounds are
        then compared as strings with the stored timestamps, so a bare date
        includes its whole day in ``*_after`` and excludes it in ``*_before``
        (``[after, before)`` by day); a full timestamp bound is inclusive.
        ``modified_at`` is the mtime of the file in the server's clone, so it
        moves when a pull rewrites the file, not only when someone edits it.

        Raises:
            ValueError: ``order_by`` is not one of ``QUERY_ORDERS``, or a date
                is not ISO 8601.
        """
        if order_by not in QUERY_ORDERS:
            raise ValueError(
                f"order_by must be one of {', '.join(QUERY_ORDERS)}; got {order_by!r}"
            )
        for name, value in (
            ("created_after", created_after),
            ("created_before", created_before),
            ("modified_after", modified_after),
            ("modified_before", modified_before),
        ):
            if value:
                _require_iso_date(name, value)
        created_after = _utc_bound(created_after) if created_after else created_after
        created_before = _utc_bound(created_before) if created_before else created_before
        modified_after = _utc_bound(modified_after) if modified_after else modified_after
        modified_before = _utc_bound(modified_before) if modified_before else modified_before
        scope_sql, scope_params = _source_clause("source", allowed_sources)
        conditions: list[str] = ["(is_chunk = FALSE OR chunk_index IS NULL)", scope_sql]
        params: list[str | int] = [*scope_params]

        if source:
            conditions.append("source = ?")
            params.append(source)

        if file_path_contains:
            conditions.append("file_path LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(file_path_contains)}%")

        if title_contains:
            conditions.append("title LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(title_contains)}%")

        if created_after:
            conditions.append("created_at >= ?")
            params.append(created_after)

        if created_before:
            conditions.append("created_at <= ?")
            params.append(created_before)

        if modified_after:
            conditions.append("modified_at >= ?")
            params.append(modified_after)

        if modified_before:
            conditions.append("modified_at <= ?")
            params.append(modified_before)

        if exclude_types:
            placeholders = ",".join("?" * len(exclude_types))
            conditions.append(f"type NOT IN ({placeholders})")
            params.extend(exclude_types)

        where_clause = " AND ".join(conditions)
        sql = f"""
            SELECT doc_id, source, file_path, title, chunk_index, total_chunks,
                   created_at, modified_at, indexed_at, size_bytes, is_chunk, type
            FROM documents
            WHERE {where_clause}
            ORDER BY {QUERY_ORDERS[order_by]}
            LIMIT ?
        """
        params.append(limit)

        rows = self._fetchall(sql, tuple(params))
        return _rows_to_dicts(rows)

    def get_document(
        self, doc_id: str, *, allowed_sources: AllowedSources
    ) -> dict[str, _Scalar] | None:
        """Fetch a single document (parent or chunk row) by ID, including content.

        None when the ID is unknown or its source is not in *allowed_sources*:
        the caller cannot tell the two apart.
        """
        scope_sql, scope_params = _source_clause("source", allowed_sources)
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT * FROM documents WHERE doc_id = ? AND {scope_sql}",
                (doc_id, *scope_params),
            ).fetchone()

        if row is None:
            return None
        return _row_to_dict(cast("sqlite3.Row", row))

    def get_full_document(
        self, doc_id: str, *, allowed_sources: AllowedSources
    ) -> dict[str, _Scalar] | None:
        """Fetch a document with full content reassembled from chunks.

        Parent documents are stored with empty content — the actual text lives
        in chunk rows.  This method fetches the parent metadata and joins the
        chunk content back together in order so the UI can render the full doc.
        Both the parent and its chunks are read within *allowed_sources*.
        """
        doc = self.get_document(doc_id, allowed_sources=allowed_sources)
        if doc is None:
            return None

        # If the doc already has content (or is itself a chunk), return as-is.
        if doc.get("content"):
            return doc

        # Reassemble from chunks ordered by chunk_index. Match the exact
        # "<doc_id>#chunk" prefix: with LIKE, "_" and "%" in a path would be
        # wildcards and ASCII case would be ignored.
        prefix = f"{doc_id}#chunk"
        scope_sql, scope_params = _source_clause("source", allowed_sources)
        rows = self._fetchall(
            "SELECT content FROM documents "
            + f"WHERE is_chunk = TRUE AND substr(doc_id, 1, ?) = ? AND {scope_sql} "
            + "ORDER BY chunk_index",
            (len(prefix), prefix, *scope_params),
        )

        if rows:
            doc["content"] = "\n\n".join(str(row["content"]) for row in rows if row["content"])

        return doc

    def get_indexed_content_hashes(self, source: str) -> dict[str, str]:
        """Return {doc_id: content_hash} for all parent docs in a source."""
        rows = self._fetchall(
            "SELECT doc_id, content_hash FROM documents WHERE source = ? AND (is_chunk = FALSE OR chunk_index IS NULL)",
            (source,),
        )
        return {str(row["doc_id"]): str(row["content_hash"]) for row in rows}

    def rename_source(self, old_name: str, new_name: str) -> int:
        """Rename a source: update doc_ids, source column, and ChromaDB entries.

        Preserves embeddings in ChromaDB to avoid expensive re-computation.
        Returns the number of documents migrated.
        """
        rows = self._fetchall(
            "SELECT doc_id, is_chunk FROM documents WHERE source = ?",
            (old_name,),
        )

        if not rows:
            return 0

        old_ids = [str(row["doc_id"]) for row in rows]
        chunk_old_ids = [str(row["doc_id"]) for row in rows if row["is_chunk"]]

        # Build old→new ID mapping: replace source name prefix in doc_id
        prefix_old = f"{old_name}:"
        prefix_new = f"{new_name}:"
        id_map: dict[str, str] = {}
        for old_id in old_ids:
            if old_id.startswith(prefix_old):
                id_map[old_id] = prefix_new + old_id[len(prefix_old) :]
            else:
                id_map[old_id] = old_id  # shouldn't happen, but be safe

        # Migrate ChromaDB entries (chunks only) — preserve embeddings
        if chunk_old_ids:
            batch_size = 500
            for i in range(0, len(chunk_old_ids), batch_size):
                batch = chunk_old_ids[i : i + batch_size]
                try:
                    results = self._collection.get(
                        ids=batch,
                        include=["embeddings", "documents", "metadatas"],
                    )
                except Exception:
                    logger.exception(
                        "Failed to fetch ChromaDB entries for rename '%s' → '%s'",
                        old_name,
                        new_name,
                    )
                    continue

                if not results["ids"]:
                    continue

                new_ids = [id_map[oid] for oid in results["ids"]]
                old_metadatas = results["metadatas"] or []
                new_metadatas: list[Metadata] = [
                    {**meta, "source": new_name} for meta in old_metadatas
                ]

                with contextlib.suppress(Exception):
                    _ = self._collection.delete(ids=results["ids"])

                try:
                    self._collection.add(
                        ids=new_ids,
                        embeddings=results["embeddings"],
                        documents=results["documents"],
                        metadatas=new_metadatas,
                    )
                except Exception:
                    logger.exception(
                        "Failed to re-add ChromaDB entries for rename '%s' → '%s'",
                        old_name,
                        new_name,
                    )

        # Migrate SQLite — update doc_id and source for each row, including
        # the chunks_fts shadow rows.
        with self._connect() as conn:
            for old_id, new_id in id_map.items():
                _ = conn.execute(
                    "UPDATE documents SET doc_id = ?, source = ? WHERE doc_id = ?",
                    (new_id, new_name, old_id),
                )
                _ = conn.execute(
                    "UPDATE chunks_fts SET doc_id = ?, source = ? WHERE doc_id = ?",
                    (new_id, new_name, old_id),
                )

        logger.info(
            "Renamed source '%s' → '%s': migrated %d documents",
            old_name,
            new_name,
            len(old_ids),
        )
        return len(old_ids)

    def get_all_source_names(self) -> set[str]:
        """Return the set of distinct source names in the KB."""
        rows = self._fetchall("SELECT DISTINCT source FROM documents")
        return {str(row["source"]) for row in rows}

    def get_document_tree(
        self, *, allowed_sources: AllowedSources
    ) -> list[dict[str, _Scalar | list[dict[str, _Scalar]]]]:
        """Return documents organized as a tree: source → category → documents.

        Categories are 'root_docs', 'docs', 'journal', 'engineering_team', 'pdf', 'learning_journal', 'research', 'skills', and 'runbooks', determined by file_path patterns.
        Returns parent documents only (no chunks), of *allowed_sources* only.
        """
        scope_sql, scope_params = _source_clause("source", allowed_sources)
        sql = f"""
            SELECT doc_id, source, file_path, title, created_at, modified_at, size_bytes
            FROM documents
            WHERE (is_chunk = FALSE OR chunk_index IS NULL) AND {scope_sql}
            ORDER BY source, file_path
        """
        rows = self._fetchall(sql, tuple(scope_params))

        sources: dict[str, dict[str, list[dict[str, _Scalar]]]] = {}
        for row in rows:
            doc = _row_to_dict(row)
            source = str(doc["source"])
            fp = str(doc.get("file_path", ""))

            if fp.lower().endswith(".pdf"):
                category = "pdf"
            elif "journal/" in fp or "journal\\" in fp:
                category = "journal"
            elif ".engineering-team/" in fp or ".engineering-team\\" in fp:
                category = "engineering_team"
            elif "learning/" in fp or "learning\\" in fp:
                category = "learning_journal"
            elif "research/" in fp or "research\\" in fp:
                category = "research"
            elif "skills/" in fp or "skills\\" in fp:
                category = "skills"
            elif "runbooks/" in fp or "runbooks\\" in fp:
                category = "runbooks"
            elif "/" in fp or "\\" in fp:
                # File is inside a subdirectory (e.g. docs/foo.md)
                category = "docs"
            else:
                # Root-level file (e.g. README.md)
                category = "root_docs"

            if source not in sources:
                sources[source] = {
                    "root_docs": [],
                    "docs": [],
                    "journal": [],
                    "engineering_team": [],
                    "pdf": [],
                    "learning_journal": [],
                    "research": [],
                    "skills": [],
                    "runbooks": [],
                }
            sources[source][category].append(doc)

        def _sort_key_title(d: dict[str, _Scalar]) -> str:
            return str(d.get("title") or d.get("file_path", ""))

        def _sort_key_created(d: dict[str, _Scalar]) -> str:
            return str(d.get("created_at") or d.get("file_path", ""))

        tree: list[dict[str, _Scalar | list[dict[str, _Scalar]]]] = []
        for source_name in sorted(sources):
            cats = sources[source_name]
            tree.append(
                {
                    "source": source_name,
                    "root_docs": sorted(cats["root_docs"], key=_sort_key_title),
                    "docs": sorted(cats["docs"], key=_sort_key_title),
                    "journal": sorted(cats["journal"], key=_sort_key_created, reverse=True),
                    "engineering_team": sorted(cats["engineering_team"], key=_sort_key_title),
                    "pdf": sorted(cats["pdf"], key=_sort_key_title),
                    "learning_journal": sorted(
                        cats["learning_journal"], key=_sort_key_created, reverse=True
                    ),
                    "research": sorted(cats["research"], key=_sort_key_created, reverse=True),
                    "skills": sorted(cats["skills"], key=_sort_key_title),
                    "runbooks": sorted(cats["runbooks"], key=_sort_key_title),
                }
            )
        return tree

    def search_documents(
        self,
        query: str,
        n_results: int = 20,
        source_filter: str | None = None,
        exclude_types: list[str] | None = None,
        *,
        allowed_sources: AllowedSources,
    ) -> list[dict[str, _Scalar]]:
        """Hybrid parent-doc search; see :meth:`search_documents_detailed`."""
        return self.search_documents_detailed(
            query, n_results, source_filter, exclude_types, allowed_sources=allowed_sources
        ).results

    def search_documents_detailed(
        self,
        query: str,
        n_results: int = 20,
        source_filter: str | None = None,
        exclude_types: list[str] | None = None,
        *,
        allowed_sources: AllowedSources,
        abandoned: threading.Event | None = None,
        rerank_candidates: int | None = None,
    ) -> SearchOutcome[dict[str, _Scalar]]:
        """Hybrid parent-doc search: BM25 + dense + RRF + rerank, deduplicated to parents.

        L1 fuses dense and BM25 candidates with RRF; L2 reranks all
        :attr:`rerank_candidates` of them (or *rerank_candidates*), so the cross-encoder sees every chunk
        rather than the first per parent. Chunks are then deduped to their
        parent docs (best-scoring chunk wins) and the top ``n_results``
        parents are returned. ``score`` is the rerank logit (higher = better).

        ``exclude_types`` drops docs whose ``type`` is listed (exact,
        case-sensitive names). Both legs filter, and the parent's SQLite
        ``type`` is checked again before a row is returned: Chroma's ``$nin``
        keeps chunks that have no ``type`` key, and chunks embedded before
        type sync have none. Each row carries the parent's metadata
        (contract C1):
        ``doc_id, source, file_path, title, created_at, modified_at, score,
        snippet, type``. Parent metadata comes from one metadata-only SELECT,
        so a parent's content is never loaded. ``allowed_sources`` limits both
        L1 legs and the parent lookup.

        *abandoned* is the caller's "I have gone" event (module docstring,
        *Abandoned searches*); None, the default, never stops the search.
        *rerank_candidates* is as in :meth:`search_detailed`.
        """
        candidates = self._candidate_count(rerank_candidates)
        started = time.perf_counter()
        timings = SearchTimings()
        degraded: list[str] = []
        errors: dict[str, str] = {}
        slot = SlotWait(abandoned)
        try:
            l1_top = self._l1_candidates(
                query,
                source_filter,
                exclude_types,
                timings,
                degraded,
                errors,
                allowed_sources=allowed_sources,
                slot=slot,
                candidates=candidates,
            )
            reranked = self._rerank_stage(
                query, l1_top, len(l1_top), timings, degraded, errors, slot
            )
        except SearchAbandoned as stop:
            # Not counted in search_health: the search did not finish, and did not fail.
            timings.slot_wait_ms = round(slot.ms, 2)
            timings.total_ms = _ms_since(started)
            return SearchOutcome([], timings, abandoned=stop.stage)
        timings.slot_wait_ms = round(slot.ms, 2)

        parents = self._get_parent_metadata(
            {parent_doc_id(c["doc_id"]) for c in reranked}, allowed_sources=allowed_sources
        )
        excluded = set(exclude_types or ())

        seen_parents: set[str] = set()
        parent_docs: list[dict[str, _Scalar]] = []
        for chunk in reranked:
            parent_id = parent_doc_id(chunk["doc_id"])
            if parent_id in seen_parents:
                continue
            seen_parents.add(parent_id)

            doc = parents.get(parent_id)
            if doc is None:
                continue
            doc_type = str(doc["type"] or "documentation")
            if doc_type in excluded:
                continue
            parent_docs.append(
                {
                    "doc_id": doc["doc_id"],
                    "source": doc["source"],
                    "file_path": doc["file_path"],
                    "title": doc["title"],
                    "created_at": doc["created_at"],
                    "modified_at": doc["modified_at"],
                    "score": chunk["score"],
                    "snippet": str(chunk["content"])[:200],
                    "type": doc_type,
                }
            )
            if len(parent_docs) >= n_results:
                break

        timings.total_ms = _ms_since(started)
        self._record_search(degraded, errors)
        return SearchOutcome(parent_docs, timings, degraded, errors)

    def _get_parent_metadata(
        self, parent_ids: set[str], *, allowed_sources: AllowedSources
    ) -> dict[str, dict[str, _Scalar]]:
        """Return search-result metadata for *parent_ids*, keyed by doc_id.

        Selects only the columns a search row needs, never ``content``. A
        parent outside *allowed_sources* is left out.
        """
        if not parent_ids:
            return {}
        ids = sorted(parent_ids)
        scope_sql, scope_params = _source_clause("source", allowed_sources)
        # Only "?" placeholders are interpolated; the ids are bound parameters.
        placeholders = ",".join("?" * len(ids))
        rows = self._fetchall(
            f"""
            SELECT doc_id, source, file_path, title, created_at, modified_at, type
            FROM documents
            WHERE doc_id IN ({placeholders}) AND {scope_sql}
            """,
            (*ids, *scope_params),
        )
        return {str(row["doc_id"]): _row_to_dict(row) for row in rows}

    def get_sources_summary(self, *, allowed_sources: AllowedSources) -> list[SourceSummary]:
        """Return per-source summary: source, file_count, chunk_count, last_indexed.

        Only sources in *allowed_sources* that have rows appear.
        """
        scope_sql, scope_params = _source_clause("source", allowed_sources)
        sql = f"""
            SELECT
                source,
                SUM(CASE WHEN is_chunk = FALSE OR chunk_index IS NULL THEN 1 ELSE 0 END) AS file_count,
                SUM(CASE WHEN is_chunk = TRUE THEN 1 ELSE 0 END) AS chunk_count,
                MAX(indexed_at) AS last_indexed
            FROM documents
            WHERE {scope_sql}
            GROUP BY source
            ORDER BY source
        """
        rows = self._fetchall(sql, tuple(scope_params))

        return [
            SourceSummary(
                source=str(row["source"]),
                file_count=int(row["file_count"]),
                chunk_count=int(row["chunk_count"]),
                last_indexed=cast("str | None", row["last_indexed"]),
            )
            for row in rows
        ]

    def get_source_files(
        self, source: str, *, allowed_sources: AllowedSources
    ) -> list[dict[str, _Scalar]]:
        """Return parent-doc rows for *source*, ordered by file_path.

        Powers the webapp's folder-tree view: callers build the nested
        structure client-side by splitting ``file_path`` on ``/``. Chunks
        are excluded — only one row per source file is returned. The
        ``type`` field (W2.5) lets the webapp render badges and apply the
        type-filter inline without a second roundtrip.

        Contract C2: each row is ``doc_id, source, file_path, title,
        created_at, modified_at, size_bytes, type, line_count``. A source
        outside *allowed_sources* gives an empty list.
        """
        scope_sql, scope_params = _source_clause("source", allowed_sources)
        # line_count is derived from the stored parent-doc content so the
        # webapp's per-source table can show it without a second roundtrip.
        # Newlines + 1; NULL/empty content (e.g. PDFs) → 0.
        rows = self._fetchall(
            f"""
            SELECT doc_id, source, file_path, title, created_at, modified_at,
                   size_bytes, type,
                   CASE
                       WHEN content IS NULL OR content = '' THEN 0
                       ELSE LENGTH(content)
                            - LENGTH(REPLACE(content, CHAR(10), ''))
                            + 1
                   END AS line_count
            FROM documents
            WHERE source = ?
              AND (is_chunk = FALSE OR chunk_index IS NULL)
              AND {scope_sql}
            ORDER BY file_path
            """,
            (source, *scope_params),
        )
        return _rows_to_dicts(rows)

    # ------------------------------------------------------------------
    # Document-type backfill (Stage 2 W2.3)
    # ------------------------------------------------------------------

    _DOC_TYPES_HASH_KEY: ClassVar[str] = "doc_types_hash"
    # Set to "1" when a type change reached SQLite but not Chroma; the next
    # backfill then reconciles every chunk's Chroma type against SQLite.
    _DOC_TYPES_DIRTY_KEY: ClassVar[str] = "doc_types_chroma_dirty"

    # Bump this whenever ``_DEFAULT_GLOBAL_RULES`` in ``config.py`` changes so
    # existing deployments reclassify on the next startup. The cache key in the
    # ``meta`` table is ``f"{version}:{sha256-or-empty}"``; pre-versioned rows
    # (bare SHA256 or empty string) differ from any combined form and therefore
    # always trigger a one-shot reclassification on upgrade.
    _DOC_TYPES_DEFAULTS_VERSION: ClassVar[str] = "v2"

    @staticmethod
    def _hash_file(path: str | None) -> str:
        """Return the SHA256 of the file at *path*, or empty string if missing.

        Used as part of the cache key for conditional reclassification. The
        empty-hash sentinel maps to "no doc_types config"; the caller combines
        it with ``_DOC_TYPES_DEFAULTS_VERSION`` so the baked-in defaults are
        part of the cache key too.
        """
        if not path or not os.path.exists(path):
            return ""
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()

    @classmethod
    def _doc_types_cache_key(cls, path: str | None) -> str:
        """Return the versioned cache key stored in the ``meta`` table.

        Format: ``f"{_DOC_TYPES_DEFAULTS_VERSION}:{sha256-of-config-or-empty}"``.
        Bumping the version invalidates every deployment's stored value so the
        next ``backfill_types_if_needed`` call reclassifies under the new
        baked-in defaults.
        """
        return f"{cls._DOC_TYPES_DEFAULTS_VERSION}:{cls._hash_file(path)}"

    def _read_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def _write_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def _delete_meta(self, key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM meta WHERE key = ?", (key,))

    def _read_doc_types_hash(self) -> str | None:
        return self._read_meta(self._DOC_TYPES_HASH_KEY)

    def _write_doc_types_hash(self, value: str) -> None:
        self._write_meta(self._DOC_TYPES_HASH_KEY, value)

    def backfill_types_if_needed(
        self,
        doc_types_config: DocTypesConfig,
        config_path: str | None,
    ) -> int:
        """Reclassify every doc when ``document-types.yml`` changes; otherwise no-op.

        Compares a versioned cache key against the value stored in the ``meta``
        table. The key combines ``_DOC_TYPES_DEFAULTS_VERSION`` with a SHA256
        of the config file content (or empty string if absent), so changes to
        the baked-in defaults invalidate the cache without requiring an
        operator to edit the YAML. When the stored value differs (including
        the first-run case where the row is missing, and the legacy case
        where the row holds a bare SHA256 or an empty string), every parent
        doc and chunk is reclassified from its ``file_path`` and ``source``.
        Rows whose type is unchanged skip the UPDATE so SQLite WAL churn stays
        proportional to actual change. ChromaDB chunk metadata is kept in sync
        so the dense leg's type filter sees the same values as the BM25 leg.

        If the Chroma update fails, the new key is not stored and
        ``doc_types_chroma_dirty`` is set in ``meta``. The next call then runs
        again even with an unchanged config, and reconciles every chunk's
        Chroma type against SQLite (:meth:`_reconcile_chroma_types`), since
        SQLite already holds the new types and so yields no updates of its own.

        Returns the number of SQLite rows whose type changed. Once Chroma
        agrees, stores the new key, so later calls with the same config
        short-circuit.
        """
        new_hash = self._doc_types_cache_key(config_path)
        stored_hash = self._read_doc_types_hash()
        dirty = self._read_meta(self._DOC_TYPES_DIRTY_KEY) == "1"
        if stored_hash == new_hash and not dirty:
            logger.debug(
                "doc_types hash unchanged (%s); skipping backfill",
                new_hash or "<missing config>",
                extra={"event": "doc_types_backfill_skip", "hash": new_hash},
            )
            return 0

        logger.info(
            "doc_types backfill (stored=%s, current=%s, chroma_dirty=%s); reclassifying all docs",
            stored_hash or "<unset>",
            new_hash or "<missing config>",
            dirty,
            extra={"event": "doc_types_backfill_start", "chroma_dirty": dirty},
        )

        rows = self._fetchall("SELECT doc_id, source, file_path, type FROM documents")
        sqlite_updates: list[tuple[str, str]] = []
        chroma_updates: dict[str, str] = {}
        for row in rows:
            doc_id = str(row["doc_id"])
            new_type = classify_doc_type(
                str(row["file_path"] or ""),
                str(row["source"] or ""),
                doc_types_config,
            )
            if new_type != str(row["type"] or ""):
                sqlite_updates.append((new_type, doc_id))
                # Chunks live in Chroma too — keep its metadata in sync so the
                # dense leg's ``$nin`` filter and BM25's JOIN agree.
                if "#chunk" in doc_id:
                    chroma_updates[doc_id] = new_type

        if sqlite_updates:
            with self._connect() as conn:
                conn.executemany(
                    "UPDATE documents SET type = ? WHERE doc_id = ?",
                    sqlite_updates,
                )

        chroma_ok = self._sync_chroma_types(chroma_updates) if chroma_updates else True
        if chroma_ok and dirty:
            chroma_ok = self._reconcile_chroma_types()
        if chroma_ok:
            self._write_doc_types_hash(new_hash)
            self._delete_meta(self._DOC_TYPES_DIRTY_KEY)
        else:
            self._write_meta(self._DOC_TYPES_DIRTY_KEY, "1")
            logger.warning(
                "doc_types: Chroma metadata is behind SQLite; the next start reconciles it.",
                extra={"event": "doc_types_chroma_dirty"},
            )

        logger.info(
            "doc_types backfill complete: %d row(s) updated",
            len(sqlite_updates),
            extra={
                "event": "doc_types_backfill_complete",
                "updated": len(sqlite_updates),
            },
        )
        return len(sqlite_updates)

    def _sync_chroma_types(self, updates: dict[str, str]) -> bool:
        """Update Chroma metadata for chunks whose type changed.

        Preserves all other metadata keys (source, file_path, title, etc.) by
        reading the existing record first, then overwriting only ``type``.
        ChromaDB silently no-ops for ids it doesn't recognise. Returns False,
        after logging, when Chroma fails.
        """
        ids = list(updates.keys())
        try:
            # In batches: one get/update over thousands of ids exceeds
            # Chroma's maximum batch size.
            for start in range(0, len(ids), _CHROMA_RECONCILE_PAGE):
                batch = ids[start : start + _CHROMA_RECONCILE_PAGE]
                existing = self._collection.get(ids=batch, include=["metadatas"])
                existing_ids = list(existing.get("ids") or [])
                existing_metas = list(existing.get("metadatas") or [])
                new_metas: list[dict[str, _Scalar]] = []
                for doc_id, meta in zip(existing_ids, existing_metas, strict=False):
                    meta_dict = dict(meta) if meta else {}
                    meta_dict["type"] = updates[doc_id]
                    new_metas.append(cast("dict[str, _Scalar]", meta_dict))
                if new_metas:
                    self._collection.update(
                        ids=existing_ids,
                        metadatas=cast("list[Metadata]", new_metas),
                    )
        except Exception:
            logger.exception(
                "ChromaDB type sync failed during doc_types backfill; "
                "SQLite types updated but Chroma metadata is behind.",
                extra={"event": "doc_types_chroma_sync_failed"},
            )
            return False
        return True

    def _reconcile_chroma_types(self) -> bool:
        """Set every Chroma chunk's ``type`` to its SQLite value.

        Pages through the collection ``_CHROMA_RECONCILE_PAGE`` records at a
        time and updates only the records that differ. Returns False, after
        logging, when Chroma fails.
        """
        offset = 0
        fixed = 0
        try:
            while True:
                page = self._collection.get(
                    include=["metadatas"], limit=_CHROMA_RECONCILE_PAGE, offset=offset
                )
                ids = list(page.get("ids") or [])
                if not ids:
                    break
                metas = list(page.get("metadatas") or [])
                rows = self._fetchall(
                    "SELECT doc_id, type FROM documents WHERE doc_id IN "
                    + f"({','.join('?' * len(ids))})",
                    tuple(ids),
                )
                wanted = {str(r["doc_id"]): str(r["type"] or "") for r in rows}
                fix_ids: list[str] = []
                fix_metas: list[dict[str, _Scalar]] = []
                for doc_id, meta in zip(ids, metas, strict=False):
                    want = wanted.get(doc_id)
                    meta_dict = dict(meta) if meta else {}
                    if want and meta_dict.get("type") != want:
                        meta_dict["type"] = want
                        fix_ids.append(doc_id)
                        fix_metas.append(cast("dict[str, _Scalar]", meta_dict))
                if fix_ids:
                    self._collection.update(
                        ids=fix_ids, metadatas=cast("list[Metadata]", fix_metas)
                    )
                    fixed += len(fix_ids)
                if len(ids) < _CHROMA_RECONCILE_PAGE:
                    break
                offset += len(ids)
        except Exception:
            logger.exception(
                "ChromaDB type reconcile failed; it runs again on the next start.",
                extra={"event": "doc_types_chroma_reconcile_failed"},
            )
            return False
        logger.info(
            "doc_types: reconciled Chroma types with SQLite (%d fixed)",
            fixed,
            extra={"event": "doc_types_chroma_reconciled", "fixed": fixed},
        )
        return True

    # ------------------------------------------------------------------
    # Source status tracking
    # ------------------------------------------------------------------

    def update_source_check(
        self,
        source: str,
        *,
        error: str | None = None,
    ) -> None:
        """Record the result of a scan attempt for *source*.

        On success (``error`` is None): set ``last_checked`` to now and reset
        ``consecutive_failures`` to 0, and clear the last error.
        On failure: increment ``consecutive_failures`` and record the error.
        """
        now = _now_iso()
        with self._connect() as conn:
            if error is None:
                conn.execute(
                    """INSERT INTO source_status
                           (source, last_checked, last_error, last_error_at, consecutive_failures)
                       VALUES (?, ?, NULL, NULL, 0)
                       ON CONFLICT(source) DO UPDATE SET
                           last_checked = excluded.last_checked,
                           last_error = NULL,
                           last_error_at = NULL,
                           consecutive_failures = 0
                    """,
                    (source, now),
                )
            else:
                conn.execute(
                    """INSERT INTO source_status
                           (source, last_checked, last_error, last_error_at, consecutive_failures)
                       VALUES (?, NULL, ?, ?, 1)
                       ON CONFLICT(source) DO UPDATE SET
                           last_error = excluded.last_error,
                           last_error_at = excluded.last_error_at,
                           consecutive_failures = consecutive_failures + 1
                    """,
                    (source, error, now),
                )

    def get_source_statuses(self) -> dict[str, SourceStatus]:
        """Return status records for all sources, keyed by source name."""
        rows = self._fetchall(
            "SELECT source, last_checked, last_error, last_error_at, consecutive_failures "
            "FROM source_status"
        )
        return {
            str(row["source"]): SourceStatus(
                source=str(row["source"]),
                last_checked=cast("str | None", row["last_checked"]),
                last_error=cast("str | None", row["last_error"]),
                last_error_at=cast("str | None", row["last_error_at"]),
                consecutive_failures=int(row["consecutive_failures"]),
            )
            for row in rows
        }

    def close(self) -> None:
        """Close connections. ChromaDB PersistentClient manages its own lifecycle."""
        # SQLite connections are managed per-operation via context managers.
        # ChromaDB's PersistentClient does not expose an explicit close method
        # in all versions; call it if available.
        close_fn = getattr(self._chroma_client, "close", None)
        if callable(close_fn):
            _ = close_fn()
