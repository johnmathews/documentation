# Documentation UI

A web interface for browsing, searching, and chatting with documentation indexed by the
[documentation MCP server](../server/README.md), which lives beside it in `server/` of
[`johnmathews/documentation`](https://github.com/johnmathews/documentation). Built with SvelteKit and styled
after the GOV.UK Design System.

## Features

- **Folder tree** — The Files panel lists each source as the folders and files of its repo, with expand-all and
  collapse-all. `/source/<name>` shows one table per folder (Title, Filename, Modified, Created, Lines).
- **Hybrid search** — The Search panel sends the query to the server's `/api/search`. The server ranks by BM25 keywords
  and embeddings together, then reranks. Filters: source, document type, "exclude non-documentation files", and created
  or modified dates.
- **Chat** — The `/chat` page asks Claude questions about the docs. Claude searches and reads them with tools, and the
  answer streams in. Conversations are saved and listed beside the chat.
- **Bookmarks** — Bookmark a document from its page; `/bookmarks` lists them by source.
- **Journal timeline** — Cross-project chronological view of all journal entries at `/journal`.
- **Print view** — Print button in the top bar produces clean output: all chrome hidden, compact 12pt typography, light
  colours forced, page break control on code blocks and headings.
- **Responsive** — Desktop 3-panel layout, tablet overlay drawers, mobile full-screen panels with swipe gestures and 44px
  touch targets.
- **Dark mode** — Toggle in the top bar, persisted to localStorage.
- **Resizable panels** — On desktop, drag the edge of the Files or Search panel to resize it, or focus the edge and use
  the arrow keys, Home and End. Widths are kept in localStorage.

## Quick Start

Requires the documentation MCP server running locally (default port 8080).

```bash
npm install
npm run dev
```

The dev server starts at `http://localhost:5173` and proxies API requests to the backend configured in `.env`:

```
API_URL=http://localhost:8080
```

## Docker Deployment

Both services run in the one compose stack, `server/docker-compose.yml`:

```bash
cd ../server
docker compose up -d
```

| Service                            | Internal Port | Mapped Port |
| ---------------------------------- | ------------- | ----------- |
| `docserver` (MCP server)           | 8080          | 8085        |
| `documentation-webapp` (this app)  | 3000          | 3002        |

The UI connects to the backend via the Docker network at `http://docserver:8080`. The Docker image is built and pushed to
`ghcr.io/johnmathews/unified-documentation-webapp` on every push to `main`.

## Commands

| Command                 | Description                                           |
| ----------------------- | ----------------------------------------------------- |
| `npm run dev`           | Start dev server with HMR                             |
| `npm run build`         | Production build                                      |
| `npm run preview`       | Preview production build locally                      |
| `npm test`              | Run test suite (vitest)                               |
| `npm run test:e2e`      | Run the Playwright end-to-end tests                   |
| `npm run test:coverage` | Run the tests with a coverage report                  |
| `npm run check`         | Type and a11y check (svelte-check); fails on warnings |
| `npm run lint`          | Run ESLint                                            |

The server's `tests/test_web_contract.py` also checks this app's `src/lib/api.ts` types against real server
responses, so a contract change fails in `server/` CI as well.

## Environment Variables

| Variable            | Where        | Description                                    |
| ------------------- | ------------ | ---------------------------------------------- |
| `API_URL`           | UI container | Backend URL (default: `http://localhost:8080`) |
| `ANTHROPIC_API_KEY` | MCP server   | Required for the chat/RAG endpoint             |
| `PORT`              | UI container | Server port (default: `3000`)                  |

## Architecture

SvelteKit with adapter-node for Docker deployment. Server-side routes proxy all `/api/*` requests to the MCP server
backend, eliminating CORS concerns and keeping the backend URL as a runtime config. See
[docs/architecture.md](docs/architecture.md) for full details, and [docs/development.md](docs/development.md) for local
setup, the project structure and logs.
