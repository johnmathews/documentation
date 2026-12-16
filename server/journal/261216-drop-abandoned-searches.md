# Drop searches whose caller has gone, and log the slot wait

> Purpose
>
> Records why `/api/search` now stops a search whose client has disconnected, how the check works under uvicorn,
> and the new `slot_wait_ms` log field. Fixes F3 and F4 of run `manual-20261216T091407Z` (unit W3, issue #48).

## 1. The defects

- **F3.** `/api/search` ran its search on a worker thread and never asked whether the client was still there. On
  2026-12-14, eleven type-ahead searches for prefixes of one question each ran to the end, holding the public gate and
  `INFERENCE_SLOT` for results nobody read. The one search still wanted queued behind them, with `rerank_ms` 6–9 s
  against 1.4–2.9 s alone.
- **F4.** `embed_ms` and `rerank_ms` time the whole model call, which first waits for `INFERENCE_SLOT`. A queued
  search read as slow compute.

## 2. The change

- `api_search` starts a watcher task beside the search thread. It polls `request.is_disconnected()` every 100 ms and
  sets a `threading.Event` when the client has gone; the task is cancelled when the search returns.
- The search checks the event after the public gate admits it (`gate`), before the query embedding (`embed`), on
  getting `INFERENCE_SLOT` for it (`embed_slot`), before the rerank (`rerank`) and on getting the slot for the rerank
  (`rerank_slot`). Once it is set, the search runs no more model work and returns no results, with
  `SearchOutcome.abandoned` naming the stage.
- `api_search` then logs `search_abandoned` (INFO, with `stage`, `where`, `duration_ms`, `slot_wait_ms`) instead of
  an `api_search` line, and answers 499. An abandoned search is not counted in `search_health()`, so it is neither a
  search nor a degraded one in `/health`.
- `embedding.py` gains `SlotWait` and `inference_slot()`. A search passes one `SlotWait` to the query embedding and
  the rerank. Each call adds the time it took to get the slot, and checks the event once it has it, before any model
  work. The check raises `SearchAbandoned`, which `rerank_detailed` and the dense leg pass on rather than reporting as
  a degraded stage. Ingestion's `__call__` still takes `INFERENCE_SLOT` directly.
- `SearchTimings.slot_wait_ms` is that summed wait, in every `search` and `api_search` log line. `embed_ms` and
  `rerank_ms` keep their meaning and still include the wait, so Loki history stays comparable and compute is
  `embed_ms + rerank_ms - slot_wait_ms`.
- `search_documents_detailed` takes `abandoned` as an optional keyword (default None: no check). `search_detailed`
  (MCP and chat) measures `slot_wait_ms` but takes no event.

## 3. How the check behaves under uvicorn

Read in the installed sources: Starlette 1.10's `is_disconnected()` calls `receive()` inside an already-cancelled
cancel scope, so it returns at once. uvicorn 0.56's `receive()` (httptools and h11 alike) returns `http.disconnect`
once `connection_lost` has marked the cycle disconnected. The first call takes the GET's empty `http.request`
message, which `api_search` never reads. Confirmed by a probe under real uvicorn with both HTTP implementations: a
client that hangs up is seen on the first poll after it. An end-to-end run of the real app under uvicorn, with
`INFERENCE_SLOT` held, logged `search_abandoned stage=embed_slot slot_wait_ms=1016` and ran no embedding or rerank.

## 4. Tests

- `tests/test_knowledge_base.py`: an event set before the search, after L1 and while the search queues for the slot
  (at the embedding and at the rerank) stops it at `embed`, `rerank`, `embed_slot` and `rerank_slot`, with no
  embedding or rerank forward pass and no `search_health` count. An event never set changes nothing. A fake clock
  shows `slot_wait_ms` sums the waits and leaves out the work.
- `tests/test_server.py`: an ASGI client that hangs up while the search waits at the public gate or for the slot gets
  499, runs no model and logs `search_abandoned` with the stage and no `api_search`. A client that stays gets the
  search as before. A failing disconnect check logs `disconnect_watch_failed` and the search still answers.
  TestClient cannot drive these: it never reports a disconnect while the app runs.
- `slot_wait_ms` joined the fields every search log line must carry.

## 5. Not changed

MCP and chat searches have no disconnect check. The gate's size, `INFERENCE_SLOT` itself, the rerank candidates and
the stage timings' meaning are unchanged.
