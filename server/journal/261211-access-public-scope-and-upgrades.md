# Access check, public scope and the mcp 2 upgrade

> Purpose: record what the server gained in run `manual-20261210T221208Z` (issues #20, #21, #23): the dependency
> majors, the in-app access check, the filtered public scope and the demo's limits. Units W1, W3, W4 and W5. W6
> (search latency) has its own entry.

## 1. Why

- **#20:** mcp, anthropic and huggingface-hub each had a new major.
- **#21:** Cloudflare Access guarded the app only at the edge. The server checked nothing, so any LAN host reached
  every private doc on `:8085` with no login.
- The owner also asked for a public demo built from the public repos only, on the same instance, with a limited
  chat. The design is in [ADR 0005](../docs/adr/0005-access-model-and-public-scope.md).

## 2. W1: mcp 2, anthropic 2, huggingface-hub 2 (`d199324`)

- `FastMCP` became `MCPServer`, and the transport options moved off its constructor.
- `build_app()` is now the one place the ASGI app is built, and `run_server` serves it with uvicorn. That gave W3 one
  app to wrap, `/mcp` and REST together.
- mcp 2 passes only its own `ToolError` text to clients. A test saw `get_document` on a missing ID reach the client
  as "Error executing tool get_document", so `_run_tool` re-raises `tools.ToolError` as mcp's.
- anthropic 2 needed no code change. pip-audit listed the same 9 chromadb and orjson advisories as before.

## 3. W3: who is calling (`5ee9794`)

- `access.py` verifies Cloudflare Access JWTs in the app: RS256 only, keys from the team JWKS (cached an hour,
  refetched at most once a minute), `iss` exact and `aud` from an allow-list. Bearer service tokens are stored as
  SHA-256 and compared in constant time. A loopback peer is private.
- `AccessMiddleware` builds a frozen `Scope` per request and logs one `access_decision` line with a label, never a
  token or an email. Tool bodies read the scope from a context variable that `asyncio.to_thread` carries over.
- uvicorn runs with `proxy_headers=False`, so `X-Forwarded-For` cannot claim loopback.
- Modes `off`, `log` and `enforce`, default `enforce`. `log` and `enforce` refuse to start without a team domain and
  an AUD. Existing app tests run in `off`. `test_access.py` adds 77 tests with a local RSA key and a fake JWKS.

## 4. W4: public scope (`a1a1b3f`)

- Every `KnowledgeBase` read method takes `allowed_sources` with no default. An empty set reads nothing.
- Search filters inside both legs (Chroma `source $in`, FTS5 `source IN`). A filter after fusion would starve public
  results whenever private docs rank first.
- A private or unknown name or doc ID gets the same 404. Writes and the owner's data (rescan, reindex,
  `ingestion_status`, bookmarks, conversations) get one refusal message. The MCP `instructions` no longer list
  sources, and the chat inventory cache is keyed by scope.
- `test_public_scope.py` calls every route and MCP tool anonymously against one public and one private source. With
  the BM25 or the Chroma filter removed by hand it showed 6 failures.

## 5. W5: the demo's limits (`42521ee`)

- Public chat never touches `conversations.db` and ignores a passed `conversation_id`.
- `public_limits.py`: 10 chats per visitor per rolling hour and 200 a day across visitors by default, in memory. A
  refused chat does not count. The stream endpoint refuses before it opens.
- Public chat uses `claude-haiku-5-5` by default, 3 tool rounds, 2,000-character messages and 20,000 characters of
  history, and sends `x-llm-user: demo` so llm-gateway books it apart from the owner.
- Public searches pass a gate before the models (one running, two waiting), so a burst of demo searches cannot hold
  `INFERENCE_SLOT` against private callers.

## 6. Differences from the plan

- The plan had public `/health` return only `status` and `chat_available`. It also returns each public source's
  name, `repo_url` and `branch`, because the webapp's "View on GitHub" link needs them. The names are public anyway.

## 7. W6: search latency

See the W6 entry.

## 8. State at the end of these units

- The W1 to W5 commits record the server suite green on the new majors. Nothing is deployed yet: production still
  runs the previous image.
- Rollout order: home-server access settings in `log` (draft PR #602), then this image, then `enforce` with the docs
  ports firewalled, then the public route. Rollback at any step is `DOCSERVER_ACCESS_MODE=log`.
- A local run now needs `DOCSERVER_ACCESS_MODE=off`, which the docs and the fast-path commands now say. Without it
  the server exits with `config_invalid`, checked by hand on 2026-12-11.
