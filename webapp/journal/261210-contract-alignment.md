# 2026-12-10 — Search type filters and tree types match the server

> Purpose
>
> Records W13 of run `manual-20261209T221649Z`: the webapp half of evaluation findings F1 (type filters did nothing)
> and F11 (the Created column was always empty), now that the server sends contracts C1 and C2.

## 1. What was wrong

- **F1.** The client sent one repeated `exclude_type` per type. The old server read neither form, so the
  "exclude non-documentation files" toggle did nothing.
- **Type select.** It filtered client-side only, and `filterResults` let rows with no `type` through.
- **Date filters.** They filtered the top 20 rows client-side, so they could only narrow those 20, never reach past
  them.
- **F11.** `TreeDocument` declared `created_at`, `source` and `size_bytes`, which the old tree endpoints never sent.
- **Reproduced first.** Five new tests in `src/lib/api.test.ts` failed on `main` 3450da6. Their fetch spy read
  `exclude_types` as `null`, `limit` as `null`, and a row with no `type` survived the `documentation` filter.

## 2. What changed

- **`searchDocuments`** (`src/lib/api.ts`):
  - It sends one comma-joined `exclude_types`, the form C1 names.
  - A chosen type wins: it excludes every other type, even with the toggle on. Choosing "Not documentation" therefore
    still works.
  - With any date filter set, it fetches `limit=100`, filters, then keeps 20 (`SEARCH_RESULT_LIMIT`).
  - `filterResults` compares `type` strictly.
- **Types:**
  - `DOC_TYPE_VALUES` is the one list of types, and `DocType` derives from it.
  - `stores.DOC_TYPES` builds the select's options from that list, so the options cannot drift from the union.
  - `SearchResult.type` is required, because the server always sends one.
  - `TreeDocument` mirrors C2: all nine fields, `type` and `line_count` required.
- **Plan correction.** The plan first said `TreeDocument` should drop `source` and `size_bytes`. That predated W3,
  which made the server send both. Lane c raised it as SURPRISE 1, and the user approved mirroring C2 instead.
  `line_count` stays nullable, so the em-dash fallback in the source tables keeps its test.
- **Comments.** The comments in `SearchPanel.svelte` and `stores.svelte.ts` now describe what the code does.

## 3. Verification

- `npm test`: 333 passed (327 before, plus 6 new).
- `npm run lint`: clean.
- `npm run check`: 0 errors and 1 warning. The warning is the pre-existing SearchPanel info icon, which W17 fixes.
- **Local stack.** Run on a scratch copy of `server/local-data`, with the server on `:8091` and `vite dev` on
  `:5181`.
  - The local corpus has no `not-docs` documents, so the scratch copy retyped `pi-harness` `packages/*/CHANGELOG.md`
    to `not-docs` in SQLite.
  - Searching "changelog" with the toggle off sent `/api/search?q=changelog` and showed 3 `not-docs` rows among 16.
  - With the toggle on, it sent `&exclude_types=not-docs` and showed 0 among 20.
  - Choosing "Not documentation" with the toggle still on sent `exclude_types=documentation,journal,prompt` and
    showed the 5 changelogs only.
  - `/source/pi-harness` shows a date in the Created column for all 91 rows, with no "—".
