# Close every SQLite connection (issue 28)

> Purpose: record why the test suite printed thousands of "unclosed database" warnings, what closes the connections
> now, and how the suite fails if a connection leaks again. Unit W2 of run `manual-20261210T173934Z`.

## 1. The problem

`with sqlite3.connect(path) as conn:` ends the transaction (commit, or rollback on an exception). It does not close
the connection. Every call to `KnowledgeBase._connect`, `ConversationStore` and `BookmarkStore` left one open until the
garbage collector ran. The suite showed 3,579 `ResourceWarning: unclosed database` out of 3,587 warnings. Nothing
failed, so the leak was invisible in CI.

## 2. What changed

1. **`_connect()` is a context manager** in `knowledge_base.py`, `bookmarks.py` and `conversations.py`. It opens the
   connection, sets `row_factory` (and `PRAGMA busy_timeout=5000` in the knowledge base), yields it inside
   `with conn:` (commit on success, rollback on error) and closes it in a `finally`.
2. **Every bare `sqlite3.connect` in the three modules now goes through it**, including the schema setup in
   `_init_sqlite` and both `_init_db` methods. All call sites read their rows inside the `with` block, so no cursor is
   used after the close.
3. **Tests that open their own connections** (`tests/test_knowledge_base.py`, six places) use
   `with closing(sqlite3.connect(...)) as conn, conn:`, which keeps the commit and adds the close.
4. **`tests/test_connection_closing.py`** checks all three `_connect` helpers: the connection is closed after a
   normal exit and after an exception, an exception rolls back, and a normal exit commits. Against the old code it
   failed (4 failed, 3 errors; `ConversationStore` had no `_connect`).

## 3. The pytest filter

`pyproject.toml` now sets:

```toml
filterwarnings = [
    "error:unclosed database:ResourceWarning",
    "error::pytest.PytestUnraisableExceptionWarning",
]
```

Python ignores `ResourceWarning` by default, and the warning is raised inside `__del__`. The first line makes it an
exception, pytest reports that as an unraisable exception, and the second line turns that report into a failure. A
message regex on the second line does not work, because the "unclosed database" text sits in the traceback and not in
the warning message. Unclosed files stay ignored.

A leak does not mark a single test red. The run prints `N passed`, then an exception group, and exits with code 1.
Reintroducing a leak (replacing `conn.close()` in `BookmarkStore._connect` with `pass`) turned
`pytest tests/test_bookmarks.py` from exit 0 to exit 1; the edit was reverted.

## 4. Result

| Run | Before | After |
| --- | --- | --- |
| `pytest -q -W default` | 3,579 "unclosed database" of 3,587 warnings | 0 of 26 warnings |
| `pytest -q` | no warnings shown (hidden by default) | 790 passed, exit 0 |

The 26 remaining warnings are unclosed files in `ingestion_supervisor.py` and its tests, a Starlette deprecation and a
pytest-asyncio config notice. They are outside issue 28.

The red check needs plain `pytest`, which is what CI runs. A `-W default` on the command line overrides the filters
above for that run and only prints the warnings.

## 5. What is deliberately not done

- Unclosed *file* handles (subprocess pipes, five `ResourceWarning: unclosed file` lines under `-W default`) still
  pass: the filter names `unclosed database` only. Filed as #34.
