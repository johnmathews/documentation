"""Tests for the knowledge base module."""

import threading
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import docserver.embedding as embedding_module
from docserver.embedding import OnnxEmbeddingFunction
from docserver.knowledge_base import KnowledgeBase, SearchTimings
from docserver.reranker import OnnxCrossEncoder


@pytest.fixture
def kb(tmp_path):
    _kb = KnowledgeBase(str(tmp_path / "data"))
    yield _kb
    _kb.close()


def test_upsert_and_get_document(kb):
    kb.upsert_document(
        "src:readme.md",
        "",
        {
            "source": "src",
            "file_path": "readme.md",
            "title": "README",
            "is_chunk": False,
        },
    )

    doc = kb.get_document("src:readme.md", allowed_sources=None)
    assert doc is not None
    assert doc["title"] == "README"
    assert doc["source"] == "src"


def test_upgrades_from_pre_stage2_schema(tmp_path):
    """Regression: a legacy documents.db without a type column must upgrade cleanly.

    Reproduces the production deploy bug where _SCHEMA's idx_documents_type
    CREATE INDEX ran before _MIGRATIONS' ALTER TABLE ADD COLUMN type — the
    index referenced a column that didn't exist yet, executescript aborted,
    and the migration never got a chance to fire. The fix moves the index
    creation into _MIGRATIONS so it lands after the ALTER.
    """
    import sqlite3

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "documents.db"

    # Seed a pre-Stage-2 schema by hand — same columns as before the type
    # column landed. No type column, no idx_documents_type, no meta table.
    with closing(sqlite3.connect(str(db_path))) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE documents (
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
                section_path  TEXT DEFAULT ''
            );
            INSERT INTO documents (doc_id, source, file_path, title, is_chunk)
            VALUES ('src:legacy.md', 'src', 'legacy.md', 'Legacy', 0);
            """
        )

    # Constructing a fresh KB against this DB must complete without raising
    # — the migration runs first to add the column, then the index creation
    # finds it.
    _kb = KnowledgeBase(str(data_dir))
    try:
        doc = _kb.get_document("src:legacy.md", allowed_sources=None)
        assert doc is not None
        # Existing row gets the column default.
        assert doc["type"] == "documentation"
    finally:
        _kb.close()


def test_default_type_is_documentation(kb):
    """Stage 2 W2.1: documents land with type='documentation' when none supplied."""
    kb.upsert_document(
        "src:readme.md",
        "",
        {"source": "src", "file_path": "readme.md", "title": "README", "is_chunk": False},
    )

    doc = kb.get_document("src:readme.md", allowed_sources=None)
    assert doc is not None
    assert doc["type"] == "documentation"


def test_get_source_files_includes_type(kb):
    """Stage 2 W2.5: tree endpoint surfaces type so the webapp can render badges."""
    kb.upsert_document(
        "src:journal/today.md",
        "",
        {
            "source": "src",
            "file_path": "journal/today.md",
            "title": "Journal",
            "is_chunk": False,
            "type": "journal",
        },
    )
    rows = kb.get_source_files("src", allowed_sources=None)
    assert len(rows) == 1
    assert rows[0]["type"] == "journal"


def test_get_source_files_includes_line_count(kb):
    """Per-source table needs line_count derived from stored content."""
    kb.upsert_document(
        "src:docs/three.md",
        "line one\nline two\nline three",
        {
            "source": "src",
            "file_path": "docs/three.md",
            "title": "Three",
            "is_chunk": False,
        },
    )
    kb.upsert_document(
        "src:docs/empty.md",
        "",
        {
            "source": "src",
            "file_path": "docs/empty.md",
            "title": "Empty",
            "is_chunk": False,
        },
    )
    rows = {r["file_path"]: r for r in kb.get_source_files("src", allowed_sources=None)}
    assert rows["docs/three.md"]["line_count"] == 3
    assert rows["docs/empty.md"]["line_count"] == 0


def test_query_documents_exclude_types(kb):
    """Stage 2 W2.4: query_documents filters out rows whose type is excluded."""
    kb.upsert_document(
        "src:journal/today.md",
        "",
        {
            "source": "src",
            "file_path": "journal/today.md",
            "title": "Journal",
            "is_chunk": False,
            "type": "journal",
        },
    )
    kb.upsert_document(
        "src:README.md",
        "",
        {
            "source": "src",
            "file_path": "README.md",
            "title": "README",
            "is_chunk": False,
            "type": "documentation",
        },
    )

    docs = kb.query_documents(source="src", exclude_types=["journal"], allowed_sources=None)
    titles = {d["title"] for d in docs}
    assert titles == {"README"}

    # Sanity: with no exclude, both are returned.
    all_docs = kb.query_documents(source="src", allowed_sources=None)
    assert {d["title"] for d in all_docs} == {"Journal", "README"}


def test_search_exclude_types_bm25(kb):
    """Stage 2 W2.4: BM25 JOIN to documents respects exclude_types."""
    kb.upsert_document(
        "src:journal/note.md#chunk0",
        "Strava activity sync notes for today's ride",
        {
            "source": "src",
            "file_path": "journal/note.md",
            "title": "Journal",
            "chunk_index": 0,
            "total_chunks": 1,
            "is_chunk": True,
            "type": "journal",
        },
    )
    kb.upsert_document(
        "src:docs/strava.md#chunk0",
        "Strava integration documentation and setup",
        {
            "source": "src",
            "file_path": "docs/strava.md",
            "title": "Strava Docs",
            "chunk_index": 0,
            "total_chunks": 1,
            "is_chunk": True,
            "type": "documentation",
        },
    )

    # Excluding 'journal' should leave only the docs chunk.
    results = kb._bm25_search_chunks("strava", exclude_types=["journal"], allowed_sources=None)
    doc_ids = [r["doc_id"] for r in results]
    assert "src:docs/strava.md#chunk0" in doc_ids
    assert "src:journal/note.md#chunk0" not in doc_ids

    # Without the filter both should appear.
    all_results = kb._bm25_search_chunks("strava", allowed_sources=None)
    all_ids = {r["doc_id"] for r in all_results}
    assert all_ids == {"src:docs/strava.md#chunk0", "src:journal/note.md#chunk0"}


def test_search_exclude_types_dense(kb):
    """Stage 2 W2.4: Chroma where uses $nin on type."""
    kb.upsert_document(
        "src:notes.md#chunk0",
        "Quick reminder about laundry pickup",
        {
            "source": "src",
            "file_path": "notes.md",
            "title": "Notes",
            "chunk_index": 0,
            "total_chunks": 1,
            "is_chunk": True,
            "type": "not-docs",
        },
    )
    kb.upsert_document(
        "src:guide.md#chunk0",
        "Quick reference guide for laundry equipment",
        {
            "source": "src",
            "file_path": "guide.md",
            "title": "Guide",
            "chunk_index": 0,
            "total_chunks": 1,
            "is_chunk": True,
            "type": "documentation",
        },
    )

    results = kb._dense_search("laundry", exclude_types=["not-docs"], allowed_sources=None)
    doc_ids = {r["doc_id"] for r in results}
    assert "src:notes.md#chunk0" not in doc_ids
    assert "src:guide.md#chunk0" in doc_ids


def test_backfill_types_runs_when_hash_changes(kb, tmp_path):
    """Stage 2 W2.3: conditional backfill reclassifies on config change, not on restart.

    Sequence:
      1. Seed a few docs (default type 'documentation').
      2. Write a document-types.yml that promotes journal/* to 'journal'.
      3. First backfill reclassifies; second backfill no-ops; edited config
         triggers another reclassification.
    """
    from docserver.config import load_doc_types_config

    kb.upsert_document(
        "src:journal/2026-05-13.md",
        "",
        {
            "source": "src",
            "file_path": "journal/2026-05-13.md",
            "title": "Today",
            "is_chunk": False,
        },
    )
    kb.upsert_document(
        "src:README.md",
        "",
        {"source": "src", "file_path": "README.md", "title": "README", "is_chunk": False},
    )

    config_path = tmp_path / "document-types.yml"
    config_path.write_text(
        """
types: [documentation, journal]
fallback_type: documentation
global_rules:
  - pattern: "**/journal/**"
    type: journal
"""
    )
    cfg = load_doc_types_config(str(config_path))

    # First run: stored hash absent, so backfill fires and reclassifies the journal doc.
    updated = kb.backfill_types_if_needed(cfg, str(config_path))
    assert updated == 1
    journal_doc = kb.get_document("src:journal/2026-05-13.md", allowed_sources=None)
    readme_doc = kb.get_document("src:README.md", allowed_sources=None)
    assert journal_doc is not None
    assert readme_doc is not None
    assert journal_doc["type"] == "journal"
    assert readme_doc["type"] == "documentation"

    # Second run with the same config: hash matches, no work.
    updated_again = kb.backfill_types_if_needed(cfg, str(config_path))
    assert updated_again == 0

    # Edit the config so the readme is also classified as 'journal' — new hash,
    # backfill must run again.
    config_path.write_text(
        """
types: [documentation, journal]
fallback_type: journal
global_rules:
  - pattern: "**/journal/**"
    type: journal
"""
    )
    cfg2 = load_doc_types_config(str(config_path))
    updated_after_edit = kb.backfill_types_if_needed(cfg2, str(config_path))
    assert updated_after_edit == 1
    readme_doc_after = kb.get_document("src:README.md", allowed_sources=None)
    assert readme_doc_after is not None
    assert readme_doc_after["type"] == "journal"


def test_backfill_reclassifies_when_legacy_bare_sha_stored(kb, tmp_path):
    """Legacy ``meta.doc_types_hash`` values (bare SHA256, no version prefix)
    must trigger one more backfill so deployments built before the defaults
    change pick up the new baked-in rules on next startup.
    """
    import sqlite3

    from docserver.config import load_doc_types_config

    # Seed a doc whose path the (legacy) default rules wouldn't classify, but
    # which the new YAML does.
    kb.upsert_document(
        "src:journal/2026-05-18.md",
        "",
        {
            "source": "src",
            "file_path": "journal/2026-05-18.md",
            "title": "Today",
            "is_chunk": False,
        },
    )

    config_path = tmp_path / "document-types.yml"
    config_path.write_text(
        """
types: [documentation, journal]
fallback_type: documentation
global_rules:
  - pattern: "**/journal/**"
    type: journal
"""
    )
    cfg = load_doc_types_config(str(config_path))

    # Simulate a deployment that already ran a previous version of the backfill
    # and stored only the bare sha256 of the config file (no version prefix).
    import hashlib

    bare_sha = hashlib.sha256(config_path.read_bytes()).hexdigest()
    with closing(sqlite3.connect(kb._db_path)) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            ("doc_types_hash", bare_sha),
        )

    # First run after the upgrade: the combined hash differs from the bare
    # legacy hash, so backfill must run.
    updated = kb.backfill_types_if_needed(cfg, str(config_path))
    assert updated == 1
    journal_doc = kb.get_document("src:journal/2026-05-18.md", allowed_sources=None)
    assert journal_doc is not None
    assert journal_doc["type"] == "journal"

    # Second run with the same config short-circuits: the combined hash is
    # now stored.
    updated_again = kb.backfill_types_if_needed(cfg, str(config_path))
    assert updated_again == 0


def test_backfill_reclassifies_when_no_config_after_legacy_empty_hash(kb, tmp_path):
    """The missing-config path also forces one reclassification on upgrade.

    Pre-upgrade deployments without ``document-types.yml`` stored an empty
    string as the cache key. The new combined-hash form is ``v2:`` (version
    prefix only, empty sha), which differs from ``""`` — so the backfill
    fires once and applies the baked-in defaults.
    """
    import sqlite3

    kb.upsert_document(
        "src:journal/2026-05-18.md",
        "",
        {
            "source": "src",
            "file_path": "journal/2026-05-18.md",
            "title": "Today",
            "is_chunk": False,
        },
    )

    # Seed the legacy empty-string sentinel.
    with closing(sqlite3.connect(kb._db_path)) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            ("doc_types_hash", ""),
        )

    from docserver.config import DocTypesConfig

    missing_path = str(tmp_path / "absent.yml")
    cfg = DocTypesConfig()  # baked-in defaults

    updated = kb.backfill_types_if_needed(cfg, missing_path)
    assert updated == 1
    journal_doc = kb.get_document("src:journal/2026-05-18.md", allowed_sources=None)
    assert journal_doc is not None
    assert journal_doc["type"] == "journal"

    # And idempotent on the second call.
    assert kb.backfill_types_if_needed(cfg, missing_path) == 0


def test_meta_table_exists(kb):
    """Stage 2 W2.1: meta key/value table is available for W2.3's hash bookkeeping."""
    import sqlite3

    with closing(sqlite3.connect(kb._db_path)) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            ("doc_types_hash", "abc123"),
        )
        row = conn.execute("SELECT value FROM meta WHERE key = ?", ("doc_types_hash",)).fetchone()
    assert row is not None
    assert row[0] == "abc123"


def test_upsert_chunk_and_search(kb):
    kb.upsert_document(
        "src:readme.md#chunk0",
        "This document describes the home server architecture and network setup.",
        {
            "source": "src",
            "file_path": "readme.md",
            "title": "README",
            "chunk_index": 0,
            "total_chunks": 1,
            "is_chunk": True,
        },
    )

    results = kb.search("home server network", allowed_sources=None)
    assert len(results) >= 1
    assert "home server" in results[0]["content"].lower()


def test_delete_document(kb):
    kb.upsert_document(
        "src:test.md",
        "",
        {"source": "src", "file_path": "test.md", "is_chunk": False},
    )
    kb.delete_document("src:test.md")
    assert kb.get_document("src:test.md", allowed_sources=None) is None


def test_get_all_doc_ids_for_source(kb):
    kb.upsert_document("a:one.md", "", {"source": "a", "file_path": "one.md", "is_chunk": False})
    kb.upsert_document("a:two.md", "", {"source": "a", "file_path": "two.md", "is_chunk": False})
    kb.upsert_document(
        "b:three.md", "", {"source": "b", "file_path": "three.md", "is_chunk": False}
    )

    ids = kb.get_all_doc_ids_for_source("a")
    assert ids == {"a:one.md", "a:two.md"}


def test_query_documents_filters_chunks(kb):
    kb.upsert_document(
        "src:doc.md",
        "",
        {"source": "src", "file_path": "doc.md", "title": "Doc", "is_chunk": False},
    )
    kb.upsert_document(
        "src:doc.md#chunk0",
        "content",
        {
            "source": "src",
            "file_path": "doc.md",
            "title": "Doc",
            "chunk_index": 0,
            "is_chunk": True,
        },
    )

    docs = kb.query_documents(source="src", allowed_sources=None)
    assert len(docs) == 1
    assert docs[0]["doc_id"] == "src:doc.md"


def test_get_sources_summary(kb):
    kb.upsert_document("src:a.md", "", {"source": "src", "file_path": "a.md", "is_chunk": False})
    kb.upsert_document(
        "src:a.md#chunk0",
        "text",
        {"source": "src", "file_path": "a.md", "chunk_index": 0, "is_chunk": True},
    )

    summary = kb.get_sources_summary(allowed_sources=None)
    assert len(summary) == 1
    assert summary[0]["source"] == "src"
    assert summary[0]["file_count"] == 1
    assert summary[0]["chunk_count"] == 1


def test_get_source_files_returns_only_parents(kb):
    kb.upsert_document(
        "src:a.md",
        "",
        {"source": "src", "file_path": "a.md", "title": "A", "is_chunk": False},
    )
    kb.upsert_document(
        "src:a.md#chunk0",
        "text",
        {
            "source": "src",
            "file_path": "a.md",
            "title": "A",
            "chunk_index": 0,
            "is_chunk": True,
        },
    )

    files = kb.get_source_files("src", allowed_sources=None)
    assert [f["doc_id"] for f in files] == ["src:a.md"]
    assert files[0]["file_path"] == "a.md"
    assert files[0]["title"] == "A"


def test_get_source_files_filters_by_source(kb):
    kb.upsert_document(
        "a:one.md",
        "",
        {"source": "a", "file_path": "one.md", "is_chunk": False},
    )
    kb.upsert_document(
        "a:two.md",
        "",
        {"source": "a", "file_path": "two.md", "is_chunk": False},
    )
    kb.upsert_document(
        "b:three.md",
        "",
        {"source": "b", "file_path": "three.md", "is_chunk": False},
    )

    files = kb.get_source_files("a", allowed_sources=None)
    assert [f["file_path"] for f in files] == ["one.md", "two.md"]

    files_b = kb.get_source_files("b", allowed_sources=None)
    assert [f["file_path"] for f in files_b] == ["three.md"]

    files_missing = kb.get_source_files("nonexistent", allowed_sources=None)
    assert files_missing == []


def test_get_source_files_ordered_by_file_path(kb):
    # Insert out of order; result should be sorted alphabetically by file_path.
    kb.upsert_document(
        "src:zeta.md",
        "",
        {"source": "src", "file_path": "zeta.md", "is_chunk": False},
    )
    kb.upsert_document(
        "src:alpha.md",
        "",
        {"source": "src", "file_path": "alpha.md", "is_chunk": False},
    )
    kb.upsert_document(
        "src:docs/nested.md",
        "",
        {"source": "src", "file_path": "docs/nested.md", "is_chunk": False},
    )

    files = kb.get_source_files("src", allowed_sources=None)
    assert [f["file_path"] for f in files] == ["alpha.md", "docs/nested.md", "zeta.md"]


def test_search_with_source_filter(kb):
    kb.upsert_document(
        "a:doc.md#chunk0",
        "Python programming guide",
        {
            "source": "a",
            "file_path": "doc.md",
            "title": "Guide",
            "chunk_index": 0,
            "is_chunk": True,
        },
    )
    kb.upsert_document(
        "b:doc.md#chunk0",
        "Python programming tutorial",
        {
            "source": "b",
            "file_path": "doc.md",
            "title": "Tutorial",
            "chunk_index": 0,
            "is_chunk": True,
        },
    )

    results = kb.search("python programming", source_filter="a", allowed_sources=None)
    assert all(r["metadata"]["source"] == "a" for r in results)


def test_query_documents_file_path_contains(kb):
    """query_documents should filter by substring in file_path."""
    kb.upsert_document(
        "src:networking/ports.md",
        "",
        {"source": "src", "file_path": "networking/ports.md", "title": "Ports", "is_chunk": False},
    )
    kb.upsert_document(
        "src:storage/disks.md",
        "",
        {"source": "src", "file_path": "storage/disks.md", "title": "Disks", "is_chunk": False},
    )

    docs = kb.query_documents(file_path_contains="networking", allowed_sources=None)
    assert len(docs) == 1
    assert docs[0]["file_path"] == "networking/ports.md"


def test_query_documents_created_before(kb):
    """query_documents should filter by created_before date."""
    kb.upsert_document(
        "src:old.md",
        "",
        {
            "source": "src",
            "file_path": "old.md",
            "title": "Old",
            "is_chunk": False,
            "created_at": "2024-01-01T00:00:00",
        },
    )
    kb.upsert_document(
        "src:new.md",
        "",
        {
            "source": "src",
            "file_path": "new.md",
            "title": "New",
            "is_chunk": False,
            "created_at": "2025-06-01T00:00:00",
        },
    )

    docs = kb.query_documents(created_before="2025-01-01", allowed_sources=None)
    assert len(docs) == 1
    assert docs[0]["doc_id"] == "src:old.md"


def test_query_documents_combined_filters(kb):
    """query_documents should support combining multiple filters."""
    kb.upsert_document(
        "alpha:docs/setup.md",
        "",
        {
            "source": "alpha",
            "file_path": "docs/setup.md",
            "title": "Setup",
            "is_chunk": False,
            "created_at": "2024-06-01T00:00:00",
        },
    )
    kb.upsert_document(
        "alpha:docs/deploy.md",
        "",
        {
            "source": "alpha",
            "file_path": "docs/deploy.md",
            "title": "Deploy",
            "is_chunk": False,
            "created_at": "2025-06-01T00:00:00",
        },
    )
    kb.upsert_document(
        "beta:docs/setup.md",
        "",
        {
            "source": "beta",
            "file_path": "docs/setup.md",
            "title": "Setup",
            "is_chunk": False,
            "created_at": "2024-06-01T00:00:00",
        },
    )

    docs = kb.query_documents(
        source="alpha",
        file_path_contains="setup",
        created_before="2025-01-01",
        allowed_sources=None,
    )
    assert len(docs) == 1
    assert docs[0]["doc_id"] == "alpha:docs/setup.md"


def test_get_indexed_content_hashes(kb):
    """get_indexed_content_hashes should return hash for parent docs only."""
    kb.upsert_document(
        "src:a.md",
        "",
        {"source": "src", "file_path": "a.md", "is_chunk": False, "content_hash": "aaa111"},
    )
    kb.upsert_document(
        "src:a.md#chunk0",
        "content",
        {
            "source": "src",
            "file_path": "a.md",
            "chunk_index": 0,
            "is_chunk": True,
            "content_hash": "",
        },
    )
    kb.upsert_document(
        "src:b.md",
        "",
        {"source": "src", "file_path": "b.md", "is_chunk": False, "content_hash": "bbb222"},
    )

    hashes = kb.get_indexed_content_hashes("src")
    assert hashes == {
        "src:a.md": "aaa111",
        "src:b.md": "bbb222",
    }


def test_get_indexed_content_hashes_empty_source(kb):
    """Empty source should return empty dict."""
    assert kb.get_indexed_content_hashes("nonexistent") == {}


def test_get_indexed_content_hashes_ignores_other_sources(kb):
    """Should only return hashes for the requested source."""
    kb.upsert_document(
        "a:doc.md",
        "",
        {"source": "a", "file_path": "doc.md", "is_chunk": False, "content_hash": "aaa"},
    )
    kb.upsert_document(
        "b:doc.md",
        "",
        {"source": "b", "file_path": "doc.md", "is_chunk": False, "content_hash": "bbb"},
    )
    hashes = kb.get_indexed_content_hashes("a")
    assert "a:doc.md" in hashes
    assert "b:doc.md" not in hashes


def test_get_all_source_names(kb):
    """get_all_source_names should return all distinct sources in the KB."""
    assert kb.get_all_source_names() == set()

    kb.upsert_document("a:doc.md", "", {"source": "a", "file_path": "doc.md", "is_chunk": False})
    kb.upsert_document("b:doc.md", "", {"source": "b", "file_path": "doc.md", "is_chunk": False})

    assert kb.get_all_source_names() == {"a", "b"}


def test_rename_source(kb):
    """rename_source should update doc_ids, source column, and ChromaDB entries."""
    # Insert parent + chunk under old name
    kb.upsert_document(
        "old-name:readme.md",
        "",
        {"source": "old-name", "file_path": "readme.md", "title": "README", "is_chunk": False},
    )
    kb.upsert_document(
        "old-name:readme.md#chunk0",
        "Some documentation content about the project.",
        {
            "source": "old-name",
            "file_path": "readme.md",
            "title": "README",
            "chunk_index": 0,
            "total_chunks": 1,
            "is_chunk": True,
        },
    )

    count = kb.rename_source("old-name", "new-name")
    assert count == 2

    # Old IDs should be gone
    assert kb.get_document("old-name:readme.md", allowed_sources=None) is None
    assert kb.get_document("old-name:readme.md#chunk0", allowed_sources=None) is None
    assert kb.get_all_doc_ids_for_source("old-name") == set()

    # New IDs should exist with updated source
    doc = kb.get_document("new-name:readme.md", allowed_sources=None)
    assert doc is not None
    assert doc["source"] == "new-name"

    chunk = kb.get_document("new-name:readme.md#chunk0", allowed_sources=None)
    assert chunk is not None
    assert chunk["source"] == "new-name"

    # ChromaDB search should find the chunk under the new source
    results = kb.search("documentation project", source_filter="new-name", allowed_sources=None)
    assert len(results) >= 1
    assert results[0]["metadata"]["source"] == "new-name"


def test_rename_source_empty(kb):
    """rename_source on a nonexistent source should return 0."""
    assert kb.rename_source("nonexistent", "new") == 0


def test_get_document_tree(kb):
    """get_document_tree should organize docs by source and category."""
    kb.upsert_document(
        "alpha:docs/setup.md",
        "",
        {"source": "alpha", "file_path": "docs/setup.md", "title": "Setup", "is_chunk": False},
    )
    kb.upsert_document(
        "alpha:journal/250101-init.md",
        "",
        {
            "source": "alpha",
            "file_path": "journal/250101-init.md",
            "title": "Init",
            "is_chunk": False,
            "created_at": "2025-01-01T00:00:00",
        },
    )
    kb.upsert_document(
        "beta:docs/readme.md",
        "",
        {"source": "beta", "file_path": "docs/readme.md", "title": "README", "is_chunk": False},
    )
    # Chunks should be excluded
    kb.upsert_document(
        "alpha:docs/setup.md#chunk0",
        "content",
        {"source": "alpha", "file_path": "docs/setup.md", "chunk_index": 0, "is_chunk": True},
    )

    tree = kb.get_document_tree(allowed_sources=None)
    assert len(tree) == 2
    assert tree[0]["source"] == "alpha"
    assert len(tree[0]["root_docs"]) == 0
    assert len(tree[0]["docs"]) == 1
    assert len(tree[0]["journal"]) == 1
    assert tree[0]["docs"][0]["title"] == "Setup"
    assert tree[0]["journal"][0]["title"] == "Init"
    assert len(tree[0]["engineering_team"]) == 0
    assert tree[1]["source"] == "beta"
    assert len(tree[1]["docs"]) == 1


def test_get_document_tree_engineering_team(kb):
    """Files under .engineering-team/ should appear in engineering_team category."""
    kb.upsert_document(
        "proj:.engineering-team/analysis.md",
        "",
        {
            "source": "proj",
            "file_path": ".engineering-team/analysis.md",
            "title": "Analysis",
            "is_chunk": False,
        },
    )
    kb.upsert_document(
        "proj:docs/guide.md",
        "",
        {"source": "proj", "file_path": "docs/guide.md", "title": "Guide", "is_chunk": False},
    )

    tree = kb.get_document_tree(allowed_sources=None)
    assert len(tree) == 1
    src = tree[0]
    assert len(src["engineering_team"]) == 1
    assert src["engineering_team"][0]["title"] == "Analysis"
    assert len(src["docs"]) == 1


def test_get_document_tree_root_docs(kb):
    """Root-level files (no directory) should appear in root_docs category."""
    kb.upsert_document(
        "proj:README.md",
        "",
        {"source": "proj", "file_path": "README.md", "title": "Project README", "is_chunk": False},
    )
    kb.upsert_document(
        "proj:docs/guide.md",
        "",
        {"source": "proj", "file_path": "docs/guide.md", "title": "Guide", "is_chunk": False},
    )
    kb.upsert_document(
        "proj:journal/250301-entry.md",
        "",
        {
            "source": "proj",
            "file_path": "journal/250301-entry.md",
            "title": "Entry",
            "is_chunk": False,
            "created_at": "2025-03-01T00:00:00",
        },
    )

    tree = kb.get_document_tree(allowed_sources=None)
    assert len(tree) == 1
    src = tree[0]
    assert src["source"] == "proj"
    assert len(src["root_docs"]) == 1
    assert src["root_docs"][0]["title"] == "Project README"
    assert len(src["docs"]) == 1
    assert len(src["journal"]) == 1


def test_get_document_tree_pdf_category(kb):
    """PDF files should appear in the 'pdf' category regardless of directory."""
    kb.upsert_document(
        "proj:docs/report.pdf",
        "",
        {"source": "proj", "file_path": "docs/report.pdf", "title": "report", "is_chunk": False},
    )
    kb.upsert_document(
        "proj:manual.pdf",
        "",
        {"source": "proj", "file_path": "manual.pdf", "title": "manual", "is_chunk": False},
    )
    kb.upsert_document(
        "proj:docs/guide.md",
        "",
        {"source": "proj", "file_path": "docs/guide.md", "title": "Guide", "is_chunk": False},
    )

    tree = kb.get_document_tree(allowed_sources=None)
    assert len(tree) == 1
    src = tree[0]
    assert len(src["pdf"]) == 2
    assert {d["title"] for d in src["pdf"]} == {"report", "manual"}
    # The markdown file should be in docs, not pdf
    assert len(src["docs"]) == 1
    assert src["docs"][0]["title"] == "Guide"


def test_get_document_tree_skills_category(kb):
    """Files under a skills/ directory should appear in the 'skills' category."""
    kb.upsert_document(
        "nanoclaw:container/skills/weather/skill.md",
        "",
        {
            "source": "nanoclaw",
            "file_path": "container/skills/weather/skill.md",
            "title": "Weather Skill",
            "is_chunk": False,
        },
    )
    kb.upsert_document(
        "nanoclaw:container/skills/calendar/skill.md",
        "",
        {
            "source": "nanoclaw",
            "file_path": "container/skills/calendar/skill.md",
            "title": "Calendar Skill",
            "is_chunk": False,
        },
    )
    kb.upsert_document(
        "nanoclaw:docs/guide.md",
        "",
        {"source": "nanoclaw", "file_path": "docs/guide.md", "title": "Guide", "is_chunk": False},
    )

    tree = kb.get_document_tree(allowed_sources=None)
    assert len(tree) == 1
    src = tree[0]
    assert len(src["skills"]) == 2
    assert {d["title"] for d in src["skills"]} == {"Weather Skill", "Calendar Skill"}
    # Skills should be sorted alphabetically by title
    assert src["skills"][0]["title"] == "Calendar Skill"
    assert src["skills"][1]["title"] == "Weather Skill"
    # The markdown file should be in docs, not skills
    assert len(src["docs"]) == 1


def test_get_document_tree_runbooks_category(kb):
    """Files under runbooks/ should appear in the 'runbooks' category."""
    kb.upsert_document(
        "nanoclaw:runbooks/deploy-guide.md",
        "",
        {
            "source": "nanoclaw",
            "file_path": "runbooks/deploy-guide.md",
            "title": "Deploy Guide",
            "is_chunk": False,
        },
    )
    kb.upsert_document(
        "nanoclaw:runbooks/incident-response.md",
        "",
        {
            "source": "nanoclaw",
            "file_path": "runbooks/incident-response.md",
            "title": "Incident Response",
            "is_chunk": False,
        },
    )
    kb.upsert_document(
        "nanoclaw:docs/readme.md",
        "",
        {
            "source": "nanoclaw",
            "file_path": "docs/readme.md",
            "title": "README",
            "is_chunk": False,
        },
    )

    tree = kb.get_document_tree(allowed_sources=None)
    assert len(tree) == 1
    src = tree[0]
    assert len(src["runbooks"]) == 2
    assert {d["title"] for d in src["runbooks"]} == {"Deploy Guide", "Incident Response"}
    # Runbooks should be sorted alphabetically by title
    assert src["runbooks"][0]["title"] == "Deploy Guide"
    # The markdown file should be in docs, not runbooks
    assert len(src["docs"]) == 1


def test_get_full_document_reassembles_chunks(kb):
    """get_full_document should reassemble content from chunks for parent docs."""
    kb.upsert_document(
        "src:guide.md",
        "",
        {"source": "src", "file_path": "guide.md", "title": "Guide", "is_chunk": False},
    )
    kb.upsert_document(
        "src:guide.md#chunk0",
        "First chunk content",
        {
            "source": "src",
            "file_path": "guide.md",
            "title": "Guide",
            "chunk_index": 0,
            "total_chunks": 2,
            "is_chunk": True,
        },
    )
    kb.upsert_document(
        "src:guide.md#chunk1",
        "Second chunk content",
        {
            "source": "src",
            "file_path": "guide.md",
            "title": "Guide",
            "chunk_index": 1,
            "total_chunks": 2,
            "is_chunk": True,
        },
    )

    # get_document returns empty content for parent
    raw = kb.get_document("src:guide.md", allowed_sources=None)
    assert raw is not None
    assert raw["content"] == ""

    # get_full_document reassembles from chunks
    full = kb.get_full_document("src:guide.md", allowed_sources=None)
    assert full is not None
    assert "First chunk content" in full["content"]
    assert "Second chunk content" in full["content"]
    assert full["content"].index("First") < full["content"].index("Second")


def test_get_full_document_not_found(kb):
    """get_full_document should return None for nonexistent doc."""
    assert kb.get_full_document("nonexistent:doc.md", allowed_sources=None) is None


def test_search_documents_deduplicates(kb):
    """search_documents should deduplicate chunks to parent docs."""
    kb.upsert_document(
        "src:guide.md",
        "Full guide content about Python programming",
        {"source": "src", "file_path": "guide.md", "title": "Guide", "is_chunk": False},
    )
    kb.upsert_document(
        "src:guide.md#chunk0",
        "Python programming basics and fundamentals",
        {
            "source": "src",
            "file_path": "guide.md",
            "title": "Guide",
            "chunk_index": 0,
            "total_chunks": 2,
            "is_chunk": True,
        },
    )
    kb.upsert_document(
        "src:guide.md#chunk1",
        "Advanced Python programming patterns",
        {
            "source": "src",
            "file_path": "guide.md",
            "title": "Guide",
            "chunk_index": 1,
            "total_chunks": 2,
            "is_chunk": True,
        },
    )

    results = kb.search_documents("Python programming", allowed_sources=None)
    # Should only get one result (the parent doc), not two chunk hits
    parent_ids = [r["doc_id"] for r in results]
    assert parent_ids.count("src:guide.md") == 1


def test_delete_source_documents(kb):
    """delete_source_documents should remove only the targeted source's docs."""
    # Upsert docs for two sources
    kb.upsert_document(
        "alpha:one.md", "", {"source": "alpha", "file_path": "one.md", "is_chunk": False}
    )
    kb.upsert_document(
        "alpha:one.md#chunk0",
        "Alpha content here",
        {"source": "alpha", "file_path": "one.md", "chunk_index": 0, "is_chunk": True},
    )
    kb.upsert_document(
        "beta:two.md", "", {"source": "beta", "file_path": "two.md", "is_chunk": False}
    )
    kb.upsert_document(
        "beta:two.md#chunk0",
        "Beta content here",
        {"source": "beta", "file_path": "two.md", "chunk_index": 0, "is_chunk": True},
    )

    # Delete alpha
    count = kb.delete_source_documents("alpha")
    assert count == 2  # parent + chunk

    # Alpha should be gone
    assert kb.get_all_doc_ids_for_source("alpha") == set()
    assert kb.get_document("alpha:one.md", allowed_sources=None) is None

    # Beta should remain
    assert kb.get_all_doc_ids_for_source("beta") == {"beta:two.md", "beta:two.md#chunk0"}
    assert kb.get_document("beta:two.md", allowed_sources=None) is not None


# ---------------------------------------------------------------------------
# Batch upsert tests
# ---------------------------------------------------------------------------


def test_upsert_documents_batch_sqlite_and_chroma(kb):
    """Batch upsert stores parent in SQLite and chunks in both SQLite + ChromaDB."""
    items = [
        (
            "src:doc.md",
            "Full document content",
            {
                "source": "src",
                "file_path": "doc.md",
                "title": "Doc",
                "is_chunk": False,
                "content_hash": "abc123",
            },
        ),
        (
            "src:doc.md#chunk0",
            "First chunk about home server networking and architecture.",
            {
                "source": "src",
                "file_path": "doc.md",
                "title": "Doc",
                "chunk_index": 0,
                "total_chunks": 2,
                "is_chunk": True,
                "section_path": "Setup",
            },
        ),
        (
            "src:doc.md#chunk1",
            "Second chunk about firewall configuration and port forwarding.",
            {
                "source": "src",
                "file_path": "doc.md",
                "title": "Doc",
                "chunk_index": 1,
                "total_chunks": 2,
                "is_chunk": True,
                "section_path": "Setup > Firewall",
            },
        ),
    ]

    kb.upsert_documents_batch(items)

    # All three should be in SQLite.
    assert kb.get_document("src:doc.md", allowed_sources=None) is not None
    assert kb.get_document("src:doc.md#chunk0", allowed_sources=None) is not None
    assert kb.get_document("src:doc.md#chunk1", allowed_sources=None) is not None

    # Chunks should be searchable in ChromaDB.
    results = kb.search("firewall port", allowed_sources=None)
    assert len(results) >= 1
    assert any("firewall" in r["content"].lower() for r in results)


def test_upsert_documents_batch_empty(kb):
    """Batch upsert with an empty list is a no-op."""
    kb.upsert_documents_batch([])
    assert kb.get_sources_summary(allowed_sources=None) == []


def test_upsert_documents_batch_replaces_existing(kb):
    """Batch upsert replaces existing docs (INSERT OR REPLACE)."""
    kb.upsert_document(
        "src:readme.md",
        "Old content",
        {"source": "src", "file_path": "readme.md", "title": "Old", "is_chunk": False},
    )

    kb.upsert_documents_batch(
        [
            (
                "src:readme.md",
                "New content",
                {"source": "src", "file_path": "readme.md", "title": "New", "is_chunk": False},
            ),
        ]
    )

    doc = kb.get_document("src:readme.md", allowed_sources=None)
    assert doc["title"] == "New"
    assert doc["content"] == "New content"


# ---------------------------------------------------------------------------
# Hybrid L1 search: BM25 (FTS5) + dense (ChromaDB) + RRF fusion
# ---------------------------------------------------------------------------


def test_bm25_finds_rare_token(kb):
    """BM25 leg surfaces a rare named entity that dense search would miss.

    Reproduces the strava failure mode that motivated the hybrid pipeline:
    a chunk literally containing "strava" wins over a semantically-adjacent
    chunk that never says the word.
    """
    kb.upsert_document(
        "src:strava.md#chunk0",
        "Imported a Strava activity for tracking the cycling commute.",
        {
            "source": "src",
            "file_path": "strava.md",
            "title": "Strava import",
            "chunk_index": 0,
            "total_chunks": 1,
            "is_chunk": True,
        },
    )
    kb.upsert_document(
        "src:webapp.md#chunk0",
        "Vue 3 frontend for the journal analysis tool with OCR correction.",
        {
            "source": "src",
            "file_path": "webapp.md",
            "title": "Webapp",
            "chunk_index": 0,
            "total_chunks": 1,
            "is_chunk": True,
        },
    )

    results = kb._bm25_search_chunks("strava", allowed_sources=None)
    assert results, "BM25 should return at least one result for 'strava'"
    assert results[0]["doc_id"] == "src:strava.md#chunk0"
    assert "strava" in results[0]["content"].lower()


def test_bm25_title_match(kb):
    """BM25 weights title heavily so title-only matches still surface."""
    kb.upsert_document(
        "src:doc.md#chunk0",
        "This text is entirely about gardening and flowers.",
        {
            "source": "src",
            "file_path": "doc.md",
            "title": "Kubernetes Cluster Setup",
            "chunk_index": 0,
            "total_chunks": 1,
            "is_chunk": True,
        },
    )

    results = kb._bm25_search_chunks("Kubernetes", allowed_sources=None)
    assert len(results) == 1
    assert results[0]["doc_id"] == "src:doc.md#chunk0"


def test_bm25_source_filter(kb):
    """BM25 leg respects source_filter."""
    for src in ("alpha", "beta"):
        kb.upsert_document(
            f"{src}:doc.md#chunk0",
            "Identical content about Docker networking.",
            {
                "source": src,
                "file_path": "doc.md",
                "title": "Docker",
                "chunk_index": 0,
                "is_chunk": True,
            },
        )

    results = kb._bm25_search_chunks("Docker", source_filter="alpha", allowed_sources=None)
    assert len(results) == 1
    assert results[0]["metadata"]["source"] == "alpha"


def test_bm25_query_sanitization_no_syntax_error(kb):
    """Raw user queries with FTS5 operators must not raise."""
    kb.upsert_document(
        "src:doc.md#chunk0",
        "Some content about foo and bar.",
        {
            "source": "src",
            "file_path": "doc.md",
            "title": "Doc",
            "chunk_index": 0,
            "is_chunk": True,
        },
    )

    # None of these should raise.
    _ = kb._bm25_search_chunks('"foo*bar"', allowed_sources=None)
    _ = kb._bm25_search_chunks("(unclosed paren", allowed_sources=None)
    _ = kb._bm25_search_chunks("-leading-minus", allowed_sources=None)
    _ = kb._bm25_search_chunks("", allowed_sources=None)  # empty query
    _ = kb._bm25_search_chunks("   ", allowed_sources=None)  # whitespace-only


def test_delete_propagates_to_fts(kb):
    """Deleting a chunk removes it from the FTS index."""
    kb.upsert_document(
        "src:doc.md#chunk0",
        "Unique zxqwerty content for finding.",
        {
            "source": "src",
            "file_path": "doc.md",
            "title": "Doc",
            "chunk_index": 0,
            "is_chunk": True,
        },
    )
    assert kb._bm25_search_chunks("zxqwerty", allowed_sources=None), (
        "BM25 should find the chunk before delete"
    )

    kb.delete_document("src:doc.md#chunk0")
    assert kb._bm25_search_chunks("zxqwerty", allowed_sources=None) == [], (
        "BM25 should not find chunk after delete"
    )


def test_delete_source_propagates_to_fts(kb):
    """Deleting a source removes its chunks from FTS."""
    kb.upsert_document(
        "alpha:doc.md#chunk0",
        "Unique zxqwerty content.",
        {
            "source": "alpha",
            "file_path": "doc.md",
            "title": "Doc",
            "chunk_index": 0,
            "is_chunk": True,
        },
    )
    kb.upsert_document(
        "beta:doc.md#chunk0",
        "Unique zxqwerty content.",
        {
            "source": "beta",
            "file_path": "doc.md",
            "title": "Doc",
            "chunk_index": 0,
            "is_chunk": True,
        },
    )

    kb.delete_source_documents("alpha")

    results = kb._bm25_search_chunks("zxqwerty", allowed_sources=None)
    sources_returned = {str(r["metadata"]["source"]) for r in results}
    assert sources_returned == {"beta"}


def test_fts_backfill_on_existing_db(tmp_path):
    """A chunks_fts table that starts empty is backfilled from documents on init."""
    kb_dir = tmp_path / "data"
    kb1 = KnowledgeBase(str(kb_dir))
    kb1.upsert_document(
        "src:doc.md#chunk0",
        "Unique zxqwerty token in the chunk body.",
        {
            "source": "src",
            "file_path": "doc.md",
            "title": "Doc",
            "chunk_index": 0,
            "is_chunk": True,
        },
    )
    kb1.close()

    # Wipe FTS to simulate a pre-FTS database, then re-init.
    import sqlite3

    with closing(sqlite3.connect(str(kb_dir / "documents.db"))) as conn, conn:
        _ = conn.execute("DELETE FROM chunks_fts")

    kb2 = KnowledgeBase(str(kb_dir))
    try:
        results = kb2._bm25_search_chunks("zxqwerty", allowed_sources=None)
        assert len(results) == 1
        assert results[0]["doc_id"] == "src:doc.md#chunk0"
    finally:
        kb2.close()


def test_rrf_fuse_math():
    """RRF score = sum(1/(k+rank)) across lists; sorted descending."""
    a: list = [
        {"doc_id": "x", "content": "", "metadata": {}, "score": 0.0},
        {"doc_id": "y", "content": "", "metadata": {}, "score": 0.0},
    ]
    b: list = [
        {"doc_id": "y", "content": "", "metadata": {}, "score": 0.0},
        {"doc_id": "z", "content": "", "metadata": {}, "score": 0.0},
    ]
    fused = KnowledgeBase._rrf_fuse([a, b], k=60)

    expected = {
        "x": 1 / 61,  # rank 1 in a only
        "y": 1 / 61 + 1 / 62,  # rank 1 in b, rank 2 in a
        "z": 1 / 62,  # rank 2 in b only
    }
    got = dict(fused)
    for doc_id, score in expected.items():
        assert got[doc_id] == pytest.approx(score)

    # y appears in both lists so should rank first; z and x are close.
    assert fused[0][0] == "y"


def test_search_documents_strava_reproduction(kb):
    """Headline acceptance test: q='strava' with a misleading semantic neighbour.

    Reproduces the prod bug where pure-vector search ranked a CLAUDE.md-like
    doc above the actual strava-mentioning chunk. After the hybrid pipeline,
    the strava doc must be top-ranked.
    """
    # Decoy: a CLAUDE.md-like parent + chunk that is semantically near
    # journal/fitness queries but never says "strava".
    kb.upsert_document(
        "journal:CLAUDE.md",
        "",
        {
            "source": "journal",
            "file_path": "CLAUDE.md",
            "title": "Journal Webapp",
            "is_chunk": False,
        },
    )
    kb.upsert_document(
        "journal:CLAUDE.md#chunk0",
        "Vue 3 frontend for the Journal Analysis Tool. Displays journal "
        "entries, enables OCR correction, and will include dashboards.",
        {
            "source": "journal",
            "file_path": "CLAUDE.md",
            "title": "Journal Webapp",
            "chunk_index": 0,
            "total_chunks": 1,
            "is_chunk": True,
        },
    )
    # Real answer: a journal entry that literally mentions Strava.
    kb.upsert_document(
        "journal:journal/strava-import.md",
        "",
        {
            "source": "journal",
            "file_path": "journal/strava-import.md",
            "title": "Strava import",
            "is_chunk": False,
        },
    )
    kb.upsert_document(
        "journal:journal/strava-import.md#chunk0",
        "Imported a Strava activity for the morning cycling commute. The "
        "OAuth refresh flow is now wired up and the activity stream "
        "deduplicates against existing rides.",
        {
            "source": "journal",
            "file_path": "journal/strava-import.md",
            "title": "Strava import",
            "chunk_index": 0,
            "total_chunks": 1,
            "is_chunk": True,
        },
    )

    results = kb.search_documents("strava", source_filter="journal", allowed_sources=None)
    assert results, "search_documents should return at least one hit"
    assert results[0]["doc_id"] == "journal:journal/strava-import.md", (
        f"Top result should be the strava doc, got {results[0]['doc_id']}"
    )


# ------------------------------------------------------------------
# Source status tracking
# ------------------------------------------------------------------


def test_update_source_check_success(kb):
    """Successful check sets last_checked and clears errors."""
    kb.update_source_check("src")
    statuses = kb.get_source_statuses()
    assert "src" in statuses
    assert statuses["src"]["last_checked"] is not None
    assert statuses["src"]["last_error"] is None
    assert statuses["src"]["consecutive_failures"] == 0


def test_update_source_check_failure(kb):
    """Failed check records error and increments consecutive_failures."""
    kb.update_source_check("src", error="git fetch failed")
    statuses = kb.get_source_statuses()
    assert statuses["src"]["last_error"] == "git fetch failed"
    assert statuses["src"]["last_error_at"] is not None
    assert statuses["src"]["consecutive_failures"] == 1


def test_update_source_check_consecutive_failures(kb):
    """Multiple failures increment the counter."""
    kb.update_source_check("src", error="fail 1")
    kb.update_source_check("src", error="fail 2")
    kb.update_source_check("src", error="fail 3")
    statuses = kb.get_source_statuses()
    assert statuses["src"]["consecutive_failures"] == 3


def test_update_source_check_success_resets_failures(kb):
    """A success after failures resets the counter and clears the error."""
    kb.update_source_check("src", error="fail 1")
    kb.update_source_check("src", error="fail 2")
    kb.update_source_check("src")
    statuses = kb.get_source_statuses()
    assert statuses["src"]["consecutive_failures"] == 0
    assert statuses["src"]["last_error"] is None
    assert statuses["src"]["last_error_at"] is None
    assert statuses["src"]["last_checked"] is not None


def test_get_source_statuses_empty(kb):
    """Returns empty dict when no status records exist."""
    statuses = kb.get_source_statuses()
    assert statuses == {}


def test_get_source_statuses_multiple_sources(kb):
    """Returns status for each tracked source."""
    kb.update_source_check("src-a")
    kb.update_source_check("src-b", error="timeout")
    statuses = kb.get_source_statuses()
    assert len(statuses) == 2
    assert statuses["src-a"]["consecutive_failures"] == 0
    assert statuses["src-b"]["consecutive_failures"] == 1


def test_unload_embedding_model_delegates_to_ef(kb):
    """unload_embedding_model should delegate to the embedding function's unload()."""
    with patch.object(kb._embedding_fn, "unload", return_value=True) as mock:
        result = kb.unload_embedding_model()
    mock.assert_called_once()
    assert result is True


def test_kb_uses_http_client_when_chroma_host_set(tmp_path, monkeypatch):
    """When chroma_host is set, KnowledgeBase should construct an HttpClient
    instead of a PersistentClient. The HttpClient is mocked so the test
    does not require a running Chroma server."""
    from unittest.mock import MagicMock

    from docserver.knowledge_base import KnowledgeBase

    fake_collection = MagicMock()
    fake_client = MagicMock()
    fake_client.get_or_create_collection.return_value = fake_collection
    monkeypatch.setattr(
        "docserver.knowledge_base.chromadb.HttpClient",
        MagicMock(return_value=fake_client),
    )
    # PersistentClient should NOT be called in this branch.
    pclient = MagicMock()
    monkeypatch.setattr("docserver.knowledge_base.chromadb.PersistentClient", pclient)

    kb = KnowledgeBase(
        str(tmp_path),
        chroma_host="chroma-sidecar",
        chroma_port=8000,
    )

    pclient.assert_not_called()
    assert kb._chroma_client is fake_client
    assert kb._collection is fake_collection
    kb.close()


def test_sqlite_journal_mode_is_wal(kb):
    """documents.db must be in WAL mode so the ingestion worker can write while the server reads."""
    import sqlite3 as _sqlite3

    with closing(_sqlite3.connect(kb._db_path)) as conn, conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    # SQLite reports the resolved mode as a lowercase string.
    assert mode.lower() == "wal", f"expected wal, got {mode!r}"


# ---------------------------------------------------------------------------
# Cross-lane seams (W3): contract C1 (search_documents) and C2 (get_source_files)
# ---------------------------------------------------------------------------


def _seed_typed_doc(kb, doc_id: str, file_path: str, title: str, doc_type: str, text: str) -> None:
    """Seed one parent doc and its single chunk, both carrying *doc_type*."""
    kb.upsert_document(
        doc_id,
        "",
        {
            "source": "src",
            "file_path": file_path,
            "title": title,
            "created_at": "2025-01-02T00:00:00+00:00",
            "modified_at": "2025-03-04T00:00:00+00:00",
            "is_chunk": False,
            "total_chunks": 1,
            "type": doc_type,
        },
    )
    kb.upsert_document(
        f"{doc_id}#chunk0",
        text,
        {
            "source": "src",
            "file_path": file_path,
            "title": title,
            "chunk_index": 0,
            "total_chunks": 1,
            "is_chunk": True,
            "type": doc_type,
        },
    )


def test_search_documents_exclude_types(kb):
    """exclude_types removes docs of that type from both search legs (F1)."""
    _seed_typed_doc(
        kb,
        "src:journal/ride.md",
        "journal/ride.md",
        "Ride",
        "journal",
        "Strava activity sync notes for today's ride",
    )
    _seed_typed_doc(
        kb,
        "src:docs/strava.md",
        "docs/strava.md",
        "Strava Docs",
        "documentation",
        "Strava integration documentation and setup",
    )

    unfiltered = {r["doc_id"] for r in kb.search_documents("strava", allowed_sources=None)}
    assert unfiltered == {"src:journal/ride.md", "src:docs/strava.md"}

    filtered = {
        r["doc_id"]
        for r in kb.search_documents("strava", exclude_types=["journal"], allowed_sources=None)
    }
    assert filtered == {"src:docs/strava.md"}


def test_search_documents_returns_type(kb):
    """Every search_documents row carries the parent doc's type (C1)."""
    _seed_typed_doc(
        kb,
        "src:journal/ride.md",
        "journal/ride.md",
        "Ride",
        "journal",
        "Strava activity sync notes for today's ride",
    )
    results = kb.search_documents("strava", allowed_sources=None)
    assert len(results) == 1
    row = results[0]
    assert row["type"] == "journal"
    assert set(row) == {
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


def test_search_documents_reads_parent_metadata_without_get_document(kb):
    """Parent rows come from a metadata-only SELECT, not get_document (C1)."""
    _seed_typed_doc(
        kb,
        "src:docs/strava.md",
        "docs/strava.md",
        "Strava Docs",
        "documentation",
        "Strava integration documentation and setup",
    )
    with patch.object(kb, "get_document", side_effect=AssertionError("get_document called")):
        results = kb.search_documents("strava", allowed_sources=None)
    assert [r["doc_id"] for r in results] == ["src:docs/strava.md"]
    assert results[0]["created_at"] == "2025-01-02T00:00:00+00:00"


def test_get_source_files_includes_created_at_size_source(kb):
    """The tree rows carry the full C2 field set."""
    kb.upsert_document(
        "src:docs/a.md",
        "one\ntwo",
        {
            "source": "src",
            "file_path": "docs/a.md",
            "title": "A",
            "created_at": "2025-01-02T00:00:00+00:00",
            "modified_at": "2025-03-04T00:00:00+00:00",
            "size_bytes": 321,
            "is_chunk": False,
            "type": "documentation",
        },
    )
    rows = kb.get_source_files("src", allowed_sources=None)
    assert len(rows) == 1
    assert rows[0] == {
        "doc_id": "src:docs/a.md",
        "source": "src",
        "file_path": "docs/a.md",
        "title": "A",
        "created_at": "2025-01-02T00:00:00+00:00",
        "modified_at": "2025-03-04T00:00:00+00:00",
        "size_bytes": 321,
        "type": "documentation",
        "line_count": 2,
    }


def _strip_chroma_type(kb, chunk_id: str) -> None:
    """Rewrite *chunk_id* in Chroma without a ``type`` key, keeping its embedding.

    Reproduces chunks embedded before type sync: their SQLite type resolves to
    the default, so the backfill never rewrote their Chroma metadata.
    """
    got = kb._collection.get(ids=[chunk_id], include=["embeddings", "metadatas", "documents"])
    meta = {k: v for k, v in dict(got["metadatas"][0]).items() if k != "type"}
    kb._collection.delete(ids=[chunk_id])
    kb._collection.add(
        ids=[chunk_id],
        embeddings=[got["embeddings"][0]],
        metadatas=[meta],
        documents=[got["documents"][0]],
    )
    assert "type" not in kb._collection.get(ids=[chunk_id])["metadatas"][0]


def test_search_documents_excludes_chunk_with_no_chroma_type(kb):
    """SQLite's type is the authority: Chroma's $nin keeps records with no type key."""
    _seed_typed_doc(
        kb,
        "src:docs/strava.md",
        "docs/strava.md",
        "Strava Docs",
        "documentation",
        "Strava integration documentation and setup",
    )
    _seed_typed_doc(
        kb,
        "src:journal/ride.md",
        "journal/ride.md",
        "Ride",
        "journal",
        "Strava activity sync notes for today's ride",
    )
    _strip_chroma_type(kb, "src:docs/strava.md#chunk0")

    # The dense leg on its own still returns the untyped chunk...
    dense_ids = {
        r["doc_id"]
        for r in kb._dense_search("strava", exclude_types=["documentation"], allowed_sources=None)
    }
    assert "src:docs/strava.md#chunk0" in dense_ids

    # ...but search_documents drops it, because its SQLite type is excluded.
    results = kb.search_documents("strava", exclude_types=["documentation"], allowed_sources=None)
    assert [r["doc_id"] for r in results] == ["src:journal/ride.md"]
    assert all(r["type"] != "documentation" for r in results)


def test_search_excludes_chunk_with_no_chroma_type(kb):
    """Chunk search (search_docs) also treats SQLite's type as the authority."""
    _seed_typed_doc(
        kb,
        "src:docs/strava.md",
        "docs/strava.md",
        "Strava Docs",
        "documentation",
        "Strava integration documentation and setup",
    )
    _seed_typed_doc(
        kb,
        "src:journal/ride.md",
        "journal/ride.md",
        "Ride",
        "journal",
        "Strava activity sync notes for today's ride",
    )
    _strip_chroma_type(kb, "src:docs/strava.md#chunk0")

    results = kb.search("strava", exclude_types=["documentation"], allowed_sources=None)
    assert [r["doc_id"] for r in results] == ["src:journal/ride.md#chunk0"]


# ---- W4: search stage telemetry ------------------------------------------

_TIMING_MS_FIELDS = (
    "embed_ms",
    "dense_ms",
    "bm25_ms",
    "fuse_ms",
    "rerank_ms",
    "slot_wait_ms",
    "total_ms",
)


def _seed_telemetry_corpus(kb) -> None:
    _seed_typed_doc(
        kb,
        "src:docs/prometheus.md",
        "docs/prometheus.md",
        "Prometheus",
        "documentation",
        "Prometheus is configured with a scrape interval of 30 seconds.",
    )
    _seed_typed_doc(
        kb,
        "src:docs/grafana.md",
        "docs/grafana.md",
        "Grafana",
        "documentation",
        "Grafana dashboards read from the Prometheus data source.",
    )


def test_search_detailed_reports_stage_timings(kb):
    """search_detailed returns results plus per-stage timings and counts."""
    from docserver.knowledge_base import SearchOutcome, SearchTimings

    _seed_telemetry_corpus(kb)
    outcome = kb.search_detailed("prometheus scrape interval", n_results=5, allowed_sources=None)

    assert isinstance(outcome, SearchOutcome)
    assert isinstance(outcome.timings, SearchTimings)
    assert outcome.degraded == []
    assert outcome.results, "the seeded prometheus chunk should be found"

    t = outcome.timings
    for name in _TIMING_MS_FIELDS:
        assert getattr(t, name) >= 0.0, name
    assert t.embed_ms > 0.0, "embedding is timed apart from the Chroma call"
    assert t.dense_n == 2
    assert t.bm25_n >= 1
    assert 1 <= t.l1_n <= 2
    assert isinstance(t.embed_cold, bool)
    assert isinstance(t.rerank_cold, bool)
    stages = t.embed_ms + t.dense_ms + t.bm25_ms + t.fuse_ms + t.rerank_ms
    assert stages <= t.total_ms + 0.5


def test_search_documents_detailed_reports_stage_timings(kb):
    _seed_telemetry_corpus(kb)
    outcome = kb.search_documents_detailed(
        "prometheus scrape interval", n_results=5, allowed_sources=None
    )

    assert outcome.degraded == []
    assert outcome.results[0]["doc_id"] == "src:docs/prometheus.md"
    assert outcome.timings.dense_n == 2
    assert outcome.timings.total_ms > 0.0


def test_search_wrapper_unchanged(kb):
    """search() and search_documents() return exactly what the detailed calls do."""
    _seed_telemetry_corpus(kb)

    assert (
        kb.search("prometheus", n_results=5, allowed_sources=None)
        == kb.search_detailed("prometheus", 5, allowed_sources=None).results
    )
    assert (
        kb.search_documents("prometheus", n_results=5, allowed_sources=None)
        == kb.search_documents_detailed("prometheus", 5, allowed_sources=None).results
    )


def test_search_detailed_reports_degraded_stages(kb):
    """A failed leg is named in ``degraded`` and search still answers."""
    _seed_telemetry_corpus(kb)

    with patch.object(kb._collection, "query", side_effect=RuntimeError("chroma down")):
        outcome = kb.search_detailed("prometheus", n_results=5, allowed_sources=None)
    assert "dense" in outcome.degraded
    assert outcome.timings.dense_n == 0
    assert outcome.results, "the BM25 leg still answers"

    with patch.object(type(kb._embedding_fn), "embed_query", side_effect=RuntimeError("onnx")):
        outcome = kb.search_detailed("prometheus", n_results=5, allowed_sources=None)
    assert "embed" in outcome.degraded

    with patch("docserver.reranker.OnnxCrossEncoder._rerank", side_effect=RuntimeError("x")):
        outcome = kb.search_detailed("prometheus", n_results=5, allowed_sources=None)
    assert "rerank" in outcome.degraded
    assert outcome.results


def test_search_survives_reranker_constructor_failure(kb, monkeypatch):
    """W4 gate round 1: a reranker that cannot be built degrades, never raises.

    The cold-start check must not be the first thing to construct the
    reranker outside rerank_detailed's try.
    """
    import docserver.reranker as reranker_module

    _seed_telemetry_corpus(kb)
    monkeypatch.setattr(reranker_module, "_reranker", None)

    def _broken_init(self, *args, **kwargs):
        raise OSError("read-only /data/models")

    monkeypatch.setattr(reranker_module.OnnxCrossEncoder, "__init__", _broken_init)

    outcome = kb.search_detailed("prometheus scrape interval", n_results=5, allowed_sources=None)
    assert "rerank" in outcome.degraded
    assert outcome.timings.rerank_cold is True
    l1_order = [
        r["doc_id"]
        for r in kb._l1_candidates(
            "prometheus scrape interval", None, None, SearchTimings(), [], allowed_sources=None
        )
    ][:5]
    assert [r["doc_id"] for r in outcome.results] == l1_order

    docs = kb.search_documents_detailed(
        "prometheus scrape interval", n_results=5, allowed_sources=None
    )
    assert "rerank" in docs.degraded
    assert docs.results[0]["doc_id"] == "src:docs/prometheus.md"


# ---- W3 (#48): abandoned searches and the slot wait --------------------------

_QUERY = "prometheus scrape interval"


class _QueuedSlot:
    """Stands in for ``INFERENCE_SLOT``. Entry number *wait_at* signals ``waiting``, then
    blocks until ``free`` is set, as if another search held the slot."""

    def __init__(self, wait_at: int) -> None:
        self.wait_at = wait_at
        self.entries = 0
        self.waiting = threading.Event()
        self.free = threading.Event()

    def __enter__(self) -> "_QueuedSlot":
        self.entries += 1
        if self.entries == self.wait_at:
            self.waiting.set()
            assert self.free.wait(10), "the test never freed the slot"
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_abandoned_search_runs_no_model_and_is_not_counted(kb, model_spies):
    _seed_telemetry_corpus(kb)
    model_spies.reset()
    gone = threading.Event()
    gone.set()

    outcome = kb.search_documents_detailed(
        _QUERY, n_results=5, allowed_sources=None, abandoned=gone
    )

    assert outcome.abandoned == "embed"
    assert outcome.results == []
    assert outcome.degraded == []
    model_spies.embed.assert_not_called()
    model_spies.rerank.assert_not_called()
    health = kb.search_health()
    assert (health["searches"], health["degraded_searches"]) == (0, 0)


def test_abandoned_after_l1_skips_the_rerank(kb, model_spies):
    """The caller goes while L1 runs: the rerank never starts."""
    _seed_telemetry_corpus(kb)
    model_spies.reset()
    gone = threading.Event()
    bm25 = kb._bm25_search_chunks

    def bm25_then_gone(*args, **kwargs):
        try:
            return bm25(*args, **kwargs)
        finally:
            gone.set()

    with patch.object(kb, "_bm25_search_chunks", side_effect=bm25_then_gone):
        outcome = kb.search_documents_detailed(
            _QUERY, n_results=5, allowed_sources=None, abandoned=gone
        )

    assert outcome.abandoned == "rerank"
    assert outcome.results == []
    model_spies.embed.assert_called_once()
    model_spies.rerank.assert_not_called()
    assert kb.search_health()["searches"] == 0


@pytest.mark.parametrize(
    ("wait_at", "stage", "embeds"), [(1, "embed_slot", 0), (2, "rerank_slot", 1)]
)
def test_abandoned_while_queued_for_the_slot(kb, model_spies, monkeypatch, wait_at, stage, embeds):
    """The caller goes while the search queues for INFERENCE_SLOT: once it gets the
    slot it runs no model and gives the slot straight back."""
    _seed_telemetry_corpus(kb)
    model_spies.reset()
    slot = _QueuedSlot(wait_at)
    monkeypatch.setattr(embedding_module, "INFERENCE_SLOT", slot)
    gone = threading.Event()
    result = {}

    def search() -> None:
        result["outcome"] = kb.search_documents_detailed(
            _QUERY, n_results=5, allowed_sources=None, abandoned=gone
        )

    thread = threading.Thread(target=search)
    thread.start()
    assert slot.waiting.wait(10), "the search never queued for the slot"
    gone.set()
    slot.free.set()
    thread.join(10)

    outcome = result["outcome"]
    assert outcome.abandoned == stage
    assert outcome.results == []
    assert model_spies.embed.call_count == embeds
    model_spies.rerank.assert_not_called()
    assert kb.search_health()["searches"] == 0


def test_unset_abandoned_event_changes_nothing(kb):
    """A caller that stays gets exactly the search it got before."""
    _seed_telemetry_corpus(kb)
    plain = kb.search_documents_detailed(_QUERY, n_results=5, allowed_sources=None)
    watched = kb.search_documents_detailed(
        _QUERY, n_results=5, allowed_sources=None, abandoned=threading.Event()
    )

    assert watched.results == plain.results
    assert watched.results
    assert (plain.abandoned, watched.abandoned) == (None, None)
    assert kb.search_health()["searches"] == 2


def test_slot_wait_ms_sums_the_waits_and_leaves_out_the_work(kb, monkeypatch):
    """Each model call waits 250 ms for the slot and works 1 s inside it (a fake
    clock): slot_wait_ms is the 500 ms of waiting, in both search entry points."""
    _seed_telemetry_corpus(kb)
    clock = SimpleNamespace(now=0.0)

    class _BusySlot:
        def __enter__(self) -> "_BusySlot":
            clock.now += 0.25
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    forward = OnnxEmbeddingFunction._forward
    score = OnnxCrossEncoder._score_pairs

    def slow_forward(self, *args, **kwargs):
        clock.now += 1.0
        return forward(self, *args, **kwargs)

    def slow_score(self, *args, **kwargs):
        clock.now += 1.0
        return score(self, *args, **kwargs)

    monkeypatch.setattr(embedding_module, "INFERENCE_SLOT", _BusySlot())
    monkeypatch.setattr(
        embedding_module, "time", SimpleNamespace(perf_counter=lambda: clock.now), raising=False
    )
    monkeypatch.setattr(OnnxEmbeddingFunction, "_forward", slow_forward)
    monkeypatch.setattr(OnnxCrossEncoder, "_score_pairs", slow_score)

    chunks = kb.search_detailed(_QUERY, n_results=5, allowed_sources=None)
    parents = kb.search_documents_detailed(_QUERY, n_results=5, allowed_sources=None)

    assert chunks.results and parents.results
    assert chunks.timings.slot_wait_ms == 500.0
    assert parents.timings.slot_wait_ms == 500.0


# ---- W5: BM25 query correctness ------------------------------------------


def _seed_chunk(kb, doc_id: str, text: str, **meta) -> None:
    file_path = doc_id.split(":", 1)[1].split("#")[0]
    kb.upsert_document(
        doc_id,
        text,
        {
            "source": "src",
            "file_path": file_path,
            "title": meta.pop("title", "Doc"),
            "chunk_index": meta.pop("chunk_index", 0),
            "total_chunks": meta.pop("total_chunks", 1),
            "is_chunk": True,
            **meta,
        },
    )


def test_bm25_or_semantics(kb):
    """A chunk matching only some query words is still a BM25 candidate."""
    _seed_chunk(kb, "src:prom.md#chunk0", "Prometheus scrapes every target each 30 seconds.")

    hits = kb._bm25_search_chunks("how is prometheus configured", allowed_sources=None)
    assert [h["doc_id"] for h in hits] == ["src:prom.md#chunk0"]


def test_bm25_or_semantics_ranks_more_matches_first(kb):
    _seed_chunk(kb, "src:a.md#chunk0", "Prometheus is the metrics server.")
    _seed_chunk(kb, "src:b.md#chunk0", "Prometheus is configured in prometheus.yml.")

    hits = kb._bm25_search_chunks("how is prometheus configured", allowed_sources=None)
    assert hits[0]["doc_id"] == "src:b.md#chunk0"


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("what port does prometheus use?", "src:p.md#chunk0"),
        ("infra.vm", "src:vm.md#chunk0"),
        ("docker a/b networks", "src:net.md#chunk0"),
        ("192.168.2.106", "src:ip.md#chunk0"),
        ("NOT backups", "src:bk.md#chunk0"),
    ],
)
def test_bm25_question_mark_and_punctuation(kb, caplog, query: str, expected: str):
    """Punctuation and FTS5 keywords in a query neither raise nor log a failure."""
    _seed_chunk(kb, "src:p.md#chunk0", "Prometheus listens on port 9090.")
    _seed_chunk(kb, "src:vm.md#chunk0", "The infra.vm host runs the monitoring stack.")
    _seed_chunk(kb, "src:net.md#chunk0", "Docker networks a and b are bridged.")
    _seed_chunk(kb, "src:ip.md#chunk0", "The NAS is at 192.168.2.106 on the LAN.")
    _seed_chunk(kb, "src:bk.md#chunk0", "Nightly backups go to the NAS.")

    degraded: list[str] = []
    with caplog.at_level("ERROR", logger="docserver.knowledge_base"):
        hits = kb._bm25_search_chunks(query, degraded=degraded, allowed_sources=None)

    assert degraded == []
    assert not [r for r in caplog.records if getattr(r, "event", None) == "bm25_search_failed"]
    assert expected in [h["doc_id"] for h in hits]


def test_bm25_stopword_only_query_falls_back(kb):
    """A query of only stop-words keeps its words rather than matching nothing."""
    from docserver.knowledge_base import _sanitize_fts_query

    assert _sanitize_fts_query("how is it") == '"how" OR "is" OR "it"'
    _seed_chunk(kb, "src:it.md#chunk0", "How it works: the scheduler is simple.")
    assert [h["doc_id"] for h in kb._bm25_search_chunks("how is it", allowed_sources=None)] == [
        "src:it.md#chunk0"
    ]


def test_sanitize_fts_query_shape():
    from docserver.knowledge_base import _sanitize_fts_query

    assert _sanitize_fts_query("How is Prometheus configured?") == ('"Prometheus" OR "configured"')
    assert _sanitize_fts_query('say "hi" -- ?? ...') == '"say" OR "hi"'
    assert _sanitize_fts_query("") == '""'
    assert _sanitize_fts_query("?? -- ...") == '""'
    long_query = " ".join(f"word{i}" for i in range(30))
    assert _sanitize_fts_query(long_query).count(" OR ") == 15


def test_bm25_nul_byte_does_not_fail(kb):
    """A NUL byte, the last input FTS5 rejected, is treated as a separator."""
    _seed_chunk(kb, "src:nul.md#chunk0", "Grafana alerting setup.")
    degraded: list[str] = []
    hits = kb._bm25_search_chunks("grafana\x00alerting", degraded=degraded, allowed_sources=None)
    assert degraded == []
    assert [h["doc_id"] for h in hits] == ["src:nul.md#chunk0"]


def test_bm25_hit_metadata_has_file_path(kb):
    _seed_chunk(
        kb,
        "src:docs/guide.md#chunk2",
        "Grafana reads from Prometheus.",
        title="Guide",
        chunk_index=2,
        total_chunks=3,
        section_path="Guide > Grafana",
    )
    hit = kb._bm25_search_chunks("grafana", allowed_sources=None)[0]
    assert hit["metadata"]["file_path"] == "docs/guide.md"
    assert hit["metadata"]["section_path"] == "Guide > Grafana"
    assert hit["metadata"]["chunk_index"] == 2
    assert hit["metadata"]["total_chunks"] == 3


def _seed_dated(
    kb, doc_id: str, modified_at: str, created_at: str = "2024-01-01T00:00:00"
) -> None:
    source, path = doc_id.split(":", 1)
    kb.upsert_document(
        doc_id,
        "",
        {
            "source": source,
            "file_path": path,
            "title": path,
            "is_chunk": False,
            "created_at": created_at,
            "modified_at": modified_at,
        },
    )


def test_query_documents_modified_after(kb):
    _seed_dated(kb, "src:old.md", "2026-11-01T00:00:00+00:00")
    _seed_dated(kb, "src:new.md", "2026-12-05T00:00:00+00:00")
    docs = kb.query_documents(modified_after="2026-12-01", allowed_sources=None)
    assert [d["doc_id"] for d in docs] == ["src:new.md"]
    docs = kb.query_documents(modified_before="2026-12-01", allowed_sources=None)
    assert [d["doc_id"] for d in docs] == ["src:old.md"]


def test_query_documents_order_by_modified(kb):
    _seed_dated(kb, "src:b.md", "2026-12-03T00:00:00+00:00", created_at="2022-01-01T00:00:00")
    _seed_dated(kb, "src:a.md", "2026-12-09T00:00:00+00:00", created_at="2020-01-01T00:00:00")
    _seed_dated(kb, "src:c.md", "2026-12-06T00:00:00+00:00", created_at="2021-01-01T00:00:00")
    by_modified = kb.query_documents(order_by="modified", allowed_sources=None)
    assert [d["doc_id"] for d in by_modified] == ["src:a.md", "src:c.md", "src:b.md"]
    by_created = kb.query_documents(
        order_by="created", allowed_sources=None
    )  # created: b 2022, c 2021, a 2020
    assert [d["doc_id"] for d in by_created] == ["src:b.md", "src:c.md", "src:a.md"]
    by_path = kb.query_documents(order_by="path", allowed_sources=None)
    assert [d["doc_id"] for d in by_path] == ["src:a.md", "src:b.md", "src:c.md"]


def test_query_documents_bad_order_by(kb):
    with pytest.raises(ValueError, match="order_by"):
        kb.query_documents(order_by="size; DROP TABLE documents", allowed_sources=None)


def test_query_documents_contains_filters_are_literal(kb):
    """'_' and '%' in a contains filter match themselves, not any character."""
    _seed_dated(kb, "src:my_notes.md", "2026-12-01T00:00:00+00:00")
    _seed_dated(kb, "src:myxnotes.md", "2026-12-01T00:00:00+00:00")
    _seed_dated(kb, "src:100%.md", "2026-12-01T00:00:00+00:00")
    _seed_dated(kb, "src:1000.md", "2026-12-01T00:00:00+00:00")
    assert [
        d["doc_id"]
        for d in kb.query_documents(file_path_contains="my_notes", allowed_sources=None)
    ] == ["src:my_notes.md"]
    assert [
        d["doc_id"] for d in kb.query_documents(title_contains="100%", allowed_sources=None)
    ] == ["src:100%.md"]


# ---- W9: visible search degradation ----------------------------------------


def test_dense_failure_marks_degraded(kb):
    """A Chroma failure names the stage, keeps its error, and shows in search_health."""
    _seed_telemetry_corpus(kb)
    assert kb.search_health()["searches"] == 0

    with patch.object(kb._collection, "query", side_effect=RuntimeError("chroma down")):
        outcome = kb.search_detailed("prometheus", n_results=5, allowed_sources=None)
    assert outcome.degraded == ["dense"]
    assert outcome.errors["dense"] == "RuntimeError: chroma down"

    health = kb.search_health()
    assert health["searches"] == 1
    assert health["degraded_searches"] == 1
    assert health["last_search_degraded"] is True
    assert health["last_degraded_stages"] == ["dense"]
    assert health["last_errors"] == {"dense": "RuntimeError: chroma down"}
    assert health["last_search_at"] is not None
    degraded_at = health["last_degraded_at"]
    assert degraded_at is not None

    kb.search_documents_detailed("prometheus", n_results=5, allowed_sources=None)
    health = kb.search_health()
    assert health["searches"] == 2
    assert health["degraded_searches"] == 1
    assert health["last_search_degraded"] is False
    assert health["last_degraded_at"] == degraded_at, "the last degradation is kept"


def test_rerank_failure_marks_degraded(kb):
    _seed_telemetry_corpus(kb)
    with patch("docserver.reranker.OnnxCrossEncoder._rerank", side_effect=RuntimeError("onnx")):
        chunks = kb.search_detailed("prometheus", n_results=5, allowed_sources=None)
        docs = kb.search_documents_detailed("prometheus", n_results=5, allowed_sources=None)
    for outcome in (chunks, docs):
        assert outcome.degraded == ["rerank"]
        assert outcome.errors == {"rerank": "RuntimeError: onnx"}
        assert outcome.results
    assert kb.search_health()["degraded_searches"] == 2


def test_search_health_is_a_copy(kb):
    health = kb.search_health()
    health["last_degraded_stages"].append("x")
    health["searches"] = 99
    assert kb.search_health()["last_degraded_stages"] == []
    assert kb.search_health()["searches"] == 0


_JOURNAL_TYPES_YAML = """
types: [documentation, journal]
fallback_type: documentation
global_rules:
  - pattern: "**/journal/**"
    type: journal
"""


def _seed_journal_chunk(kb) -> str:
    chunk_id = "src:journal/day.md#chunk0"
    kb.upsert_document(
        chunk_id,
        "Today the backup job ran twice.",
        {
            "source": "src",
            "file_path": "journal/day.md",
            "title": "Day",
            "chunk_index": 0,
            "total_chunks": 1,
            "is_chunk": True,
            "type": "documentation",
        },
    )
    return chunk_id


def _chroma_type(kb, doc_id: str) -> str:
    got = kb._collection.get(ids=[doc_id], include=["metadatas"])
    return str(got["metadatas"][0]["type"])


def test_backfill_does_not_record_hash_on_chroma_failure(kb, tmp_path):
    from docserver.config import load_doc_types_config

    chunk_id = _seed_journal_chunk(kb)
    config_path = tmp_path / "document-types.yml"
    config_path.write_text(_JOURNAL_TYPES_YAML)
    cfg = load_doc_types_config(str(config_path))

    with patch.object(kb._collection, "update", side_effect=RuntimeError("chroma down")):
        kb.backfill_types_if_needed(cfg, str(config_path))

    assert kb.get_document(chunk_id, allowed_sources=None)["type"] == "journal", (
        "SQLite is updated"
    )
    assert _chroma_type(kb, chunk_id) == "documentation", "Chroma is not"
    assert kb._read_doc_types_hash() != kb._doc_types_cache_key(str(config_path))
    assert kb._read_meta("doc_types_chroma_dirty") == "1"


def test_sync_chroma_types_reports_failure(kb):
    chunk_id = _seed_journal_chunk(kb)
    with patch.object(kb._collection, "get", side_effect=RuntimeError("down")):
        assert kb._sync_chroma_types({chunk_id: "journal"}) is False
    with patch.object(kb._collection, "update", side_effect=RuntimeError("down")):
        assert kb._sync_chroma_types({chunk_id: "journal"}) is False
    assert kb._sync_chroma_types({chunk_id: "journal"}) is True
    assert _chroma_type(kb, chunk_id) == "journal"


def test_backfill_retry_reconciles_chroma(kb, tmp_path):
    """The next start repairs Chroma, although SQLite already holds the new types."""
    from docserver.config import load_doc_types_config

    chunk_id = _seed_journal_chunk(kb)
    config_path = tmp_path / "document-types.yml"
    config_path.write_text(_JOURNAL_TYPES_YAML)
    cfg = load_doc_types_config(str(config_path))
    with patch.object(kb._collection, "update", side_effect=RuntimeError("chroma down")):
        kb.backfill_types_if_needed(cfg, str(config_path))

    kb.backfill_types_if_needed(cfg, str(config_path))

    assert _chroma_type(kb, chunk_id) == "journal"
    assert kb._read_doc_types_hash() == kb._doc_types_cache_key(str(config_path))
    assert kb._read_meta("doc_types_chroma_dirty") is None
    with patch.object(kb._collection, "get", side_effect=AssertionError("no Chroma work")):
        assert kb.backfill_types_if_needed(cfg, str(config_path)) == 0


def test_reconcile_pages_through_chroma(kb, monkeypatch):
    """The reconcile reads Chroma in pages and fixes every drifted chunk."""
    import docserver.knowledge_base as kb_module

    monkeypatch.setattr(kb_module, "_CHROMA_RECONCILE_PAGE", 2)
    ids = []
    for n in range(5):
        doc_id = f"src:journal/d{n}.md#chunk0"
        kb.upsert_document(
            doc_id,
            f"Entry {n}.",
            {
                "source": "src",
                "file_path": f"journal/d{n}.md",
                "title": "D",
                "chunk_index": 0,
                "total_chunks": 1,
                "is_chunk": True,
                "type": "documentation",
            },
        )
        ids.append(doc_id)
    with kb._connect() as conn:
        conn.execute("UPDATE documents SET type = 'journal' WHERE is_chunk = TRUE")

    assert kb._reconcile_chroma_types() is True
    assert {_chroma_type(kb, i) for i in ids} == {"journal"}


@pytest.mark.parametrize(
    "arg", ["created_after", "created_before", "modified_after", "modified_before"]
)
@pytest.mark.parametrize(
    "value",
    [
        "yesterday",
        "2026-13-01",
        "12/01/2026",
        "2026-12-01 junk",
        # ISO 8601, but not the extended form the stored timestamps use, so a
        # string comparison would be wrong.
        "20261201",
        "2026-W48-1",
        "2026-12-01 08:00",
    ],
)
def test_query_documents_rejects_bad_dates(kb, arg, value):
    """A loose date would compare as a string and silently filter wrong (W8 gate N2)."""
    with pytest.raises(ValueError, match=arg):
        kb.query_documents(**{arg: value}, allowed_sources=None)


@pytest.mark.parametrize(
    "value", ["2026-12-01", "2026-12-01T08:00", "2026-12-01T08:00:00+00:00", "2026-12-01T08:00Z"]
)
def test_query_documents_accepts_iso_dates(kb, value):
    kb.query_documents(modified_after=value, allowed_sources=None)


def test_query_documents_bare_date_bounds(kb):
    """A bare date includes its day in *_after and excludes it in *_before (W8 gate N1)."""
    _seed_dated(kb, "src:day.md", "2026-12-01T09:30:00+00:00")
    assert [
        d["doc_id"] for d in kb.query_documents(modified_after="2026-12-01", allowed_sources=None)
    ] == ["src:day.md"]
    assert kb.query_documents(modified_before="2026-12-01", allowed_sources=None) == []
    assert [
        d["doc_id"] for d in kb.query_documents(modified_before="2026-12-02", allowed_sources=None)
    ] == ["src:day.md"]


def test_sync_chroma_types_batches(kb, monkeypatch):
    """Large type changes go to Chroma in batches, not one oversized call (W9 gate N2)."""
    import docserver.knowledge_base as kb_module

    monkeypatch.setattr(kb_module, "_CHROMA_RECONCILE_PAGE", 2)
    updates = {}
    for n in range(5):
        doc_id = f"src:journal/b{n}.md#chunk0"
        kb.upsert_document(
            doc_id,
            f"Entry {n}.",
            {
                "source": "src",
                "file_path": f"journal/b{n}.md",
                "title": "B",
                "chunk_index": 0,
                "total_chunks": 1,
                "is_chunk": True,
                "type": "documentation",
            },
        )
        updates[doc_id] = "journal"

    real_get, real_update = kb._collection.get, kb._collection.update
    sizes: list[int] = []

    def get(*args, **kwargs):
        sizes.append(len(kwargs["ids"]))
        return real_get(*args, **kwargs)

    def update(*args, **kwargs):
        sizes.append(len(kwargs["ids"]))
        return real_update(*args, **kwargs)

    with (
        patch.object(kb._collection, "get", side_effect=get),
        patch.object(kb._collection, "update", side_effect=update),
    ):
        assert kb._sync_chroma_types(updates) is True
    assert max(sizes) <= 2
    assert {_chroma_type(kb, i) for i in updates} == {"journal"}


# ---------------------------------------------------------------------------
# Search speed settings and the /health summary index (issue 23)
# ---------------------------------------------------------------------------


def _seed_chunks(kb, n: int) -> None:
    for i in range(n):
        kb.upsert_document(
            f"src:doc{i}.md", "", {"source": "src", "file_path": f"doc{i}.md", "is_chunk": False}
        )
        kb.upsert_document(
            f"src:doc{i}.md#chunk0",
            f"lighthouse keeper rota number {i} for the harbour",
            {"source": "src", "file_path": f"doc{i}.md", "chunk_index": 0, "is_chunk": True},
        )


def test_rerank_candidates_caps_the_l1_list(tmp_path):
    kb = KnowledgeBase(str(tmp_path / "data"), rerank_candidates=3)
    try:
        _seed_chunks(kb, 6)
        assert kb.rerank_candidates == 3
        outcome = kb.search_detailed("lighthouse keeper rota", n_results=10, allowed_sources=None)
        assert outcome.timings.l1_n == 3
        assert len(outcome.results) == 3
        parents = kb.search_documents_detailed(
            "lighthouse keeper rota", n_results=10, allowed_sources=None
        )
        assert len(parents.results) == 3
    finally:
        kb.close()


def test_per_call_rerank_candidates_limit_l1_n(tmp_path):
    """W2 (#48): a per-call count reranks fewer chunks than the knowledge base's own."""
    kb = KnowledgeBase(str(tmp_path / "data"), rerank_candidates=5)
    try:
        _seed_chunks(kb, 6)
        query = "lighthouse keeper rota"
        chunks = kb.search_detailed(query, n_results=10, allowed_sources=None, rerank_candidates=2)
        assert chunks.timings.l1_n == 2
        assert len(chunks.results) == 2
        parents = kb.search_documents_detailed(
            query, n_results=10, allowed_sources=None, rerank_candidates=2
        )
        assert parents.timings.l1_n == 2
        assert len(parents.results) == 2
    finally:
        kb.close()


def test_per_call_rerank_candidates_default_and_ceiling(tmp_path):
    """None keeps the knowledge base's count, and a larger count is cut to it."""
    kb = KnowledgeBase(str(tmp_path / "data"), rerank_candidates=5)
    try:
        _seed_chunks(kb, 6)
        query = "lighthouse keeper rota"
        assert kb.search_detailed(query, allowed_sources=None).timings.l1_n == 5
        assert (
            kb.search_detailed(query, allowed_sources=None, rerank_candidates=None).timings.l1_n
            == 5
        )
        assert (
            kb.search_detailed(query, allowed_sources=None, rerank_candidates=9).timings.l1_n == 5
        )
        assert (
            kb.search_documents_detailed(
                query, allowed_sources=None, rerank_candidates=9
            ).timings.l1_n
            == 5
        )
    finally:
        kb.close()


def test_per_call_rerank_candidates_must_be_positive(kb):
    with pytest.raises(ValueError, match="rerank_candidates"):
        kb.search_detailed("anything", allowed_sources=None, rerank_candidates=0)
    with pytest.raises(ValueError, match="rerank_candidates"):
        kb.search_documents_detailed("anything", allowed_sources=None, rerank_candidates=0)


def test_rerank_candidates_default_is_40(kb):
    assert kb.rerank_candidates == 40


def test_rerank_candidates_must_be_positive(tmp_path):
    with pytest.raises(ValueError, match="rerank_candidates"):
        KnowledgeBase(str(tmp_path / "data"), rerank_candidates=0)


def test_query_settings_reach_the_embedding_function(tmp_path):
    kb = KnowledgeBase(str(tmp_path / "data"), query_pad_tokens=96, ort_threads=2)
    try:
        assert kb._embedding_fn._query_pad_tokens == 96
        assert kb._embedding_fn._ort_threads == 2
    finally:
        kb.close()


def test_dense_leg_embeds_the_query_with_query_padding(kb):
    _seed_chunks(kb, 2)
    with (
        patch.object(
            type(kb._embedding_fn), "embed_query", wraps=kb._embedding_fn.embed_query
        ) as embed_query,
        patch.object(type(kb._embedding_fn), "__call__") as chunk_path,
    ):
        kb.search_detailed("lighthouse", n_results=2, allowed_sources=None)
    embed_query.assert_called_once()
    chunk_path.assert_not_called()


def _summary_plan(kb) -> str:
    with kb._connect() as conn:
        rows = conn.execute(
            "EXPLAIN QUERY PLAN SELECT source, "
            "SUM(CASE WHEN is_chunk = FALSE OR chunk_index IS NULL THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN is_chunk = TRUE THEN 1 ELSE 0 END), MAX(indexed_at) "
            "FROM documents WHERE 1 = 1 GROUP BY source ORDER BY source"
        ).fetchall()
    return " | ".join(str(row["detail"]) for row in rows)


def test_sources_summary_reads_the_covering_index(kb):
    with kb._connect() as conn:
        columns = [
            row["name"] for row in conn.execute("PRAGMA index_info(idx_documents_source_summary)")
        ]
    assert columns == ["source", "is_chunk", "chunk_index", "indexed_at"]
    assert "COVERING INDEX idx_documents_source_summary" in _summary_plan(kb)


def test_covering_index_is_added_to_an_existing_database(tmp_path):
    import sqlite3

    data_dir = tmp_path / "data"
    KnowledgeBase(str(data_dir)).close()
    with closing(sqlite3.connect(str(data_dir / "documents.db"))) as conn, conn:
        conn.execute("DROP INDEX idx_documents_source_summary")
    kb = KnowledgeBase(str(data_dir))
    try:
        assert "COVERING INDEX idx_documents_source_summary" in _summary_plan(kb)
    finally:
        kb.close()
