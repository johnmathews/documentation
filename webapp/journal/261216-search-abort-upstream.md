# Search aborts reach the docs server

> Purpose
>
> Records how a superseded or abandoned search now stops on the docs server too: the search panel aborts its fetch,
> and the proxy passes the browser's abort upstream. Fixes the webapp half of F3 in run `manual-20261216T091407Z`
> (unit W3, issue #48).

## 1. The defect

The search panel dropped stale responses but let their fetches run. The proxy (`proxyGet`) called the docs server
with no abort signal, so a search the browser no longer wanted ran to the end on the server, holding the public
search gate and the model slot. The docs server now stops a search whose client disconnects, but only if the
connection closes.

## 2. The change

- `searchDocuments` (`src/lib/api.ts`) takes an optional `AbortSignal` and passes it to `fetch` only when given.
- `SearchPanel.svelte` keeps the `AbortController` of the search in flight. A new keystroke, a submit or a cleared box
  aborts it. The `latestRequest` counter still drops any response that lands late.
- `proxyGet` passes `event.request.signal` to its upstream fetch. When the browser has gone, the proxy logs
  `upstream_abandoned` at `info` (not `upstream_error`) and answers 499, which nobody reads.
- `proxyPost`, `proxyGetRaw` and `proxyDelete` are unchanged: their routes write or download, and the plan covered
  search only.

## 3. What adapter-node does with the browser's abort

Read in the installed `@sveltejs/kit` 3.5.2 (`getRequest`, used by adapter-node 6.0.7): the `Request` it builds has a
signal that aborts when the response's socket closes before the response has ended, and also when a request body is
cut off. Kit passes that `Request` to the route as `event.request` unchanged. A probe with `getRequest` on a real
Node 22 server confirmed it: a GET client that hung up after 300 ms aborted the signal at 306 ms.

## 4. Tests

- `src/lib/server/api.test.ts`: a browser abort aborts the upstream fetch, gives 499 and logs `upstream_abandoned`,
  not an error. A browser that stays passes an unaborted signal.
- `src/routes/api/proxy-routes.test.ts`: the `/api/search` route hands the browser's signal upstream.
- `src/lib/api.test.ts`: `searchDocuments` passes its signal to `fetch`.
- `src/lib/components/SearchPanel.test.ts`: a keystroke and a cleared box abort the fetch in flight.

## 5. Not changed

`proxyGet` still has no timeout of its own: only `proxyPost` times out, after 90 s, as before.
