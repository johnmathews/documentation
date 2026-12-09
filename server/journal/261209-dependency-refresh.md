# 2026-12-09 — Dependency refresh within current majors, format baseline

## 1. Why

The evaluation (F8, F16, F31) found the lock months stale, with fixable advisories in starlette, python-multipart,
urllib3, pyjwt, cryptography, filelock and others. Coverage settings also made single-test runs slow, and the code had
never been through `ruff format`.

## 2. What

- **Bounds.** `mcp[cli]>=1.30.0,<2`, `anthropic>=0.100.0,<1`, `huggingface-hub>=1.14.0,<2`, dev `ruff>=0.15.12,<0.16`.
  Then `uv lock --upgrade`: mcp 1.27.0 → 1.30.0, anthropic 0.100.0 → 0.125.0, huggingface-hub 1.14.0 → 1.33.0,
  gitpython 3.1.50 → 3.2.1, starlette 0.52.1 → 1.10.0 (through mcp).
- **Transitive majors kept.** The refresh also moves cryptography, filelock, oauthlib, protobuf, python-dateutil, rich,
  websockets, kubernetes, importlib-resources and rpds-py up a major. Three of them (cryptography, filelock, oauthlib)
  are needed for advisory fixes. The user chose to keep the full refresh, on condition that the smoke tests run
  against a real Chroma sidecar, since protobuf moved from 6 to 7.
- **pip-audit:** only chromadb 1.5.9 remains (5 advisories, no fixed release). Before: 147 advisories with a fix.
- **Format baseline.** `ruff format src tests` reformatted 16 files in one commit, listed in the root
  `.git-blame-ignore-revs`. CI now runs `ruff format --check`.
- **Coverage (F31).** `--cov` left pytest's `addopts`, so a single test runs without a coverage pass.
  `[tool.coverage.run] source` names the `docserver` package instead of a path. CI runs
  `pytest --cov --cov-report=term-missing`: 86%.
- **Weekly audit.** Root `.github/workflows/audit.yml` runs pip-audit every Monday and on dispatch, failing only on
  advisories with a fixed release.

## 3. Verification

- 525 tests pass on the new lock; ruff check and format check are clean.
- Live smoke on the new lock, against a `chromadb/chroma:1.5.8` sidecar with `DOCSERVER_CHROMA_HOST/PORT` set
  (`ChromaDB connected via HttpClient`):
  - MCP over streamable HTTP with the mcp 1.30 client: `initialize` (protocol 2025-11-25), `list_tools` (7 tools),
    `search_docs` returning 10 results. Chroma logged the query POSTs.
  - `POST /api/chat/stream` with a real key (`claude-haiku-4-5`): HTTP 200 SSE with 8 events, `search_docs` then
    `get_document` tool calls, then the reply.

## 4. Surprises

- **ERROR log on every MCP session close.** With mcp 1.30 the server logs `Error in standalone SSE writer`
  (`anyio.ClosedResourceError`) each time a client ends its session. The call succeeds. The pre-refresh lock does not
  log it, with either client version. W6 makes MCP stateless, which removes the standalone SSE stream that raises it.
- **A bad Anthropic key crashes startup.** `_probe_chat_model` catches `NotFoundError` and `APIConnectionError` but
  not `AuthenticationError`, so an invalid `ANTHROPIC_API_KEY` (including the README's suggested `unset`) stops the
  server at boot. This predates the refresh. It is reported for a later unit, not fixed here.
- **Test warning.** Starlette 1.x deprecates `httpx` in `starlette.testclient` in favour of `httpx2`. It is a warning
  only.
