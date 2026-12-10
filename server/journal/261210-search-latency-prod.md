# W22: why production search takes 7 s

> Purpose: record what makes `search_docs` slow in production, measured against the live server. Also the
> `/health` finding, whether the 1 GiB memory limit is enough, and the follow-ups that come out of it. Unit W22 of
> run `manual-20261209T221649Z`, lane a. No code changed.

## 1. How it was measured

- **Image:** `unified-documentation-server:sha-c9ec747` (`sha256:692e5842…`), deployed 2026-12-10 10:32 CET. The
  host is the infra VM: 4 vCPU (`cpu=host`, AMD Ryzen 5 PRO 4655G, AVX2, no AVX-512) and 6 GiB RAM.
- **Load:** 27 historical queries replayed with `num_results=1`, taken from 30 days of Loki `search_docs` lines.
  Rerank cost doesn't depend on `num_results`: all 50 candidates are scored either way.
  - All 27 went through Cloudflare (09:49–09:53Z).
  - Ten more went over the LAN, to time `/health` without Cloudflare (09:54–09:56Z).
  - Three more ran right after a scheduled ingestion cycle (10:05Z).
- **During each search,** `/health` was polled every 100 ms.
- **Ingestion** was idle for every probe; each search log line confirmed `ingestion_running=false`.
- **The ingestion cycle** was the scheduled 11:02 CET one, watched passively. Nothing was started on purpose.
- **Stage times** come from the W4 search log fields. Memory comes from cAdvisor and the log lines' `rss_mb` and
  `swap_mb`.
- **Probe scripts** stayed outside the repo. `probe.py` replays the queries and polls `/health`; `sizing.py` scales
  rerank and embed locally.

## 2. The cause: rerank compute (confirmed)

| Stage  | p50 ms | p95 ms | Share of p50 |
| ------ | -----: | -----: | -----------: |
| total  |   6853 |   8383 |         100% |
| rerank |   6125 |   7288 |          89% |
| embed  |    558 |    764 |           8% |
| bm25   |    108 |    218 |           2% |
| dense  |     57 |     99 |           1% |

1. **The gate is met.** The stage sums covered 99.8–100% of `duration_ms` on all 27 searches, against the plan's bar of
   at least 20 searches at 90% or more. No search errored or was degraded, and `mcp_tool_call` events were logged.
2. **L2 dominates.** It scores all 50 L1 candidates with the cross-encoder, at up to 512 tokens per pair. On the corpus
   the pairs run p50 165 tokens and p90 332, and 17% are longer than 256.
3. **The VM's CPU is slow at this work** (strongly supported). Against an M-series laptop on the same corpus, production is 11.7x slower on
   rerank and 9.8x slower on query embedding. Both models slow down by the same factor, so the cause is CPU
   throughput, not a reranker fault.
   - During the replay the container used about 2.6 cores.
   - The rest of the VM already uses about 1 core.
4. **Ruled out:**
   - **AVX2:** present, and the model file is `model_quint8_avx2.onnx`.
   - **CPU throttling:** the container has no CFS quota.
   - **Steal:** 0.02–0.17 cores.
   - **Cold start:** `embed_cold` and `rerank_cold` were false on all 27.
   - **Swap during the steady replay:** the server's swap stayed flat at 146–158 MiB, and host swap-in ran at about 60
     KB/s.
5. **Query embedding costs extra:** every query is padded to a fixed 384 tokens (`enable_padding(...,
   length=_MAX_SEQ_LENGTH)`), so a 10-token query pays for a 384-token forward pass.

## 3. The tail: swap after each ingestion cycle (confirmed today)

| Moment                                  | Working set MiB | Container swap MiB | Server RSS / swap MiB |
| --------------------------------------- | --------------: | -----------------: | --------------------: |
| Startup and first search (09:33Z)       |            1016 |                205 |                     — |
| Warm replay, ingestion idle             |         906–929 |            147–214 |    906–915 / 146–158 |
| Ingestion cycle (10:02:28–10:05:02Z)    |         850–945 |          up to 898 |                     — |
| Right after the cycle (10:05–10:06Z)    |             690 |            745–877 |    690–717 / 359–386 |

1. **What the cycle needed.** It took 147 s and did two flushes, totalling 129 s. The container needed about 945 +
   898 ≈ 1.8 GiB, and the ingestion subprocess pushed the server's own pages (the loaded models) out to swap.
2. **The swap ceiling was close.** Docker allows swap equal to `mem_limit` when `memswap_limit` is unset. The
   container reached 898 of those 1024 MiB.
3. **Searches after the cycle were slower.** The next three took 13.6, 10.3 and 9.5 s, against about 7–8 s for the
   same queries before. Embed reached 2.5 s and rerank ran 8.3–10.5 s.
   - `*_cold` stays false here, because the sessions are still loaded; only their pages are gone.
   - So the slowdown appears in the logs only as growth in `swap_mb`.
4. **History fits only in part.** The 21 s maximum in F5 (2026-12-05 11:22Z) came 8 min after a cycle. The 10.2 s and
   10.3 s searches came 25 and 14 min after one, on an older image. Swap after a cycle is a proven tail cause today,
   not the proven cause of every past outlier.

**Verdict: 1 GiB is not enough.** No OOM kill happened (`container_oom_events_total` 0), but the container survives
by swapping, not by fitting. At startup alone it reached 1016 of 1024 MiB.

This contradicts `docs/architecture.md` (*Memory*). That doc says the steady state is ~445 MB with ~580 MB of headroom,
but production ran at 906–915 MiB RSS plus 146–158 MiB of swap with ingestion idle. The doc is lane b's (W19), so it
is reported to the coordinator, not edited here.

## 4. `/health` during a search: W6's production criterion is not met

W6 required `/health` to answer in under 100 ms while a search runs in production. It doesn't:

| Path                                   | No search, p50 | During a search: p50 of each search's worst |  Worst |
| -------------------------------------- | -------------: | ------------------------------------------: | -----: |
| LAN (round trip 6 ms)                  |          72 ms |                                      215 ms | 333 ms |
| Cloudflare (`docs-mcp.itsa-pizza.com`) |         122 ms |                                      287 ms | 602 ms |

The event loop is not blocked: a blocked loop would make `/health` wait out the whole 7 s search. Two things add up
instead:

1. **The endpoint is already expensive when idle.** Each call runs the per-source SQLite summary over 44k chunks and
   pings Chroma, about 65 ms on the server.
2. **The search's ONNX threads take most of the 4 vCPUs**, so those threads run slower.

During the ingestion cycle `/health` took 130–175 ms. It stalled once, for more than 5 s, at `ingestion_start` while
the subprocess spawned.

## 5. Follow-ups

The coordinator files these as issues. The local ratios in (b) and (c) need confirming on the VM.

| Follow-up                    | Change                                                                     | Sizing and caveat |
| ---------------------------- | -------------------------------------------------------------------------- | ----------------- |
| **(a) Memory, first**        | Raise `mem_limit` from 1 to 2 GiB, or give ingestion its own container or cgroup | Peak adds about 0.9 GiB resident. The VM's lowest MemAvailable over 7 days was 2.26 GiB. Separating ingestion fixes the eviction at its source. Log `swap_mb` growth after cycles, since `*_cold` misses it |
| **(b) Rerank cost**          | Score fewer candidates and shorter pairs                                   | See the table below. Check retrieval quality before shipping |
| **(c) Query-embed padding**  | Pad queries to their own length, not 384                                   | 12x faster locally (57 → 5 ms), but the vectors change (max 1 − cos 0.063), so it needs a quality check and probably a re-embed of the corpus |
| **(d) ORT threads**          | Tune `intra_op_num_threads` (and spinning) on the VM                       | Measurable only on the VM, which shares its 4 vCPUs with about 1 core of other load |
| **(e) Cheaper `/health`**    | Cache the per-source summary between ingestion cycles                      | Removes about 65 ms per call and most of the slowdown during a search |

Rerank options for (b), measured locally and scaled to today's production p50 of 6.1 s:

| Candidates | Max tokens | Cost vs today | Projected prod rerank p50 |
| ---------: | ---------: | ------------: | ------------------------: |
|         50 |        512 |          1.00 |                     6.1 s |
|         50 |        256 |          0.60 |                     3.7 s |
|         30 |        512 |          0.55 |                     3.4 s |
|         20 |        512 |          0.36 |                     2.2 s |
|         20 |        256 |          0.24 |                     1.5 s |

Even (a) and (b) at 20 × 256 project a total p50 of about 1.5 + 0.56 + 0.17 ≈ 2.2 s. That misses the target of p50 ≤
1.5 s and p95 ≤ 3 s (warm, ingestion idle). Reaching it also needs (c) or (d), or a different trade such as a smaller
reranker, or skipping L2 when L1 is confident.

## 6. What is deliberately not done

1. **No fix.** The plan keeps the latency fix out of this run (F5): W22 names the cause, and the fixes become
   follow-ups.
2. **No change to production.** That includes the memory limit: (a) is a home-server compose change for the user to
   make. `/srv/infra/docker-compose.yml` wasn't read, so whether it sets `memswap_limit` is unknown.
3. **No ingestion cycle started on purpose.** The tail was measured on the scheduled 11:02 CET cycle.
4. **No thread tuning or sizing on the VM.** That needs a shell or a deploy there. The ratios above are from a laptop.
5. **No retrieval-quality check** for (b) or (c). Both change which results come back, and each needs its own check
   before it ships.

**F5 regraded:** confirmed. The cause is named: rerank compute on the infra VM's CPU, plus swap after each ingestion
cycle.
