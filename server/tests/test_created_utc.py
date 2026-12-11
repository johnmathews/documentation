"""Created dates are stored and compared in UTC (issue 26)."""

import logging
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

from docserver.knowledge_base import KnowledgeBase, _Scalar

# 04:30 UTC on 2 Dec, written by an author at -05:00.
_EARLY_LOCAL = "2026-12-01T23:30:00-05:00"
# 00:00 UTC on 2 Dec, written by an author at +01:00. Earlier in time, but it
# sorts after _EARLY_LOCAL as a string.
_LATE_LOCAL = "2026-12-02T01:00:00+01:00"

_BACKFILL_EVENT = "created_at_utc_backfill"


@pytest.fixture
def kb(tmp_path: Path):
    _kb = KnowledgeBase(str(tmp_path / "data"))
    yield _kb
    _kb.close()


def _db_path(tmp_path: Path) -> Path:
    return tmp_path / "data" / "documents.db"


def _insert_rows(db_path: Path, rows: list[tuple[str, bool, str | None]]) -> None:
    """Write ``(doc_id, is_chunk, created_at)`` rows straight into ``documents``."""
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.executemany(
            """
            INSERT INTO documents (doc_id, source, file_path, title, content,
                                   chunk_index, created_at, is_chunk)
            VALUES (?, 'src', ?, ?, '', ?, ?, ?)
            """,
            [
                (
                    doc_id,
                    doc_id.split(":", 1)[1].split("#", 1)[0],
                    doc_id,
                    0 if is_chunk else None,
                    created_at,
                    is_chunk,
                )
                for doc_id, is_chunk, created_at in rows
            ],
        )


def _created_by_id(db_path: Path) -> dict[str, str | None]:
    with closing(sqlite3.connect(db_path)) as conn:
        return dict(conn.execute("SELECT doc_id, created_at FROM documents").fetchall())


def _ingest_two_offset_docs(tmp_path: Path) -> None:
    """Store the issue's two rows as the ingester does: a fresh database, then init."""
    kb = KnowledgeBase(str(tmp_path / "data"))
    kb.close()
    _insert_rows(
        _db_path(tmp_path),
        [("src:early.md", False, _EARLY_LOCAL), ("src:late.md", False, _LATE_LOCAL)],
    )


# ---- the conversion helper --------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-01T23:30:00-05:00", "2026-12-02T04:30:00+00:00"),
        ("2026-12-02T01:00:00+01:00", "2026-12-02T00:00:00+00:00"),
        ("2026-05-01T10:00:00Z", "2026-05-01T10:00:00+00:00"),
        ("2026-05-01T10:00:00+00:00", "2026-05-01T10:00:00+00:00"),
        ("2026-05-01T10:00:00", "2026-05-01T10:00:00+00:00"),
        (None, None),
        ("not a date", "not a date"),
        ("", ""),
        # UTC would fall outside years 1-9999: kept as written, not raised.
        ("9999-12-31T23:59:59-05:00", "9999-12-31T23:59:59-05:00"),
        ("0001-01-01T00:00:00+02:00", "0001-01-01T00:00:00+02:00"),
    ],
)
def test_to_utc_iso(value: str | None, expected: str | None) -> None:
    from docserver.knowledge_base import to_utc_iso

    assert to_utc_iso(value) == expected


def test_out_of_range_offset_bounds_do_not_raise(kb: KnowledgeBase) -> None:
    """A far-future or far-past bound with an offset works as an open-ended limit."""
    kb.upsert_document(
        "src:a.md",
        "",
        {"source": "src", "file_path": "a.md", "created_at": "2026-12-02T04:30:00+00:00"},
    )
    assert [
        d["doc_id"]
        for d in kb.query_documents(
            created_before="9999-12-31T23:59:59-05:00", allowed_sources=None
        )
    ] == ["src:a.md"]
    assert [
        d["doc_id"]
        for d in kb.query_documents(
            created_after="0001-01-01T00:00:00+02:00", allowed_sources=None
        )
    ] == ["src:a.md"]


# ---- ordering and bounds ----------------------------------------------------


def test_order_by_created_uses_the_instant_not_the_string(tmp_path: Path) -> None:
    _ingest_two_offset_docs(tmp_path)
    kb = KnowledgeBase(str(tmp_path / "data"))
    try:
        docs = kb.query_documents(order_by="created", allowed_sources=None)
    finally:
        kb.close()
    # Newest first: early.md is 04:30 UTC, late.md is 00:00 UTC.
    assert [d["doc_id"] for d in docs] == ["src:early.md", "src:late.md"]


def test_created_after_bound_uses_the_instant(tmp_path: Path) -> None:
    _ingest_two_offset_docs(tmp_path)
    kb = KnowledgeBase(str(tmp_path / "data"))
    try:
        after = kb.query_documents(created_after="2026-12-02T02:00:00+00:00", allowed_sources=None)
        before = kb.query_documents(
            created_before="2026-12-02T02:00:00+00:00", allowed_sources=None
        )
    finally:
        kb.close()
    assert [d["doc_id"] for d in after] == ["src:early.md"]
    assert [d["doc_id"] for d in before] == ["src:late.md"]


@pytest.mark.parametrize(
    "bound",
    [
        "2026-12-02T03:00:00+01:00",
        "2026-12-01T21:00:00-05:00",
        "2026-12-02T02:00:00Z",
        "2026-12-02T02:00:00+00:00",
    ],
)
def test_offset_bounds_are_converted_to_utc(kb: KnowledgeBase, bound: str) -> None:
    """Every bound names 02:00 UTC; bounds are inclusive, whatever the offset."""
    for name, created in (
        ("a", "2026-12-02T01:30:00+00:00"),
        ("b", "2026-12-02T02:00:00+00:00"),
        ("c", "2026-12-02T02:30:00+00:00"),
    ):
        kb.upsert_document(
            f"src:{name}.md",
            "",
            {"source": "src", "file_path": f"{name}.md", "created_at": created},
        )
    kb.upsert_document(
        "src:m.md",
        "",
        {"source": "src", "file_path": "m.md", "modified_at": "2026-12-02T02:00:00+00:00"},
    )

    def ids(**bounds: str) -> list[_Scalar]:
        return [
            d["doc_id"]
            for d in kb.query_documents(order_by="created", **bounds, allowed_sources=None)
        ]

    assert ids(created_after=bound) == ["src:c.md", "src:b.md"]
    assert ids(created_before=bound) == ["src:b.md", "src:a.md"]
    assert ids(modified_after=bound) == ["src:m.md"]
    assert ids(modified_before=bound) == ["src:m.md"]


def test_bare_date_and_naive_bounds_compare_as_utc(kb: KnowledgeBase) -> None:
    kb.upsert_document(
        "src:a.md",
        "",
        {"source": "src", "file_path": "a.md", "created_at": "2026-12-02T04:30:00+00:00"},
    )
    assert [
        d["doc_id"] for d in kb.query_documents(created_after="2026-12-02", allowed_sources=None)
    ] == ["src:a.md"]
    assert kb.query_documents(created_before="2026-12-02", allowed_sources=None) == []
    assert [
        d["doc_id"]
        for d in kb.query_documents(created_after="2026-12-02T04:00", allowed_sources=None)
    ] == ["src:a.md"]
    assert kb.query_documents(created_after="2026-12-02T05:00", allowed_sources=None) == []


# ---- the backfill -----------------------------------------------------------

_DIRTY_ROWS: list[tuple[str, bool, str | None]] = [
    ("src:summer.md", False, "2025-07-01T12:00:00+02:00"),
    ("src:summer.md#chunk0", True, "2025-07-01T12:00:00+02:00"),
    ("src:winter.md", False, "2025-01-15T09:30:00+01:00"),
    ("src:winter.md#chunk0", True, "2025-01-15T09:30:00+01:00"),
    ("src:pacific.md", False, "2024-11-30T20:15:42-08:00"),
    ("src:pacific.md#chunk0", True, "2024-11-30T20:15:42-08:00"),
    ("src:zulu.md", False, "2026-05-01T10:00:00Z"),
    ("src:zulu.md#chunk0", True, "2026-05-01T10:00:00Z"),
    ("src:utc.md", False, "2026-06-01T08:00:00+00:00"),
    ("src:none.md", False, None),
    ("src:none.md#chunk0", True, None),
    ("src:garbage.md", False, "last tuesday"),
]


def test_backfill_converts_every_offset_to_utc(tmp_path: Path) -> None:
    KnowledgeBase(str(tmp_path / "data")).close()
    _insert_rows(_db_path(tmp_path), _DIRTY_ROWS)
    before = _created_by_id(_db_path(tmp_path))

    KnowledgeBase(str(tmp_path / "data")).close()

    after = _created_by_id(_db_path(tmp_path))
    assert after.keys() == before.keys()
    for doc_id, old in before.items():
        new = after[doc_id]
        if old is None:
            assert new is None, doc_id
        elif old == "last tuesday":
            assert new == old, "an unparseable value is left as it was"
        else:
            assert new is not None
            assert new.endswith("+00:00"), (doc_id, new)
            assert datetime.fromisoformat(new) == datetime.fromisoformat(old), doc_id
    assert after["src:pacific.md#chunk0"] == "2024-12-01T04:15:42+00:00"
    assert after["src:zulu.md"] == "2026-05-01T10:00:00+00:00"


def test_backfill_logs_counts_and_is_idempotent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    KnowledgeBase(str(tmp_path / "data")).close()
    _insert_rows(_db_path(tmp_path), _DIRTY_ROWS)

    caplog.set_level(logging.DEBUG, logger="docserver.knowledge_base")
    KnowledgeBase(str(tmp_path / "data")).close()
    first = [r for r in caplog.records if getattr(r, "event", None) == _BACKFILL_EVENT]
    # 8 offset/Z rows converted; NULLs and the one UTC row are never candidates.
    assert [(r.updated, r.unparseable) for r in first] == [(8, 1)]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "src:garbage.md" in warnings[0].getMessage()

    caplog.clear()
    snapshot = _created_by_id(_db_path(tmp_path))
    KnowledgeBase(str(tmp_path / "data")).close()
    second = [r for r in caplog.records if getattr(r, "event", None) == _BACKFILL_EVENT]
    assert [(r.updated, r.unparseable) for r in second] == [(0, 1)]
    assert _created_by_id(_db_path(tmp_path)) == snapshot


def test_backfill_on_a_clean_database_changes_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="docserver.knowledge_base")
    KnowledgeBase(str(tmp_path / "data")).close()
    records = [r for r in caplog.records if getattr(r, "event", None) == _BACKFILL_EVENT]
    assert [(r.updated, r.unparseable) for r in records] == [(0, 0)]
