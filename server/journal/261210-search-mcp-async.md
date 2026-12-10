# W6: a free event loop for MCP tools, chat and reindex

> Purpose: record why the docserver's tools, chat and reindex moved off the event loop, what changed for MCP clients,
> and what was measured. Unit W6 of run `manual-20261209T221649Z`, lane a.

## 1. The problem

Every MCP tool was a plain `def`. FastMCP calls a sync tool directly on the event loop, so a search blocked the loop
while it embedded, queried Chroma and reranked. During a 1 s search `/health` took 1.00 s, and so did every other
request (red test `test_health_not_blocked_during_search`). The same was true of:

- the non-streaming `/api/chat`, whose Anthropic SDK calls are sync (1.01 s, `test_api_chat_does_not_block_health`)
- `reindex`, which ran a whole ingestion cycle (minutes) inside the tool call
- `/api/search`, `/health`'s KB reads, the tree routes, the chat inventory build and conversation writes

The two ONNX models built their session in a `functools.cached_property`, which has no lock. Once tools run on
threads, concurrent first searches each build a session: 4 threads built 4 sessions in the red test. Nothing limited
parallel inference either (4 of 4 forward passes overlapped), and each pass is the transient memory peak of a search
in a 1 GiB container.

MCP ran stateful. mcp 1.30 logs `Error in standalone SSE writer` (`anyio.ClosedResourceError`) on every client
close in that mode: 2 in the W2 smoke log for 2 sessions.

## 2. What changed

1. **Async tool shells.** Each `@server.tool()` is an `async def` that passes its sync `_<tool>_body` to
   `_run_tool(name, fn, *args)`. That helper awaits `asyncio.to_thread` and logs one event per call:
   `{"event": "mcp_tool_call", "tool", "duration_ms", "ok", "error_type"}`, at INFO, or WARNING on failure, and
   re-raises. The bodies are unchanged apart from the ones below.
2. **Background reindex.** `/rescan`'s thread body became `_start_background_cycle(supervisor, sources, force,
   origin)`.
   - Both `/rescan` and `reindex` use it.
   - `reindex(source="", force=False)` returns `{"status": "started", "force", "sources"}` or
     `{"status": "already_running"}`.
   - An unknown source raises `ValueError`, which the client sees as an error result. It no longer returns stats.
   - `ingestion_status` adds `ingestion_running`, `last_ingestion`, `last_ingestion_failure` and
     `current_progress` from the supervisor. Poll it after `reindex`.
   - The `/rescan` event names are unchanged; `reindex` logs `reindex`, `reindex_timeout` and so on.
3. **Other blocking calls on threads.** These now run through `asyncio.to_thread`:
   - `/api/chat`'s two `messages.create` calls, its tool calls and its conversation write
   - `/api/chat/stream`'s conversation write
   - `_get_cached_inventory`
   - `/api/search`
   - `/health`'s three KB reads
   - the three tree routes
4. **Model safety.**
   - Each model loads under its own `threading.Lock` (`_load()`).
   - `embedding.INFERENCE_SLOT`, a `BoundedSemaphore(1)`, wraps load and inference for both models. At most one
     forward pass runs in the process at a time.
   - `unload()` takes the slot and the lock, so it never evicts a session mid-inference.
   - `get_reranker()` is locked: the red test built 4 instances from 4 threads.
5. **Stateless MCP.** `FastMCP(..., stateless_http=True)`. The server issues no `mcp-session-id`, and each POST
   stands alone.
6. **Tests.** `_call_tool` now goes through `Tool.run`, the path FastMCP uses. The old `TestReindex` tests asserted
   the stats contract and were rewritten for the new one.

## 3. Evidence

The local server ran on port 8093 against the persisted corpus, with `stateless_http` on. A real MCP client
(`mcp.client.streamable_http`) ran two connect-call-disconnect sessions and then a search, while `/health` was
polled every 50 ms:

| Check                                        | Before (W2 smoke, red tests) | After (W6) |
| -------------------------------------------- | ---------------------------- | ---------- |
| `standalone SSE writer` errors per 2 closes  | 2                            | 0          |
| `mcp-session-id` issued                      | yes                          | no (None)  |
| `/health` behind a 1 s search (test)         | 1.00 s                       | < 0.3 s    |
| worst `/health` during a real 1.0 s search   | not measured                 | 24 ms      |
| `mcp_tool_call` events per tool call         | 0                            | 1          |
| ONNX sessions built by 4 cold threads        | 4                            | 1          |
| overlapping forward passes (4 threads)       | 4                            | 1          |

- **Confirmed:** in the smoke run, an unknown source in `reindex` came back as `isError = True` with the configured
  source list, and logged `ok=false error_type=ValueError`.
- **Confirmed:** the full suite passed (626 tests, after merging `main` b135411, including `test_web_contract.py`).
  Ruff is clean. Pyright reports no errors in the lines W6 changed.
- **Not yet verified:** prod `/health` under 100 ms during a search. That needs the W21 deploy and is W22's to
  check.

## 4. What is deliberately not done

- **`/api/documents` and `/api/files` stay on the loop.** Each is one indexed SQLite read and was not in the plan.
  Move them if W22 shows them slow.
- **No timeout on a tool's thread.** A hung Chroma call holds one worker thread. The default executor has
  `min(32, cpu + 4)` threads, so the loop itself stays free.
- **The `reindex` contract change is not yet documented.** It no longer returns stats. `server/docs/**` and the
  README belong to W19 (lane b).
- **Clients were not tested.** Checking that Claude Code (through cloudflared) and the SRE agent still connect
  statelessly is an external action after W21.

## 5. Gate round 1

The coordinator returned CHANGES with one must-fix.

- **M1, fixed in `7ac54a8`:** `_run_tool` caught only `Exception`. A cancelled call (`asyncio.CancelledError`,
  a BaseException), which happens when a client drops a slow call, was logged as `ok=true`. It now logs `ok=false`
  with `error_type=CancelledError`. Red test: `test_mcp_tool_call_event_on_cancel` (0250870). The worker thread
  cannot be stopped, so it still finishes its body.
- **N2, done:** `test_concurrent_load_builds_one_session` (one per model) calls `_load()` directly. That tests the
  load lock on its own, since the inference slot already serialises `__call__`. With the lock removed, 4 threads
  built 4 sessions.
- **N1 and N3, left as found:** the "started" race between two near-simultaneous reindex or rescan calls predates W6,
  and the supervisor still runs one cycle at a time. A cold download holding the inference slot is what the plan
  asked for.

Full suite: 629 passed. Ruff is clean.
