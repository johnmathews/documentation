# Store created dates in UTC (issue 26)

> Purpose: record why `order_by=created` and the created-date filters misplaced documents, how `created_at` became
> UTC at ingest, and how existing rows were converted. Unit W3 of run `manual-20261210T173934Z`.

## 1. The problem

The ingester stored git's `git log --format=%aI`, which keeps the author's UTC offset. `modified_at` was already UTC
(`+00:00`). `query_documents` sorts and filters both columns as strings, so mixed offsets compared wrongly.
`2026-12-01T23:30:00-05:00` (04:30 UTC on 2 Dec) sorted before `2026-12-02T01:00:00+01:00` (00:00 UTC on 2 Dec),
and a `created_after` of `2026-12-02T02:00:00+00:00` excluded the first and included the second, both the wrong way
round.

A copy of the local corpus (10,186 rows) held 5,970 values ending `+02:00`, 4,113 ending `+01:00`, 85 ending
`-08:00`, 6 ending `Z`, 12 NULL, and none ending `+00:00`. Production has the same shape.

## 2. What changed

1. **`to_utc_iso()`** in `knowledge_base.py` turns an ISO 8601 timestamp into UTC in the stored form
   (`2026-12-02T04:30:00+00:00`). `Z` becomes `+00:00`, a naive value is read as UTC, None stays None, and a value
   that won't parse comes back unchanged.
2. **Ingest**: `_git_created_at` and `_bulk_git_created_at` pass git's output through it. The helper lives in
   `knowledge_base.py` so the backfill can use it without importing the ingester.
3. **Backfill at init**: `_init_sqlite` calls `_backfill_created_utc` after the migrations. It reads only rows where
   `created_at IS NOT NULL AND created_at NOT LIKE '%+00:00'`, converts them, and writes them in one transaction with
   `executemany`. Parent and chunk rows are both in `documents`, so both convert. Chroma metadata has no
   `created_at` and is not touched. It logs `created_at_utc_backfill` with `updated` and `unparseable`. A value that
   won't parse is left as it was and named in one `created_at_utc_unparseable` warning.
4. **Query bounds**: `query_documents` converts a `created_*` or `modified_*` bound that carries an offset or `Z` to
   UTC before comparing. Bare dates and naive times stay as they are; they compare as UTC prefixes.
5. **Descriptions**: the `query_docs` MCP docstring and the chat tool's description say dates are UTC and an offset
   in a bound is converted. `docs/architecture.md` and the logging table in `docs/operations.md` say the same.

## 3. Idempotence

Once every value ends `+00:00`, the backfill's SELECT finds nothing, so a restart costs one query and writes nothing.
On a copy of the local corpus the first run converted 10,174 rows in 58 ms, left the 12 NULLs alone, and the second
run converted 0 rows in 3 ms. An unparseable value stays a candidate, so its warning repeats at each init until a
re-ingest replaces it; the real data has none.

Rolling the code back is safe: old code reads UTC values correctly. Getting the original offsets back needs a
re-index.

## 4. Tests

`tests/test_created_utc.py` covers the helper, the issue's two rows (sort and `created_after`), bounds given with
`+01:00`, `-05:00`, `Z` and `+00:00` at the exact boundary instant, and the backfill on a dirty database shaped like
production: `+02:00`, `+01:00`, `-08:00` and `Z` rows, parent and chunk, NULLs, one already-UTC row and one garbage
value. It checks every parseable value ends `+00:00` with the same instant, NULL and garbage stay, and a second init
logs `updated=0`. `tests/test_ingestion.py::TestCreatedAtIsUtc` commits files with fixed `-05:00` and `+01:00` author
dates and checks both git lookups and the stored rows' order.

All were red before the change (17 failed, then 3 more for the tightened bound test). Putting the raw `%aI` back in
the two ingest functions turned all four `TestCreatedAtIsUtc` tests red again, the order test with
`['src:late.md', 'src:early.md'] != ['src:early.md', 'src:late.md']`; restoring it turned them green. Full suite:
812 passed.

## 5. Review fix

The branch review found that `datetime.astimezone(UTC)` raises `OverflowError` when the UTC instant falls outside
years 1-9999, for example a `9999-12-31T23:59:59-05:00` bound used as "no limit". That escaped `query_documents` as a
500. `to_utc_iso` now catches it and returns the value as written, so the bound still works as an open-ended limit.
Three new cases failed with `OverflowError: date value out of range` before the fix and pass after.

## 6. What is deliberately not done

- No `julianday()` in queries: the user chose UTC at ingest plus the backfill.
- `modified_at` is untouched; it was already UTC.
- An unparseable `created_at` is left as written and warned about on each start, not deleted; the real data has none.
