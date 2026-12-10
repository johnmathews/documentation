# 2026-12-10 — Search panel drops stale responses

> Purpose
>
> Records the fix for issue #25 (run `manual-20261210T173934Z`, unit W4).

## 1. The bug

- **Out of order.** `SearchPanel.svelte` awaited `searchDocuments` with no request id. When a slow request for an older
  query finished after a newer one, it overwrote the newer results.
- **Cleared box.** Clearing the box reset the results, but a request already in flight could still land and bring them
  back.
- **Spinner.** The `finally` of an older request set `searching = false` while the newest request was still running.

## 2. The fix

- **One counter.** `latestRequest` is bumped by every search (`runSearch`, used by the debounce and by submit), by
  each keystroke that schedules a search, and by the clear path in `handleSearch`. A response, an error or a `finally` from an older request changes nothing.
- **One landing place.** `applyResults` is the only place a fresh response is written to state, so later changes (a
  degraded-search notice, W5) set their state beside it.

## 3. Tests

Four tests in `SearchPanel.test.ts` resolve deferred `/api/search` fetches by hand, with fake timers for the 300 ms
debounce:

- two searches resolving out of order show the second query's results;
- "Searching..." stays until the latest request finishes;
- an older response that lands while a newer query waits on the debounce is dropped;
- a response that lands after the box is cleared shows nothing.

All four failed on the old code and pass now. Disabling the guard makes them fail again.

## 4. What is deliberately not done

- No `AbortController`: dropping stale responses fixes what the user sees, and aborting would need a signal threaded
  through `searchDocuments`. The server still finishes each superseded search.
