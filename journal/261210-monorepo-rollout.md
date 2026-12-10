# Monorepo rollout: production on the new images and the new repo, old repos archived

**Date:** 2026-12-10

> Purpose: records how run `manual-20261209T221649Z` finished. The code units have their own entries in
> `server/journal/` and `webapp/journal/`; this entry covers the cross-cutting steps.

## 1. Production

- **New images** (W21), 10:32 CET: `documentation-server` on `sha-c9ec747`, `documentation-webapp` on `sha-b135411`,
  pulled by hand on infra (issue #22 tracks automating it). Publishing first needed `johnmathews/documentation` given
  Write access to both GHCR packages, which are still linked to the old repos.
- **Sources** (W20), 13:12 and 14:31 CET: both docs-app sources read this repo, split by folder, under their old names
  (home-server PR #593). Files indexed: 75 for the server source and 96 for the web-app source, matching
  `git ls-tree`. Search IDs now carry `server/` and `webapp/`.
- **Document types:** the file Ansible already wrote is mounted at `/config/document-types.yml`; the
  `doc_types_config_missing` boot warning is gone.
- **Memory:** `mem_limit` 1024m to 2048m. The web-app re-index peaked at 1234 MB with no swap; under 1024m every pass
  had swapped (issue #23).
- Re-indexing a whole source took 8.5 and 12.5 minutes, with search slow meanwhile.

## 2. Old repos and Dependabot

- Both old repos archived, after closing their 21 open Dependabot PRs as superseded. Their descriptions point here.
- This repo had 18 Dependabot PRs: 7 closed as already satisfied on `main`, 3 merged (#9 actions, #10 ruff 0.17,
  #12 webapp dev tools), 8 major upgrades left open and linked to issue #20.

## 3. Follow-ups

Issues #20 (major upgrades and the two advisories they fix), #21 (LAN access with no auth), #22 (automatic production
rollout) and #23 (search latency).
