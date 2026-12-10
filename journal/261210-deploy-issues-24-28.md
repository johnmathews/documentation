# Production deploy of the #24 to #28 fixes

**Date:** 2026-12-10

> Purpose: records how run `manual-20261210T173934Z` reached production. Each fix has its own entry in
> `server/journal/` and `webapp/journal/`, written before the deploy; this entry covers the deploy itself. The Chroma
> entry says the production network change "was held for the end of the run": this is where it shipped.

## 1. What shipped

- **Docs `main`:** `90f87db`, a `--no-ff` merge of three commits (`8728c2c`, `11d71e0`, `f164bc0`). `Server CI and
  publish` and `Webapp CI and publish` both passed, test and publish jobs (confirmed).
- **Chroma network (#24):** home-server PR #600, squash-merged as `2340c72b`, deployed with `make infra t=docserver`
  at about 22:14 CET. A `--diff` dry run first showed only the network lines (`changed=2`); the real run reported
  `changed=3`, `failed=0` (confirmed).
- **New images (#25 to #28):** `docker compose pull` and `up -d` for `documentation-server` and
  `documentation-webapp` only, at about 22:16 CET. Chroma was left alone. Both containers run images labelled
  `org.opencontainers.image.revision=90f87db` (confirmed).

## 2. Before the deploy

- `/health` showed `ingestion_running: false` before each restart (confirmed).
- `conversations.db`, `bookmarks.db` and `documents.db` were copied with SQLite's online backup API to
  `~/backups/docserver-20261210T211550Z` on the infra VM. All three passed `PRAGMA integrity_check` (confirmed). The
  recipe is now in `server/docs/operations.md` → *Backup*.

## 3. Checks after the deploy

- **Chroma isolation:** `documentation-chroma` is only on `infra_documentation-chroma`, which is `Internal: true`;
  `documentation-server` is on that and `infra_default` (confirmed). From `documentation-webapp`, the name
  `documentation-chroma` does not resolve (`EAI_AGAIN`); from `documentation-server`, the Chroma heartbeat returns
  200 (confirmed).
- **UTC backfill:** the new server logged `created_at_utc_backfill` with `updated: 47358, unparseable: 0`. Afterwards
  0 rows had a non-UTC `created_at` and 47,358 had `+00:00` (confirmed).
- **Search:** a search through the new webapp's `/api/search` returned 200 with 5 results and no
  `X-Search-Degraded` header; `/` returned 200 (confirmed). The degraded notice itself was only seen on a local stack
  with Chroma stopped; it was not provoked in production.

## 4. What is deliberately not done

- Chroma was not stopped in production to see the degraded notice live: that would take search down for real users.
- The backups on the VM are not deleted; they can go once production has run for a while.
- Pulling images is still by hand (issue #22).
- The remaining unclosed subprocess file handles in the server tests are left for #34.
