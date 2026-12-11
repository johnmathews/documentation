# Production rollout in log mode: callers, search latency, ranking (#21, #23)

> Purpose: record what the first production run of the #21 and #23 code showed, in access mode `log`, before the
> server enforced anything. Unit W11 of run `manual-20261210T221208Z`.

The images from merge `ff2279a` went live on the infra VM on 2026-12-11 at 11:34 UTC, after home-server #602 had
deployed the access settings and sre-agent#99 had started sending its bearer token.

## 1. Start-up

- Healthy 11 s after start. The first boot built the new covering index on `documents` in seconds.
- The start-up line read: mode `log`, 2 AUDs, service tokens `nanoclaw` and `sre-agent`, proxy secret set, 18
  public sources.
- No ERROR lines.

## 2. Who called, and what each would get

`access_decision` lines, 11:34 to 11:47 UTC:

| Caller | `kind` / `label` | Would-be scope |
| --- | --- | --- |
| sre-agent, bearer token from its container | `bearer` / `sre-agent` | private |
| Claude Code through `docs-mcp.` (cloudflared) | `service_jwt` | private |
| A signed-in browser through `documentation.` | `user_jwt` | private |
| NanoClaw's LAN relay (agent LXC) | `anonymous` | public |
| Gatus through the web app | `anonymous` | public |

The browser row settles F24: the web app receives `Cf-Access-Jwt-Assertion` and forwards it, so it needs no cookie
fallback. NanoClaw was the one private caller still anonymous; W12 moved it to `docs-mcp.` with a Cloudflare service
token. Gatus only needs a 200 on `/`, which public scope serves.

## 3. Search latency

The 51 harness queries (31 from production logs, 20 with known relevant documents) replayed one at a time against
production, ingestion idle throughout. Server `total_ms`:

| Stage | Before p50 (ms) | After p50 (ms) | After p95 (ms) |
| --- | ---: | ---: | ---: |
| total | 6853 | 1641 | 2212 |
| rerank | 6125 | 1319 | 1893 |
| embed | 558 | 185 | 242 |

That beats the projection (about 2.6 s) and #23's 4 s limit. The VM has 4 physical cores (`lscpu`), so ONNX
Runtime's default already uses 4 threads and `DOCSERVER_ORT_THREADS` stays unset (F34 refuted).

## 4. Ranking on the production corpus

The laptop baseline came from a 10-source corpus, so comparing it with production's 22 sources measures the corpus,
not the code. Instead the old image (`sha-90f87db`) ran beside the new one on the VM, against a SQLite backup of
`documents.db` and the same Chroma, with ingestion off, and answered the same 51 queries:

- old wall p50 5280 ms, new 1646 ms
- chunk overlap@10, new against old: 0.88 (laptop projection 0.84, the int8 noise floor)
- top document the same on 47 of 51 queries

The temporary container, its volume and the old image were removed afterwards.
