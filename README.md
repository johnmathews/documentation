# documentation

A personal documentation system: a server that indexes markdown from many git repos and serves it over MCP and REST,
and a web app for reading, searching and chatting with it.

## Layout

| Folder | What it is | Image |
| --- | --- | --- |
| [`server/`](server/README.md) | Python docserver: ingestion, hybrid search (SQLite FTS5 + ChromaDB), MCP tools, REST API, chat agent | `ghcr.io/johnmathews/unified-documentation-server` |
| [`webapp/`](webapp/README.md) | SvelteKit web app that proxies every request to the docserver | `ghcr.io/johnmathews/unified-documentation-webapp` |
| `journal/` | Cross-cutting development journal (repo structure, CI). Each part keeps its own `journal/` too | — |
| `.github/workflows/` | `server.yml` and `webapp.yml`: test, then publish that part's image, only when that part changes | — |

## Quick start

Full stack in Docker (Chroma sidecar, docserver, webapp):

```bash
cd server
cp config/sources.example.yaml config/sources.yaml   # then list the repos to index
docker compose up -d
```

The docserver listens on port 8085 and the webapp on port 3002. `server/README.md` covers configuration.

Local development, backend and frontend in two terminals:

```bash
cd server && uv sync --group dev && uv run python -m docserver
cd webapp && npm install && npm run dev
```

`CLAUDE.md` describes how the two halves connect and the fast local-dev mode that skips ingestion.

## History

Until 2026-12-09 the two parts were separate repos. Their full histories were imported here, under `server/` and
`webapp/`, so `git log -- server/...` reaches back to the first commit. Commits have new SHAs; SHAs, issues and pull
requests from before the merge refer to the old repos:

- [`johnmathews/unified-documentation-server`](https://github.com/johnmathews/unified-documentation-server) at
  `e021abc22889f8a2ed542a62bf19521d4d8b3c41`
- [`johnmathews/unified-documentation-webapp`](https://github.com/johnmathews/unified-documentation-webapp) at
  `74f079639e7da3a80799e69c1115d3b911d51618`

`journal/261209-monorepo-merge.md` records how the merge was done.
