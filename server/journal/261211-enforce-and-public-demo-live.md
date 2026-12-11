# Enforce mode and the public demo live, checked from outside (#20–#23)

> Purpose: record how production went from `log` to `enforce`, how the anonymous demo `docs-demo.` was opened,
> and what the outside check showed. Units W12–W14 of run `manual-20261210T221208Z`; the infra side is in
> home-server's journals `261211-docserver-enforce` and `261211-docs-demo-route`.

## 1. Enforce (W12, about 14:50 CET)

- Before the switch, every caller seen since the morning's recreate was accounted for: Gatus through the web app,
  the old NanoClaw relay, and NanoClaw through `docs-mcp.` with its new Cloudflare service token (`service_jwt`).
  There was no unknown caller.
- The start-up line read mode `enforce`, one service token (`sre-agent`), and 18 public sources.
- The server's `:8085` and the web app's `:3003` now admit only cloudflared, Gatus and, since W13, Traefik.

## 2. The demo (W13)

- `docs-demo.itsa-pizza.com` goes cloudflared → Traefik → web app. Traefik empties `Cf-Access-Jwt-Assertion`,
  `X-Docs-Proxy-Secret` and `X-Docs-Client-IP`, so every demo request is `anonymous` and gets the public scope.
- Traefik also refuses scan and the bookmark and conversation writes with a 403, and adds per-IP limits on chat and
  search. The app's own public limits (10 chats per visitor an hour, 200 a day, the cheaper model) sit behind those.
- The Access Bypass and the HSTS rule were added by hand in the Cloudflare dashboard.

## 3. The outside check (W14)

From the internet, with no sign-in:

- `/api/health` lists 18 sources, none private.
- Every page and every `/api/*` route carried no structured reference to a private source (source field, doc-ID
  prefix or `/source/` link). This covered pages, trees, documents, files and searches for terms only private docs
  hold. Private trees, documents and files answer 404, and every search hit came from a public source.
- Writes and the bookmark and conversation lists were refused with 403.
- Chats 1–10 were answered and the 11th and 12th got 429. `conversation_id` was `null` each time.
- The server logged the visitor's own address as `client_ip`, so the limit counts each visitor separately. An
  earlier inside probe showed Traefik's address only because it sent no `CF-Connecting-IP`.
- In a browser, the demo shows 18 projects and the public-demo banner, with no Scan now button. Signed in,
  `documentation.` shows 22 projects with Scan now, Bookmarks and Chat.

#20, #21, #22 and #23 were closed with this evidence.
