# documentation

A personal documentation system: a server that indexes markdown from many git repos and serves it over MCP and REST,
and a web app for reading, searching and chatting with it.

## Layout

| Folder | What it is | Image |
| --- | --- | --- |
| [`server/`](server/README.md) | Python docserver: ingestion, hybrid search (SQLite FTS5 + ChromaDB), MCP tools, REST API, chat agent | `ghcr.io/johnmathews/unified-documentation-server` |
| [`webapp/`](webapp/README.md) | SvelteKit web app that proxies every request to the docserver | `ghcr.io/johnmathews/unified-documentation-webapp` |
| `journal/` | Cross-cutting development journal (repo structure, CI). Each part keeps its own `journal/` too | — |
| `.github/` | `workflows/server.yml` and `workflows/webapp.yml` test, then publish that part's image, only when that part changes; `workflows/audit.yml` audits dependencies weekly; `dependabot.yml` covers uv, npm and actions | — |

## Quick start

Full stack in Docker (Chroma sidecar, docserver, webapp):

```bash
cd server
cp config/sources.example.yaml config/sources.yaml   # then list the repos to index
docker compose up -d
```

The docserver listens on port 8085 and the webapp on port 3002. `server/README.md` covers configuration.

Local development, backend and frontend in two terminals. The backend needs a local data folder and sources file,
because its defaults (`/data`, `/config/sources.yaml`) exist only inside the container:

```bash
cd server
cp config/sources.example.yaml config/sources.local.yaml   # first time: list the repos to index
uv sync --group dev
DOCSERVER_DATA_DIR=./local-data DOCSERVER_CONFIG=./config/sources.local.yaml DOCSERVER_ACCESS_MODE=off \
  uv run python -m docserver                               # first run ingests the sources
```

```bash
cd webapp && npm install && npm run dev
```

Once `local-data/` holds a corpus, add `DOCSERVER_POLL_INTERVAL=0 DOCSERVER_INGEST_ON_START=0` to serve it without
re-ingesting. `CLAUDE.md` describes this fast path and how the two halves connect.

`DOCSERVER_ACCESS_MODE=off` lets every local request see every source. Without it the server checks Cloudflare
Access logins, its default, and refuses to start with no Access settings. Under that check a login or a service
token sees every source, and anyone else gets a read-only public demo of the public repos' docs
(`server/docs/operations.md` → *Access*).

## Documentation

- [`server/docs/`](server/docs/): architecture, operations, ADRs
- [`webapp/docs/`](webapp/docs/): architecture, development, design

## History

Until 2026-12-09 the two parts were separate repos. Their full histories were imported here, under `server/` and
`webapp/`, so `git log -- server/...` reaches back to the first commit. Commits have new SHAs; SHAs, issues and pull
requests from before the merge refer to the old repos:

- [`johnmathews/unified-documentation-server`](https://github.com/johnmathews/unified-documentation-server) at
  `e021abc22889f8a2ed542a62bf19521d4d8b3c41`
- [`johnmathews/unified-documentation-webapp`](https://github.com/johnmathews/unified-documentation-webapp) at
  `74f079639e7da3a80799e69c1115d3b911d51618`

Both old repos were archived on 2026-12-10. `journal/261209-monorepo-merge.md` records how the merge was done, and
`journal/261210-monorepo-rollout.md` how production moved to this repo.
