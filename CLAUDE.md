# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

This is the **documentation monorepo** (`johnmathews/documentation`). It holds both halves of the unified documentation
system, each in its own folder with its own `CLAUDE.md`, toolchain, docs and journal:

- `server/` — Python backend (FastMCP + REST). Read `server/CLAUDE.md`. Its decisions in force:
  `server/docs/adr/in-force.md`; its production deploy: `server/docs/operations.md` → *Production deploy*.
- `webapp/` — SvelteKit frontend. Read `webapp/CLAUDE.md`.

Until 2026-12-09 these were two repos, `johnmathews/unified-documentation-server` and
`johnmathews/unified-documentation-webapp`. Their full histories were imported under `server/` and `webapp/`, so commit
SHAs and issue or PR numbers from before that date refer to the old repos (see `README.md` → *History*).

**Image-name exception.** The Docker images keep their old names, `ghcr.io/johnmathews/unified-documentation-server`
and `ghcr.io/johnmathews/unified-documentation-webapp`, so the production compose file needs no change. This is a
deliberate exception to the global rule that images are named `ghcr.io/johnmathews/<repo-name>`.

This file covers what only makes sense at the cross-cutting level.

## Big-picture architecture

```
markdown in git repos
       │  (cloned + polled by APScheduler)
       ▼
server/ (Python, FastMCP — image: unified-documentation-server)
  ├─ ingestion.py     parses + chunks (~400 chars, 100 overlap, section/paragraph boundaries)
  ├─ knowledge_base   parent docs → SQLite (documents.db);  chunks → ChromaDB (mpnet, 768-dim)
  ├─ server.py        FastMCP (stateless HTTP) + REST + chat agent; tool logic in tools.py
  └─ conversations.db, bookmarks.db   (separate from documents.db)
                       :8080  (streamable HTTP)
       ▲
       │  proxied server-side via API_URL
webapp/ (SvelteKit, adapter-node — image: unified-documentation-webapp)
  ├─ src/routes/api/* server routes call proxyGet / proxyPost / proxyGetRaw
  ├─ src/lib/api.ts   hand-written TS types matching the backend's response shapes
  └─ src/lib/links.ts rewrites relative `[text](other.md)` to /doc/{docId} or /api/files/{docId}
```

Doc-ID scheme: `{source}:{path}` for parent docs, `{source}:{path}#chunk{N}` for chunks. The colon is load-bearing —
webapp routes (`/doc/{docId}`, `/api/files/{docId}`) depend on it. **Only chunks are in ChromaDB**; parent docs are
SQLite-only. Search and structured-query endpoints behave differently because of this — don't conflate them.

In Docker the chat endpoint also requires a Chroma sidecar service (see `server/docker-compose.yml`); two
`PersistentClient` processes on the same path corrupt the store, so the docserver and the ingestion subprocess both speak
HTTP to the sidecar. Tests fall back to in-process `PersistentClient`.

### The three databases

All three live in `DOCSERVER_DATA_DIR` (`/data` in Docker). Migrations and backups must consider each one.

| File | Holds | If lost |
| --- | --- | --- |
| `documents.db` | parent docs, chunk text, FTS5 index, metadata | **Rebuildable.** A re-ingest recreates it from the sources (with the Chroma volume) |
| `conversations.db` | chat conversations | **Irreplaceable.** Back it up |
| `bookmarks.db` | user bookmarks | **Irreplaceable.** Back it up |

## How the two halves connect

- Browser → SvelteKit server route → docserver, **always same-origin** (no CORS).
- `API_URL` env var resolves the backend:
  - Local dev: `http://localhost:8080` (the default when `API_URL` is unset; a `webapp/.env` can override it)
  - Docker: `http://docserver:8080` (compose service name)
- JSON: `proxyGet` / `proxyPost`. `proxyGet` drops upstream headers except those a route lists (`/api/search` passes
  `X-Search-Degraded`). Binary (`/api/files/`): `proxyGetRaw` — preserves `Content-Type` / `Content-Length`.
- **Identity:** every proxy call forwards the browser's `Cf-Access-Jwt-Assertion` unchanged, plus
  `X-Docs-Proxy-Secret` and `X-Docs-Client-IP` (`upstreamHeaders` in `webapp/src/lib/server/api.ts`). The server
  alone decides the scope (`server/src/docserver/access.py`, ADR 0005): a verified JWT, a listed bearer token or
  loopback is private, anything else is the read-only public demo, which sees only sources marked `public: true`. The
  webapp reads the scope from `GET /api/session` and hides write controls when it is `public`.
- **No shared schema or codegen.** TS types in `webapp/src/lib/api.ts` are hand-written to match backend response
  shapes. `server/tests/test_web_contract.py` checks them against real server responses: it catches a field one side
  drops, adds or renames, not a changed type. When changing one side, grep the other side for the field name.

## Common commands

Run from the relevant subfolder.

**Backend (`server/`)**

```bash
uv sync --group dev                              # install
DOCSERVER_ACCESS_MODE=off uv run python -m docserver   # run server (re-ingests on boot + every poll)
DOCSERVER_DATA_DIR=./local-data DOCSERVER_CONFIG=./config/sources.local.yaml \
  DOCSERVER_POLL_INTERVAL=0 DOCSERVER_INGEST_ON_START=0 DOCSERVER_ACCESS_MODE=off \
  uv run python -m docserver                     # fast local dev: serve persisted corpus, no ingestion
uv run pytest tests/ -v                          # full test suite
uv run pytest --cov --cov-report=term-missing    # with coverage (as CI runs it; off by default)
uv run ruff check src tests && uv run ruff format --check src tests   # lint + format, as CI
uv run pytest tests/test_ingestion.py::test_x -v # single test
docker compose up -d                             # full stack: chroma + docserver + webapp
```

**Webapp (`webapp/`)**

```bash
npm install
npm run dev          # SvelteKit dev server with HMR
npm run build        # production build (adapter-node)
npm test             # vitest
npm run lint         # eslint
npm run check        # svelte-check
```

**Local end-to-end:** start the backend (fast-path invocation — see *Local frontend always needs a local backend*
below), then the webapp (`npm run dev`). The webapp's `API_URL` falls back to `http://localhost:8080` when unset.

## Working across both halves

One repo, two parts. A change that spans both lands as one branch.

1. **Define the contract backend-first.** Add or change the endpoint in `server/src/docserver/server.py` with tests,
   then update the webapp's `src/lib/api.ts` types and the matching SvelteKit proxy route under `src/routes/api/...`.
2. **Verify end-to-end** with both stacks running locally. The contract test catches field drift; a changed type or
   meaning still only shows at runtime.
3. **One journal entry per part that changed**, in `server/journal/` or `webapp/journal/`, dated
   `yymmdd-descriptive-name.md` and framed from that part's perspective. The root `journal/` holds only cross-cutting
   entries (repo structure, CI, the merge itself).
4. **Land on `main` with a `--no-ff` merge** of the work branch, then push (see *Shipping*).

CI is split by part: `.github/workflows/server.yml` and `webapp.yml` each run only when their folder changes, and a
change to prose alone (`**/*.md`, `docs/`, `journal/`) runs neither. `server.yml` also runs when
`webapp/src/lib/api.ts` changes, because the web contract test reads it. Each runs its tests, then publishes its image.
`audit.yml` runs pip-audit and npm audit every Monday. It blocks no merge. The server job goes red when any advisory
has a fixed release; the webapp job only for a high or critical production advisory with a fix in the current major.
The ruff-format baseline commit is listed in `.git-blame-ignore-revs`; run
`git config blame.ignoreRevsFile .git-blame-ignore-revs` once to make blame skip it.

## Local frontend always needs a local backend

If you spin up a local webapp instance — for Playwright, visual UI checks, screenshots, manual verification, or any
other reason — you **must** also start the backend from `server/`, or `docker compose up -d`. For UI work, **use the
fast-path invocation** — the bare `uv run python -m docserver` re-ingests (embedding-model load + git-fetch of every
source + re-embed of changed docs) on boot and every poll interval, which makes the laptop hot and slow for no benefit
when the corpus is already built:

```bash
DOCSERVER_DATA_DIR=./local-data DOCSERVER_CONFIG=./config/sources.local.yaml \
  DOCSERVER_POLL_INTERVAL=0 DOCSERVER_INGEST_ON_START=0 DOCSERVER_ACCESS_MODE=off \
  uv run python -m docserver
```

This serves the persisted corpus and never auto-ingests. POST `/rescan` (or drop the two ingestion flags for one run)
when you actually need fresh docs. Keep `DOCSERVER_ACCESS_MODE=off` on every local run: the default, `enforce`,
refuses to start without Cloudflare Access settings. To see the public demo locally, see
`server/docs/operations.md` → *Trying public scope locally*. Full rationale in `server/docs/operations.md` → *Fast local development*. The webapp has no
mock data layer; every route proxies to the docserver, and without it pages render empty / error states that don't
reflect real UI behaviour. This applies to every form of frontend-only check, including ones that "feel" purely visual.

## Pitfalls

- Frontend is **SvelteKit**, not Vue or React. Components are `.svelte`; reactive state uses Svelte 5 runes
  (`stores.svelte.ts`).
- `conversations.db` and `bookmarks.db` are separate from `documents.db`, and unlike it they cannot be rebuilt (see
  *The three databases*).
- The doc-ID colon must not be url-encoded away by router or fetch code.
- `server/config/` is bind-mounted read-only at `/config` in Docker (`sources.yaml`, optional `document-types.yml`);
  editing either requires `docker compose restart docserver` to take effect. `config/sources.local.yaml` is the
  gitignored local-dev variant.
- Never run `git add` from a parent folder that still holds nested `.git` folders: git records gitlinks instead of
  files.

## Shipping

- **Lands by:** direct push. Merge the work branch into `main` with `--no-ff`, then push `main`. No pull requests.
- **Environments:**
  - images: each push to `main` that changes `server/` or `webapp/` code (or `webapp/src/lib/api.ts`, which also runs
    `server.yml`) runs that part's workflow, which tests, then pushes `:latest` and a `sha-*` tag. Check:
    `gh run list -R johnmathews/documentation --workflow server.yml --branch main --limit 1` (or `webapp.yml`).
  - production (infra VM): both services run `:latest`. Once home-server PR #601 is live, What's Up Docker deploys
    each new green `:latest` within minutes, so a merge to `main` that changes a part's code deploys that part. Until
    then it is manual: nothing on infra pulls on its own, so run `docker compose pull` and `up -d` there. Pinning a
    `sha-*` tag: `server/docs/operations.md` → *Production deploy*. Check: `mcp__sre-agent__container_status` for the
    containers `documentation-server` and `documentation-webapp`, and compare the running image digest with the
    latest `main` CI run.

## Conventions (from global CLAUDE.md)

Python 3.13, `uv` only, type annotations, `pytest` + `coverage`. Tests alongside code. `docs/` and `journal/` kept
current in each part. Both images are published to GHCR via GitHub Actions on push to `main` (names as above).
