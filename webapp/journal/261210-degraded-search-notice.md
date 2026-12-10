# 2026-12-10 — Search panel shows when a search ran degraded

> Purpose
>
> Records the fix for issue #27 (run `manual-20261210T173934Z`, unit W5).

## 1. The bug

- The docs server sets `X-Search-Degraded` on `/api/search` when a search stage fails (e.g. Chroma is down, so the dense
  leg is skipped). `proxyGet` rebuilt every response with only `Content-Type`, so the header never reached the browser.
- `searchDocuments` returned a bare array, so the flag had nowhere to go even if forwarded. Users got weaker results with
  no hint.

## 2. The fix

- **Opt-in headers.** `proxyGet(path, passHeaders)` copies only the named upstream headers, and only when present. The
  search route passes `X-Search-Degraded`. Copying all upstream headers was rejected: it would leak whatever the server
  adds later.
- **New return shape.** `searchDocuments` returns `SearchResponse`, `{ results, degraded }`. `degraded` is the list of
  failed stages from the comma-separated header, empty when it is absent. A small `apiResponse` helper does the fetch and
  error check, so the search can read headers while `apiFetch` keeps returning parsed JSON.
- **Notice.** `SearchPanel.svelte` shows a GOV.UK inset-text notice above the results while `degraded` is non-empty:
  "Part of the search service did not respond, so these results come from a reduced search. Some relevant documents may
  be missing or ranked lower than usual. Try again in a few minutes." It names no stage. It sits in a `role="status"`
  region that stays in the DOM, so screen readers announce it when it appears.
- **Stale responses.** `applyResults` (from W4) sets `degraded` beside the results, under the same request guard.
  Clearing the box resets it; an error response clears it.
- **Contract test.** `SearchResponse` is listed in `_UNMAPPED` in `server/tests/test_web_contract.py`: it is a
  client-side wrapper, and the header has its own server test.

## 3. Tests

- `server/api.test.ts`: a listed header passes, an unlisted one is dropped, a listed but absent one is not invented, and
  no header passes when none is listed.
- `proxy-routes.test.ts`: the search route forwards `X-Search-Degraded`, and sends none for a healthy search.
- `api.test.ts`: the `searchDocuments` cases use the new shape; three new cases parse no, one and two stages.
- `SearchPanel.test.ts`: the notice shows when degraded and hides on a healthy response; clearing hides it; a stale
  degraded response does not show it; a stale healthy response does not hide it.

The new tests failed on the old code, or, for the guard cases, under a mutation (setting `degraded` outside the guard,
copying every upstream header, or always setting a listed header). All pass now.

## 4. What is deliberately not done

- The notice does not name the failed stage (`dense`, `rerank`): the stage names mean nothing to a reader. The list
  is kept in `searchDocuments`' result for a later use.
- `proxyGet` does not forward every upstream header: only the ones a route lists, so nothing reaches the browser by
  accident.
- Checked in a browser on 2026-12-10 against a local stack: with Chroma stopped the notice showed above 10 results;
  with Chroma up, none.
