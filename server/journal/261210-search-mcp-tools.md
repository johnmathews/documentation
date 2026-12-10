# W7: one tool implementation for chat and MCP, get_document paging

> Purpose: record why the chat agent and the MCP server now share one implementation of each tool, what changed in
> their output, and what was measured. Unit W7 of run `manual-20261209T221649Z`, lane a.

## 1. The problem

The five tools (`search_docs`, `query_docs`, `get_document`, `list_sources`, `get_bookmarks`) existed twice in
`server.py`:

- `_execute_chat_tool` served the chat agent;
- the MCP tool bodies served MCP clients.

The two copies had drifted apart. Search had two formats (`[source:path] title (score:0.95)` against
`--- title --- / Source: ... | File: ...`). `get_document` read the raw row, so a PDF parent, whose own row is empty,
came back with no text. The MCP version returned the whole document whatever its size, and the chat version cut
it at 6 000 characters with no way to read further.

## 2. What changed

1. **`docserver/tools.py`.** The module holds:
   - `run_search_docs`, `run_query_docs`, `run_get_document`, `run_list_sources` and `run_get_bookmarks`;
   - `ToolCaps`, which sets what differs per caller: `CHAT_CAPS` (3 results by default, 10 at most; 300-character
     snippets; 6 000-character pages; 20 `query_docs` rows) and `MCP_CAPS` (10 and 50; full chunks; 20 000 default
     and 100 000 max page; 100 rows);
   - `ToolError` and its subclass `DocumentNotFound`.

   The `search` log line, `search_log_extra` and `_process_memory_mb` moved here from `server.py`. The log line keeps
   its message text but is now logged by `docserver.tools`.
2. **Both callers use it.**
   - `_execute_chat_tool` coerces the model's input and dispatches, and turns a `ToolError` back into the text the
     model read before (`Document 'x' not found.`).
   - The MCP tool bodies call the same functions. There, a missing document raises, and FastMCP returns
     `isError=true`.
3. **One search format:**

   ```text
   [n] title — source:path § section
   doc_id: <parent> | chunk: <chunk id> | score: 0.00
   <text>
   ```

   The chat tool-call summary now counts `^\[\d+\] ` headers. It used to count blank lines, which miscounted
   snippets with paragraphs.
4. **`get_document` pages.**
   - It reads `kb.get_full_document`, so a PDF parent is rebuilt from its chunks.
   - It returns JSON: the metadata plus `total_chars`, `offset`, `returned_chars`, `next_offset` and `content`, with a
     `note` when more follows.
   - MCP gains `offset` and `max_chars`; the chat schema gains `offset`.
5. **Chunk reassembly fixed.** `get_full_document` matched chunks with `LIKE '<doc_id>#chunk%'`.
   - `_` and `%` in a path acted as wildcards: `docs:a_b.md` also collected `docs:axb.md`'s chunks.
   - LIKE ignores ASCII case: `README.md` collected `readme.md`'s chunks.
   - It now compares the exact prefix with `substr`. Red tests were in `708fb41`; the fix is `819f394`.

## 3. Evidence

These ran against the local corpus on port 8093, using a real MCP client (`mcp.client.streamable_http`).

- **Confirmed:** `get_document` on `pi-harness:packages/coding-agent/CHANGELOG.md` (365 145 characters) returned 19
  pages: 18 × 20 000 plus 5 145. Each page carried `next_offset` and a note. The joined pages equal the stored
  document exactly.
- **Confirmed:** `get_document` on `nope:missing.md` returned `isError = True`, with the text
  `Document 'nope:missing.md' not found.`
- **Confirmed:** `grep -n "def .*format.*search\|--- {" server/src/docserver/server.py` finds nothing.
- **Confirmed:** the full suite passes (656 tests) and ruff is clean. Red tests were in `8d284f9`, and the green change
  is `65ee6f0`.

## 4. Correction to the W6 entry

[`261210-search-mcp-async.md`](261210-search-mcp-async.md) §2.2 says the `/rescan` event names are unchanged. One is
new: `_start_background_cycle` logs an unexpected exception with `event=rescan_failed`. The old code logged the
exception with no event.

## 5. What is deliberately not done

- **`query_docs` filters still use LIKE.** `file_path_contains` and `title_contains` treat `_` and `%` as wildcards.
  These filters only over-match, so the impact is small, and W8 reworks them. Fix it there.
- **Chunk overlap repeats in rebuilt documents.** A document rebuilt from chunks repeats each chunk's ~100-character
  overlap. This predates W7; `get_full_document` behaved this way for the webapp already. Markdown parents store
  their own text and are unaffected.
- **A literal `[n] ` line can miscount.** A snippet line starting with `[n] ` would count as an extra result in the
  chat tool-call summary. The summary is display-only.
- **Some chat output changed.** Chat `list_sources` and `query_docs` output is unchanged. Chat search output changed
  format, and chat `get_document` now returns a page object.

## 6. W8: tool annotations and query_docs date filters

Added later the same day, after W7 landed on `main` at `3166715`.

### 6.1 What changed

1. **Annotations.** Every MCP tool has a `title` and `ToolAnnotations` carrying the same title.
   - The six read tools: `readOnlyHint=True`, `openWorldHint=False`.
   - `reindex`: `readOnlyHint=False`, `destructiveHint=False`, `idempotentHint=True`, `openWorldHint=True`. It fetches from the sources' git remotes.
2. **`query_documents`** gains `modified_after`, `modified_before` and `order_by`.
   - `order_by` takes `indexed` (default), `modified` or `created` (newest first), or `path` (A-Z).
   - `QUERY_ORDERS` maps each value to a fixed SQL fragment, so the caller's string never builds SQL.
   - Any other value raises `ValueError`. MCP returns it as an error result; chat returns it as text.
   - MCP `query_docs` and the chat schema expose the new arguments. The chat schema gives `order_by` as an enum.
3. **The contains filters now match literally.** `file_path_contains` and `title_contains` escape `_`, `%` and `\` and use `LIKE … ESCAPE '\'`. This closes the item §5 deferred to W8. They still ignore ASCII case, which suits a substring search by hand.
4. **Gate notes from W7, folded in here:**
   - **N2:** a JSON null from the chat model became the string `"None"`. It searched a source named `None`, rejected `order_by='None'`, and looked up a document called `None`. `_str_arg` now treats a missing key and a null the same way. The red tests came first.
   - **N4:** tests pin `get_document` paging at its edges: a negative offset, an offset at and past the end, an empty document, and a string or junk offset in chat. **These passed on the existing code**, so they pin behaviour and fix nothing.

5. **W8 gate notes, folded in before landing.**
   - **N2:** a date that is not ISO 8601 (such as `"yesterday"`) used to compare as a string. `modified_after` then returned nothing and `modified_before` returned everything. All four date arguments now raise `ValueError`, which surfaces as a tool error or as chat text. Red `8dde128`, fix `ed5fd54`.
   - **N1:** the docstrings now say a bare date includes its day in `*_after` and excludes it in `*_before`. A test pins this; it passed before the change.
   - **Not taken:** N3 (`created_at` carries mixed git offsets) and N4 (tests for a backslash, the `indexed` tie-break and a boundary day). Only the boundary-day test was added, with N1.

### 6.2 Evidence

These ran against the local corpus on port 8093, using a real MCP client.

- **Confirmed:** `tools/list` shows the title and hints above on all 7 tools.
- **Confirmed:** the corpus was cloned on 2026-05-19/20, so `query_docs(order_by="modified", modified_after="2026-12-01")` returns "No matching documents found." With `modified_after="2026-05-20T08:00"` it returns 16 documents, newest first. A direct SQL count gives the same 16.
- **Confirmed:** `query_docs(order_by="size")` returns `isError=True`, with the allowed values listed.
- **Confirmed:** the full suite passes (674 tests) and ruff is clean. After the N1/N2 fix, and with `main` `8b532fb` (lane b's W10/W11) in the history, it passes 747.

### 6.3 Not done

- **`modified_at` is the clone's mtime.** A fresh clone or a pull that rewrites a file moves it. The docstrings say so. A git-log date would need a change to ingestion, which is out of scope.
- **Chat summary.** The W7 gate's N1 (a "not found" result reads as "No results" in the chat summary) and N3 (silent clamps are not in the docstrings) are left as they are.
