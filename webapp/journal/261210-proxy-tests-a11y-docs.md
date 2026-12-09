# 2026-12-10 — Dead routes gone, contract and proxy tests, accessible splitters, docs refresh

> Purpose
>
> Records W14–W18 of run `manual-20261209T221649Z` (lane C), following W13 in
> [`261210-contract-alignment.md`](261210-contract-alignment.md). Each unit passed the coordinator's gate in round 1.

## 1. W14 — dead code removed

- **Deleted.** `src/routes/api/tree/+server.ts` and `src/routes/api/chat/+server.ts` had no caller, and neither did
  `sendChat` in `src/lib/api.ts`. Chat only uses `/api/chat/stream`.
- **Kept.** `ChatResponse` stayed, because the stream's `reply` event carries that shape.

## 2. W15 — the contract test

- **What it does.** `server/tests/test_web_contract.py` (server CI) parses this app's `src/lib/api.ts` with regexes and
  compares it with real responses from a seeded server. It checks:
  - every interface is either mapped to an endpoint or listed with a reason;
  - every declared field is sent, and every required field is always sent;
  - `TreeDocument` and `SearchResult` declare exactly the keys sent (contracts C2 and C1);
  - `DocType` matches the server's types, and the `ScanProgress` phases match;
  - every parameter `searchDocuments` sends is one `api_search` reads.
- **Shown red, confirmed.**
  - Dropping `created_at` from the C2 SELECT failed 2 tests.
  - Dropping `size_bytes` from `TreeDocument` failed 1.
  - The pre-W13 `api.ts` failed 1.
- **Why the plan changed.** The plan had `TreeDocument` drop `source` and `size_bytes`. That conflicted with C2, which
  sends them. After a SURPRISE, the user approved mirroring C2's nine fields.

## 3. W16 — proxy route and hook tests

- **New tests:**
  - `src/lib/server/api.test.ts` covers the proxy helpers.
  - `src/routes/api/proxy-routes.test.ts` covers all 13 routes: upstream URL and method, the 502 body, SSE passed
    through unbuffered, and 404/503 passed through. It fails when a `+server.ts` has no case.
  - `src/hooks.server.test.ts` covers the server hooks.
- **Coverage.** Line coverage is 100% on `server/api.ts`, `hooks.server.ts` and each of the 13 routes (re-measured at
  wrap-up with `vitest --coverage`, json-summary). A buffering mutant of chat/stream and a wrong-body 502 mutant were killed after the gate
  notes.

## 4. W17 — accessibility

- **Help text.** The focusable `role="img"` `(?)` icon is replaced by a native `<details>` ("What does this
  exclude?") in the GOV.UK Details style. It also says a chosen type wins over the checkbox.
- **Resize handles.** Both are now WAI-ARIA window splitters (`src/lib/resize.ts`):
  - `role="separator"` with the value attributes;
  - arrow keys (Shift for a bigger step), Home and End;
  - pointer capture for dragging, and `touch-action: none`.
  - `tabIndex` is set by the action, because Svelte's checker warns on any focusable separator.
- **Gate notes fixed.**
  - Alt/Ctrl/Meta+Arrow is left to the browser, so Back still works.
  - A handle removed mid-drag commits its width.
- **`npm run check`.** It now has `--fail-on-warnings` and ends 0/0. A planted warning gave rc 1.
- **Verified live.** Tried in a browser against a local backend: keys moved the width 384→400→464 px, and a mouse
  drag moved it 464→404→364 px and saved it.

## 5. W18 — docs

- **What was updated.** README, `docs/architecture.md` and `CLAUDE.md` now describe the code:
  - search is BM25 + embeddings + RRF + rerank;
  - type filtering is server-side through `exclude_types`;
  - the 13 routes are a table;
  - chat uses `/api/chat/stream`;
  - the splitter is described;
  - `API_URL` defaults to `:8080`.
- **Second pass.** The gate notes and an independent `/done` audit found more:
  - `docs/development.md` listed the deleted routes;
  - `upstream_call` was described as logging every call, but it logs only 4xx/5xx and slow calls;
  - five route-note imprecisions.
  All are fixed.

## 6. Checks at wrap-up (confirmed)

- **Tests.** `vitest --coverage` rc 0, 412 tests. Server `pytest tests/` rc 0, 586 passed.
- **Lint and types.** `npm run check` 0 errors and 0 warnings. `npm run lint` and ruff on the contract test are clean.
- **Integration.** The coordinator's run on main + lane A + lane C was green: server 616, webapp 412.

## 7. What is deliberately not done

- **"Before" date filters.** They drop the boundary day, and a fix needs a product decision on what "before"
  means.
- **Search request sequencing.** A slow, older response can overwrite a newer one. It predates this work and is
  out of scope.
- **Resize handle hit area.** Only about 3 px of each handle is grabbable, because the aside's `overflow-x: hidden`
  clips the outer half. Widening it is a visual change, which needs a mockup first.
- **Contract-test extras.** The `ScanTriggerStatus` literals and a wider `_EXACT` set were optional and left for later.
- **Docs outside lane C.** `server/docs/architecture.md` (tree and search shapes), `server/CLAUDE.md`, and the
  root `CLAUDE.md` ("planned web contract test", "a mismatch only surfaces at runtime") are stale. They belong to
  other lanes and were handed to the coordinator.
