# Monorepo merge: unified-documentation-server + unified-documentation-webapp → documentation

**Date:** 2026-12-09

## 1. What changed

`johnmathews/unified-documentation-server` and `johnmathews/unified-documentation-webapp` became one public repo,
`johnmathews/documentation`, with `server/` and `webapp/` subfolders and both full histories. The local folder
`/Users/john/projects/documentation`, which held the two repos side by side, becomes this repo's root.

- Source commits: server `e021abc`, webapp `74f0796` (both `main`, equal to GitHub on 2026-12-09, frozen until
  archive).
- History: `git filter-repo` on fresh clones. The server clone first dropped `.claude/settings.local.json` from every
  commit, then both moved into their subfolder with `--to-subdirectory-filter`. An empty root commit (`a8e947b`) is
  followed by two `--allow-unrelated-histories --no-ff` merges: `fc2ec36` for `server/`, `b44a213` for `webapp/`.
- Per-file history needs no `--follow`: `server/src/docserver/server.py` has 50 commits and `webapp/src/lib/api.ts`
  has 24, the same counts as in the old repos.
- The root holds only cross-cutting files: `.gitignore`, `CLAUDE.md`, `README.md`, this `journal/`, `.github/`.

## 2. Decisions

- **New repo, old ones archived later.** The same method as `johnmathews/journal` (its
  `journal/261111-monorepo-merge.md`), which worked.
- **Image names unchanged**, built from the `server/` and `webapp/` contexts, so the production compose needs no edit.
  The root `CLAUDE.md` records this as an exception to the global `<repo-name>` image rule.
- **Two path-filtered workflows** (`server.yml`, `webapp.yml`), each with a `test` job that `publish` needs. Prose
  (`**/*.md`, `docs/`, `journal/`) triggers neither. `webapp/src/lib/api.ts` also triggers the server workflow, for the
  web contract test planned in W15. Actions are pinned by SHA, with the same pins as the journal repo.
- **The webapp gets CI gates for the first time**: lint, `svelte-check`, vitest and build now run before its image is
  pushed. The old webapp workflow built and pushed with no tests, and tagged every build `:latest`.
- **One Dependabot config** for uv in `/server`, npm in `/webapp` and actions at `/`, with grouped updates.
- **Removed:** both old `.github/` folders and `webapp/docker-compose.yml`, which pointed at the old image name
  `documentation-mcp-server`. `server/docker-compose.yml` is the one compose file.
- **Archived:** `webapp/BUG-FILE-REVERTS.md` moved to `webapp/docs/archive/` with a superseded header.

## 3. Surprises

- **One commit dropped.** Stripping `.claude/settings.local.json` emptied one server commit, which filter-repo pruned
  (149 commits became 148). No other file was in it.
- **Root ignores.** The workspace root also holds screenshots (`*.png`), `.relay/`, `.playwright-mcp/` and
  `.engineering-team/`. The root `.gitignore` covers all four, so the switch-over neither commits nor deletes them.

## 4. The rest of U0, on the same branch

The merge was the first of three units that land together as U0 (engineering-team run `manual-20261209T221649Z`),
each cleared by the coordinator session before landing:

- **Dependency refresh (W2).** Server pins bounded within current majors and the lock refreshed (mcp 1.30.0,
  anthropic 0.125.0, starlette 1.10.0); webapp `npm audit fix` without `--force`; a `ruff format` baseline commit in
  `.git-blame-ignore-revs`; coverage on demand; a weekly `audit.yml`. Details: `server/journal/261209-dependency-refresh.md`
  and `webapp/journal/261209-dependency-refresh.md`.
- **Cross-lane seams (W3).** Search type filters, tree fields and doc-types path resolution, which the later lanes
  build on. Details: `server/journal/261209-cross-lane-seams.md`.
- **Gate rounds.** W1 needed a second round (local-dev command, a leftover `../documentation-mcp-server` path, a
  wrong claim that production uses `pull: never`, and `cancel-in-progress` on `main`). W3 needed a second round: untyped
  Chroma chunks leaked past `exclude_types` through the dense leg (confirmed with a red test, then fixed).
- **Wrap-up.** The root `.gitignore` gained `*.key`, `*.pem`, `*.secret`, `credentials.json` and `vault_password`.
  A documentation audit against the shipped code found the root README and `CLAUDE.md` missing `audit.yml`, the
  coverage command and links to the docs folders (fixed), plus stale statements in `server/docs/` and
  `webapp/docs/` (handed to the docs-refresh units W18 and W19, which own those files).
- **Verified locally at the wrap-up** (confirmed): server 550 passed, coverage 87%, ruff check and format clean;
  webapp lint, `svelte-check`, 327 tests and build all exit 0; actionlint clean. CI has not run yet: the first run
  happens when `main` is pushed.

## 5. What is deliberately not done

- **Docker base images are not pinned by digest** (optional W2 step), to keep U0 small.
- **`server/docs/` and `webapp/docs/` keep some stale statements for now** (old `docker-publish.yml` name, the
  single-file config mount, the old tree and search field lists). Those folders belong to the docs-refresh units.
- **No fix for the `ResourceWarning`s** (unclosed SQLite connections in tests, about 2,000 per run). They predate
  the merge.
- **The two errors seen in the smoke tests** (an ERROR log line on every MCP session close since mcp 1.30, and a
  startup crash on an invalid Anthropic key) were added to later units W6 and W9 instead of being fixed here.

## 6. Follow-ups

- Done before the first push: the user granted `johnmathews/documentation` Write in both GHCR packages' Actions
  access and froze merges on the old repos.
- Repoint the docs server's own two sources at this repo (W20), roll out (W21), then archive the old repos and close
  their Dependabot PRs (W23).
- Delete `/Users/john/projects/documentation-premerge-git/` once the old repos are archived and a week has passed
  without needing it.
