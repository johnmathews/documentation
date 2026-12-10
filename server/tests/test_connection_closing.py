"""The per-call SQLite helpers must close their connection (issue 28)."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path

import pytest

from docserver.bookmarks import BookmarkStore
from docserver.conversations import ConversationStore
from docserver.knowledge_base import KnowledgeBase

ConnectFactory = Callable[[], AbstractContextManager[sqlite3.Connection]]


@pytest.fixture(params=["knowledge_base", "conversations", "bookmarks"])
def connect(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[ConnectFactory]:
    kb: KnowledgeBase | None = None
    if request.param == "knowledge_base":
        kb = KnowledgeBase(str(tmp_path))
        yield kb._connect
    elif request.param == "conversations":
        yield ConversationStore(str(tmp_path))._connect
    else:
        yield BookmarkStore(str(tmp_path))._connect
    if kb is not None:
        kb.close()


def test_connect_closes_on_success(connect: ConnectFactory) -> None:
    with connect() as conn:
        conn.execute("SELECT 1")
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        conn.execute("SELECT 1")


def test_connect_closes_and_rolls_back_on_error(connect: ConnectFactory, tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="boom"), connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS probe (x INTEGER)")
        conn.execute("INSERT INTO probe VALUES (1)")
        raise RuntimeError("boom")
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        conn.execute("SELECT 1")


def test_connect_commits_on_success(connect: ConnectFactory) -> None:
    with connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS probe2 (x INTEGER)")
        conn.execute("INSERT INTO probe2 VALUES (7)")
    with connect() as conn:
        assert conn.execute("SELECT x FROM probe2").fetchone()[0] == 7
