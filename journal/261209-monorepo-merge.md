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

## 4. Follow-ups

- Grant `johnmathews/documentation` Write in each GHCR package's Actions access before the first push (done by hand
  in the GitHub UI, as for `journal`).
- Repoint the docs server's own two sources at this repo (W20), roll out (W21), then archive the old repos and close
  their Dependabot PRs (W23).
- Delete `/Users/john/projects/documentation-premerge-git/` once the old repos are archived and a week has passed
  without needing it.
