# SvelteKit 3, identity forwarding and the public demo mode

> Purpose: record what the webapp gained in run `manual-20261210T221208Z` (issues #20, #21): the framework majors,
> the identity headers it now forwards to the docs server, the public demo mode and the path-segment guard. Units W2
> and W7.

## 1. W2: SvelteKit 3 and the other majors (`3303547`)

- SvelteKit 3, adapter-node 6, Vite 8, vitest 5 and TypeScript 6 landed together.
- **The env-var trap.** SvelteKit 3 hands the app only the variables declared in `src/env.ts`, through
  `$app/env/private`, and reads an undeclared one as `undefined` with no error. Before `API_URL` was declared, the
  built server started with `API_URL` set still logged `localhost:8080`. Every new variable needs a line in
  `src/env.ts`.
- `adapter-auto` and the `cookie@0.7` override went: the override caused 500s under kit 3.
- The kit config moved into `sveltekit()` in `vite.config.ts`. `tsconfig.json` extends `$app/tsconfig` with an
  explicit `include`, so svelte-check skips `build/`. A `.dockerignore` keeps a local `node_modules` out of the image.
- `npm audit` went from 6 advisories (4 SvelteKit, 2 vitest) to 0.

## 2. W7: identity forwarding (`0c8aa65`)

- The docs server now decides each visitor's scope (server ADR 0005). Until this change the proxy helpers forwarded
  no request header, so once the server enforces, every visitor would have landed in public scope.
- `upstreamHeaders(event)` gives every upstream call the browser's `Cf-Access-Jwt-Assertion` unchanged,
  `X-Docs-Proxy-Secret` from `DOCS_PROXY_SECRET`, and `X-Docs-Client-IP` from `CF-Connecting-IP` or the socket
  address. Nothing else is forwarded, cookies included.
- The helpers now take the route's event first. `DELETE /api/conversations/:id` moved onto `proxyDelete`, which
  leaves `POST /api/chat/stream` as the only route calling `fetch` itself, with the same headers.
- **Open question (F24):** a signed-in browser may carry only the `CF_Authorization` cookie and no JWT header. The
  production check in `log` mode settles it. If it does, `upstreamHeaders` is the one place for a fallback.

## 3. W7: public demo mode

- `+layout.server.ts` loads the scope from the server's `GET /api/session` once per page load. Any failure means
  `public`, so a broken backend never shows a write control.
- In public scope a GOV.UK notification banner reads "This is a public demo. It shows documentation from public
  GitHub repositories only." Scan, the status link, bookmarks, the bookmark toggles, chat history and delete, and the
  home page's Status column are hidden. `/bookmarks` and `/status` show a short "not available" page.
- The banner sits under the service navigation as a full-width band, unlike GOV.UK's placement before the page's
  `h1`. `/chat` is a fixed-height page, and a banner inside its scrolling area would push the input below the fold.
- The server refuses the same operations itself, so the hiding is presentation only.

## 4. W7: path-segment guard

- SvelteKit decodes route params. `DELETE /api/bookmarks/..%2Fconversations%2Fx` arrived as `../conversations/x`, and
  the resulting URL reached `/api/conversations/x` upstream (seen in a test before the fix).
- `encodePathParam` now refuses a `.` or `..` segment or a backslash with 400 and no upstream call, and the doc-ID
  routes percent-encode each segment while keeping `/` and the doc-ID colon.

## 5. State at the end of these units

- The W2 and W7 commits record lint, svelte-check, tests and the build passing. Nothing is deployed yet.
- Locally, the webapp and the server talk over loopback, which is always private. `docs/development.md` →
  *Seeing the public demo locally* shows how to get public scope on one machine.
