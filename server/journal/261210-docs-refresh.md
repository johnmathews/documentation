# Server docs refresh after the monorepo round (W19)

## 1. Why

Run manual-20261209T221649Z changed much of the server's surface in one day, across three lanes:

- the monorepo move and CI (U0)
- search telemetry and correctness (W4, W5)
- a free event loop with async `reindex` and `/rescan` (W6)
- one tool implementation for chat and MCP (W7)
- `query_docs` date filters and tool annotations (W8)
- visible search degradation, no CORS and a chat probe that survives a bad key (W9)
- resumable ingestion and the watchdog (W10, W11)

`server/README.md`, `server/docs/` and both `CLAUDE.md` files still described the state before all of it. W19 waited for
W9 so that it documents the final tool contracts (C5).

## 2. What

- **`README.md`:**
  - all seven tools with their current parameters, clamps and return shapes
  - the `search_docs` output format and its degraded note
  - the `get_document` paging, `reindex` returning at once, stateless MCP, the tool annotations
  - `query_docs` dates in extended ISO only, with the `[after, before)` day rule
  - `/health` fields, the env-var table
  - Quick Start: a missing or placeholder `ANTHROPIC_API_KEY` boots with chat off (true since W9)
- **`docs/operations.md`:**
  - `/health` with every field, including `search` and `chat_available`; the `/rescan` contract (`started`/409)
  - new sections: *Resuming an interrupted cycle*, *Ingestion limits*, *Source names*, *Concurrency and memory*,
    *Search reports degraded* and *Production deploy*
  - the log-events table (search timings, `api_search`, `mcp_tool_call`, `reindex_*`/`rescan_*`, supervisor and
    watchdog events, the doc-type repair and chat-probe events, the stage-failure events)
  - the env table now holds every `DOCSERVER_*` name in `src`
  - the CI section names `server.yml`; the volume names in backup and restore are corrected for the monorepo
- **`docs/architecture.md`:**
  - the subprocess ingestion with the watchdog and the resume marker
  - the BM25 query rules and the dense leg embedding the query itself
  - `search_detailed`, `SearchOutcome`, `rerank_detailed` and the degraded stages
  - the SQLite type deciding exclusion, and the dirty-flag reconcile
  - the tools in `tools.py` with the `MCP_CAPS`/`CHAT_CAPS` table
  - the C1 and C2 field sets, no CORS, the folder config mount
- **`docs/adr/in-force.md`:** a new digest of the four ADRs, by topic. `check_adr_digest.py server` exits 0. ADR 0002 gains a dated note that points its timeout at `DOCSERVER_INGEST_TIMEOUT`; its decision text is untouched.
- **`CLAUDE.md` (server):** module list with `tools.py`, the supervisor and the worker; `embedding.py` as the
  bi-encoder; coverage opt-in; the blame-ignore setup; OR-based BM25; the web contract test.
- **`CLAUDE.md` (root):** pointers only. The contract test now catches field drift, so "a mismatch only surfaces at
  runtime" is gone. The doc also points at the ADR digest and the production deploy section.

## 3. Sources

The coordinator routed the items from each lane's `/done` audit:

- the U0 follow-ups 1-9
- W4 and W5
- lane c's D-a to D-d
- W6 (a)-(f), W7 (a)-(f), W8 (a)-(c) and W9 (a)-(g)
- lane b's own W10 and W11 changes

Each routed item was checked against the code on `main` at `c9ec747` before it went in, not copied from the messages. Where the two
differed, the code won:

- The `search_docs` line is `doc_id | chunk | score` since W7. W5 had a `section` field.
- `api_search` logs `caller="api"`.

The production deploy section comes from reading home-server's `proxmox-setup` read-only:

- the compose file at `/srv/infra/docker-compose.yml`
- handlers with `pull: never`
- the webapp tag `infra_vm_documentation_ui_version`, which defaults to `latest`

## 4. Verification

- `python3 ~/.claude/skills/engineering-team/scripts/check_adr_digest.py server`: OK.
- README tool headings: 7; `grep -c "@server.tool" server/src/docserver/server.py`: 7.
- Every `DOCSERVER_*` name in `server/src` appears in the operations env table (scripted check).
- `## Production deploy` exists in `operations.md`.
- A separate subagent audited the six files against the code and reported 12 wrong or stale claims. Each was
  checked in the code and fixed. Some predated this round:
  - the README said local sources are pulled
  - the git sync pool was "up to 4 workers" (it is 2)
  - the embedding batch was 32 (it is 8)
  - the model directory missed its subfolder
  - `/api/documents` was said to reassemble chunks
  - a "PDF is rebuilt from chunks" claim, though PDFs have no chunks
  - the root `CLAUDE.md` pointed at a `webapp/.env` that does not exist and said `audit.yml` "gates nothing"
- The audit also found nine emitted events missing from the events table. They are now in it. Routine events (batch
  flushes, model downloads, bookmarks) stay out of the table.

## 5. What is deliberately not done

- No ADR for W9's bad-key probe or W6's async `reindex`. The digest notes the probe as an extension of ADR 0003 with
  no ADR of its own; whether either deserves one is a later call.
- The webapp's docs belong to lane c (W18) and are not touched here.
- `.github/workflows/server.yml:9` still calls the web contract test "planned". The workflow is outside W19's
  footprint, so it is left for its owner.
- The GHCR publish denial is not documented as a known issue: it is an access grant the owner makes once, and the CI
  section says which setting fixes it.
