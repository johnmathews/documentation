# ADR 0005: Access model and public scope

**Status:** Accepted (2026-12-11)

## Context

Until this change Cloudflare Access guarded the app at the edge and the server checked nothing. Any LAN host reached
every private doc on `:8085` and `:3003` with no login (issue #21). The owner also wanted a public demo that shows only
the sources from public repositories, with a limited chat. Run `manual-20261210T221208Z` (issues #20 to #23) designed
and built both.

## Decision

The docs server decides each request's scope, once, in `AccessMiddleware` (`access.py`) around the whole app, REST and
`/mcp` alike.

1. **Identity, first match wins:**
   - a Cloudflare Access JWT in `Cf-Access-Jwt-Assertion`, verified in the app (RS256 only, keys from the team's JWKS,
     `iss` exact, `aud` in an allow-list, `exp`/`iat`/`nbf`), carrying `email` (user) or `common_name` (service token)
   - `Authorization: Bearer <token>` whose SHA-256 matches an entry of `DOCSERVER_SERVICE_TOKENS`, compared in
     constant time, for LAN callers
   - a loopback socket peer, which is `docker exec` inside the container
   - anything else is anonymous
2. **Scope.** The first three get private scope. Anonymous, or a credential that fails, gets public scope.
3. **Modes,** `DOCSERVER_ACCESS_MODE`: `off` grants private and checks nothing, `log` checks and logs but grants
   private, `enforce` grants what the check says. The default is `enforce`. `log` and `enforce` refuse to start
   without a team domain and an AUD.
4. **Public sources** carry `public: true` in `sources.yaml`. A missing flag means private.
5. **Filtering happens inside the knowledge base.** Every read method takes `allowed_sources` with no default, and
   both search legs filter before fusion. A private source name gets the same 404 as a missing one.
6. **Public scope is read-only.** It cannot rescan, reindex, read or write bookmarks, or read stored conversations or
   ingestion state. Its `/health` names only public sources.
7. **Public chat** stores nothing, has hourly and daily allowances, a cheaper model, 3 tool rounds, short input, and
   `x-llm-user: demo`. Public searches queue at a gate of their own, one running and two waiting.
8. **The webapp** forwards the JWT unchanged, plus `X-Docs-Proxy-Secret` and `X-Docs-Client-IP`. The server trusts
   that IP only with the right secret. `GET /api/session` tells the webapp which scope it got.
9. **Login decides scope.** The hostname does not.
10. **Rollout:** `log` first, then the new image, then `enforce` with the ports firewalled, then the public route.

## Alternatives considered

1. **Edge-only Access** (the old setup). Leaves every LAN host private.
2. **A separate demo instance** with only public sources. Doubles the ingestion, storage and models on a small VM.
3. **The webapp verifies the JWT** and sends a scope header. Two verifiers can disagree, and the server would trust a
   header anyone on its port can send.
4. **Filtering after fusion or by doc-ID prefix.** When private docs rank high, the top 100 per leg holds few public
   ones, so public searches starve.
5. **Scope by hostname.** One webapp container serves both hostnames, and the caller sets the `Host` header. Only a
   signed JWT proves a login.
6. **A demo without chat.** Each message costs API money, but the owner chose chat on, with the limits above.
7. **NanoClaw on a LAN bearer token.** Its MCP config is a file its agent sandboxes can read, so the token would be
   exposed to every agent. NanoClaw instead reaches `docs-mcp.` with a Cloudflare service token that OneCLI injects.

## Consequences

1. A caller with no credential loses private docs silently under `enforce`. The `access_decision` log line in `log`
   mode is how to find such callers first.
2. Local development needs `DOCSERVER_ACCESS_MODE=off`, or the server refuses to start.
3. A new read path that skips `allowed_sources` fails `tests/test_public_scope.py`, which calls every route and tool
   anonymously.
4. The limits live in one process's memory, so a restart resets them.
5. Rollback is `DOCSERVER_ACCESS_MODE=log`.

## References

1. Operations: `../operations.md` → *Access*.
2. Commits on branch `eng-issues-20-23`: `5ee9794` (identity), `a1a1b3f` (public scope), `42521ee` (public chat),
   `0c8aa65` (webapp).
