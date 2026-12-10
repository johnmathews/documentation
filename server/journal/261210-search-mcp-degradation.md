# W9: visible search degradation, type-sync repair, no CORS

> Purpose: record how a failed search stage now reaches every caller, how a failed Chroma type sync repairs itself,
> why CORS went, and how a rejected API key no longer stops the server. Unit W9 of run
> `manual-20261209T221649Z`, lane a.

## 1. The problems

1. **A failed search stage was silent.**
   - `SearchOutcome.degraded` already named the failed stage (`embed`, `dense`, `bm25`, `rerank`), but only the
     log line carried it.
   - With Chroma down, `search_docs` answered from BM25 alone and nothing said so. Neither the MCP client, the
     chat model, `/api/search` nor `/health` could tell.
2. **A failed type sync was hidden.**
   - `_sync_chroma_types` swallowed a Chroma error, and the backfill stored the new config hash anyway.
   - SQLite then held the new types and Chroma the old ones, so the dense leg's type filter disagreed with BM25's.
   - Nothing would ever retry: the hash matched, and SQLite had no changes left to push.
3. **A rejected API key stopped the server.**
   - `run_server` calls `_probe_chat_model`, which caught only `NotFoundError` and `APIConnectionError`.
   - A 401 escaped, and the process exited at startup.
4. **CORS served nothing.**
   - The webapp calls the API from its server routes, same-origin.
   - The `Access-Control-Allow-Origin: *` headers and the OPTIONS branches only widened who could call the API from
     a browser.

## 2. What changed

1. **Errors per stage.**
   - `SearchOutcome.errors` maps each failed stage to `"<ExceptionType>: <message>"`.
   - `rerank_detailed` returns the error text, or None, where it used to return a flag.
2. **`kb.search_health()`.** Counters since start (`searches`, `degraded_searches`) plus:
   - `last_search_at` and `last_search_degraded`;
   - the last degradation: `last_degraded_at`, `last_degraded_stages` and `last_errors`. These outlive a later
     healthy search.
3. **Every caller sees it.**
   - `search_docs`, for both MCP and chat, starts with `Note: search degraded — <stages> failed; …`.
   - `/api/search` sets `X-Search-Degraded: <stages>`.
   - `/health` gains a `search` object, and turns `healthy` into `degraded` while the last search was degraded.
4. **The type sync repairs itself.**
   - `_sync_chroma_types` returns False on failure.
   - The backfill then keeps the old hash and sets `doc_types_chroma_dirty=1` in `meta`.
   - The next start runs again and calls `_reconcile_chroma_types`. It pages through Chroma 500 records at a time
     and sets each chunk's `type` to its SQLite value. The flag clears and the hash is stored only once Chroma
     agrees.
5. **The probe survives a bad key.**
   - A 401 or 403 sets `chat_model_valid=false` with a "rejected the API key" error, and `/api/chat` returns 503.
     `/health` gains `chat_available`.
   - Any other `APIError` (such as a 529) counts as transient, like a network error.
6. **CORS removed.**
   - `_cors_json` became `_json`, without headers.
   - The OPTIONS methods and branches are gone (six routes), along with the SSE response's CORS headers. OPTIONS now
     answers 405.
7. **Date check tightened.** This follows the W8 landing. `fromisoformat` also accepts `20261201`, week dates and a
   space separator, which compare wrongly against the stored `YYYY-MM-DDTHH:MM…` strings. `_require_iso_date` now
   also requires the extended form. Red `c11e6d6` / fix `4ea8d54`.

8. **Gate notes, folded in before landing.**
   - **N1:** `/health` turns `degraded` for a degraded last search only within `_SEARCH_DEGRADED_WINDOW_S` (15
     minutes). Without the window, one blip on a quiet server would leave it degraded until the next clean search,
     and the SRE agent alerts on that. `search.last_degraded_at` is always reported.
   - **N2:** `_sync_chroma_types` now gets and updates in batches of 500, as the reconcile does. A single call over
     thousands of changed chunks would exceed Chroma's maximum batch.
   - Red `977f7e3`, fix `95f51f7`; 781 tests pass.

## 3. Evidence

These ran against the local corpus, with a real Chroma server on :8094 and the docserver on :8093.

- **Confirmed:** with Chroma running, `search_docs` has no note, `/api/search` has no `X-Search-Degraded`, and
  `/health` reports `search.last_search_degraded=false`.
- **Confirmed:** after the Chroma process was killed:
  - `search_docs` begins `Note: search degraded — dense failed`;
  - `/api/search` sends `x-search-degraded: dense`;
  - `/health` reports `degraded`, `last_degraded_stages=["dense"]` and
    `last_errors={"dense": "ConnectError: [Errno 61] Connection refused"}`.
- **Confirmed:** with `doc_types_chroma_dirty=1` set before start, startup logged `doc_types_chroma_reconciled`
  (`fixed=0`) and removed the flag. Nothing had actually drifted in this corpus; the unit tests cover a real drift
  (`test_backfill_retry_reconciles_chroma`, `test_reconcile_pages_through_chroma`).
- **Confirmed:** with a fake `ANTHROPIC_API_KEY`, the real API returned 401 (`chat_model_probe_auth_failed`). The
  server started; `/health` reported `chat_available=false`, and `POST /api/chat` returned 503.
- **Confirmed:** `/health`, `/api/search`, `/api/sources/tree` and `/api/conversations` carry no `access-control`
  header. OPTIONS on `/api/chat`, `/api/chat/stream` and `/api/bookmarks` returns 405.
- **Confirmed:** the full suite passes (777 tests, with `main` `1103fbb` merged in) and ruff is clean. Red tests: `6f6c776`; green: `4d3c073`.

## 4. What is deliberately not done

- **`/health` reads `error` in fast local mode.** With polling off, no source has a check status, so every source
  is `unknown` and the overall status is `error`. This predates W9; it was seen during the run above.
- **No retry until the next start.** A dirty type sync is retried only at the next start (the backfill runs in
  `init_app`), not by the poll cycle.
- **The webapp ignores the header.** It does not read `X-Search-Degraded` yet, and its proxy may not forward the
  header. That is webapp work.
- **One process only.** `search_health()` counts searches in this process alone; the ingestion subprocess's
  searches, if any, are not included.
