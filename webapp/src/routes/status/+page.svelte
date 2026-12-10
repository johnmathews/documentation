<script lang="ts">
 import { fetchHealth, type HealthStatus } from "$lib/api";
 import { currentDocId, scanTick } from "$lib/stores.svelte";
 import { displaySource } from "$lib/titles";
 import { goto } from "$app/navigation";
 import { page } from "$app/state";
 import { parseSortParams, buildSortQuery, POLL_INTERVAL_MS, type SortState, type SortKey } from "./page-logic";
 import { browser } from "$app/env";
 import NotInPublicDemo from "$lib/components/NotInPublicDemo.svelte";
 import type { PageProps } from "./$types";

 let { data }: PageProps = $props();
 // Per-source health and ingestion status are private: the public demo neither fetches nor polls them.
 let isPublic = $derived(data?.scope !== "private");

 let health: HealthStatus | null = $state(null);
 let loading = $state(true);
 let error = $state("");
 let refreshing = $state(false);

 // Sort state is derived from URL search params. toggleSort writes to URL.
 let sort = $derived<SortState>(parseSortParams(new URLSearchParams(page.url.search)));
 let sortKey = $derived(sort.key);
 let sortAsc = $derived(sort.asc);

 const statusOrder: Record<string, number> = { error: 0, warning: 1, unknown: 2, healthy: 3 };

 function toggleSort(key: SortKey) {
  const next: SortState =
   sort.key === key
    ? { key, asc: !sort.asc }
    : { key, asc: key === "source" || key === "source_status" };
  const query = buildSortQuery(next);
  void goto(`/status${query}`, { replace: true, reset: false });
 }

 let sortedSources = $derived.by(() => {
  if (!health) return [];
  const sorted = [...health.sources].sort((a, b) => {
   let cmp: number;
   if (sortKey === "source") {
    cmp = a.source.localeCompare(b.source);
   } else if (sortKey === "source_status") {
    cmp = (statusOrder[a.source_status] ?? 2) - (statusOrder[b.source_status] ?? 2);
   } else if (sortKey === "last_indexed" || sortKey === "last_checked") {
    const ta = a[sortKey] || "";
    const tb = b[sortKey] || "";
    cmp = ta.localeCompare(tb);
   } else {
    cmp = (a[sortKey] ?? 0) - (b[sortKey] ?? 0);
   }
   return sortAsc ? cmp : -cmp;
  });
  return sorted;
 });

 function sortIndicator(key: SortKey): string {
  if (sortKey !== key) return "";
  return sortAsc ? " \u25B2" : " \u25BC";
 }

 $effect(() => {
  currentDocId.value = null;
  void scanTick.value;
  if (!isPublic) loadHealth();
 });

 // Live refresh while the tab is visible. Pauses on visibilitychange and
 // resumes when the tab is foregrounded again. Cleans up on unmount.
 $effect(() => {
  if (!browser || isPublic) return;

  let timerId: ReturnType<typeof setInterval> | undefined;

  function startPolling() {
   if (timerId !== undefined) return;
   timerId = setInterval(() => {
    void loadHealth();
   }, POLL_INTERVAL_MS);
  }

  function stopPolling() {
   if (timerId === undefined) return;
   clearInterval(timerId);
   timerId = undefined;
  }

  function handleVisibilityChange() {
   if (document.hidden) {
    stopPolling();
   } else {
    void loadHealth();
    startPolling();
   }
  }

  if (!document.hidden) startPolling();
  document.addEventListener("visibilitychange", handleVisibilityChange);

  return () => {
   stopPolling();
   document.removeEventListener("visibilitychange", handleVisibilityChange);
  };
 });

 async function loadHealth() {
  try {
   health = await fetchHealth();
   error = "";
  } catch (e) {
   error = e instanceof Error ? e.message : "Failed to load";
  } finally {
   loading = false;
   refreshing = false;
  }
 }

 async function refresh() {
  refreshing = true;
  await loadHealth();
 }

 function formatTimestamp(ts: string | null): string {
  if (!ts) return "Never";
  try {
   const date = new Date(ts);
   return date.toLocaleDateString("en-GB", {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
   });
  } catch {
   return ts;
  }
 }

 function timeAgo(ts: string | null): string {
  if (!ts) return "";
  try {
   const diff = Date.now() - new Date(ts).getTime();
   const mins = Math.floor(diff / 60000);
   if (mins < 1) return "just now";
   if (mins < 60) return `${mins}m ago`;
   const hours = Math.floor(mins / 60);
   if (hours < 24) return `${hours}h ago`;
   const days = Math.floor(hours / 24);
   return `${days}d ago`;
  } catch {
   return "";
  }
 }
</script>

<svelte:head>
 <title>Server Status - Documentation Library</title>
</svelte:head>

{#if isPublic}
 <NotInPublicDemo title="Server status" message="Server status is not available in the public demo." />
{:else if loading}
 <div class="status-msg"><p>Loading...</p></div>
{:else if error}
 <div class="status-msg">
  <p class="error">{error}</p>
  <a href="/">Back to home</a>
 </div>
{:else if health}
 <dl class="visually-hidden" aria-hidden="false">
  <dt id="status-desc-healthy">Healthy</dt>
  <dd>All sources are scanning successfully.</dd>
  <dt id="status-desc-degraded">Degraded</dt>
  <dd>One or more sources have scan failures or are stale.</dd>
  <dt id="status-desc-error">Error</dt>
  <dd>All sources are failing or unreachable, or this source has 2+ consecutive failures.</dd>
  <dt id="status-desc-warning">Warning</dt>
  <dd>1 consecutive scan failure or scan is overdue.</dd>
  <dt id="status-desc-unknown">Unknown</dt>
  <dd>This source has not been scanned yet.</dd>
 </dl>

 <div class="masthead">
  <div class="masthead__inner">
   <h1 class="masthead__title">Server Status</h1>
   <p class="masthead__description">
    {health.total_sources} sources &middot;
    {health.sources.reduce((n, s) => n + s.file_count, 0)} files &middot;
    {health.total_chunks} vector chunks
   </p>
  </div>
 </div>

 <div class="status-page">
  <nav class="breadcrumbs" aria-label="Breadcrumb">
   <a href="/">Home</a>
   <span class="sep">/</span>
   <span class="current">Server Status</span>
  </nav>

  <div class="status-header">
   <div class="status-badge"
    role="status"
    class:ok={health.status === "healthy"}
    class:warn={health.status === "degraded"}
    class:err={health.status === "error"}
    aria-describedby={health.status === "healthy" ? "status-desc-healthy" : health.status === "degraded" ? "status-desc-degraded" : "status-desc-error"}
    title={health.status === "healthy"
     ? "Healthy: All sources are scanning successfully."
     : health.status === "degraded"
      ? "Degraded: One or more sources have scan failures or are stale."
      : "Error: All sources are failing or unreachable."}>
    {health.status === "healthy" ? "Healthy" : health.status === "degraded" ? "Degraded" : "Error"}
   </div>
   <button class="refresh-btn" onclick={refresh} disabled={refreshing}>
    {refreshing ? "Refreshing..." : "Refresh"}
   </button>
  </div>

  <div class="source-table-wrap">
   <table class="source-table">
    <thead>
    <tr>
     <th><button class="sort-btn" onclick={() => toggleSort("source")}>Source{sortIndicator("source")}</button></th>
     <th
      ><button class="sort-btn" onclick={() => toggleSort("source_status")}
       >Status{sortIndicator("source_status")}</button
      ></th
     >
     <th
      ><button class="sort-btn" onclick={() => toggleSort("last_indexed")}
       >Last Updated{sortIndicator("last_indexed")}</button
      ></th
     >
     <th
      ><button class="sort-btn" onclick={() => toggleSort("last_checked")}
       >Last Scanned{sortIndicator("last_checked")}</button
      ></th
     >
     <th class="num"
      ><button class="sort-btn sort-btn-right" onclick={() => toggleSort("file_count")}
       >Files{sortIndicator("file_count")}</button
      ></th
     >
     <th class="num"
      ><button class="sort-btn sort-btn-right" onclick={() => toggleSort("chunk_count")}
       >Chunks{sortIndicator("chunk_count")}</button
      ></th
     >
    </tr>
   </thead>
   <tbody>
    {#each sortedSources as source (source.source)}
     <tr>
      <td>
       <a href="/source/{source.source}" class="source-link">
        <span class="source-tag">{displaySource(source.source)}</span>
       </a>
      </td>
      <td>
       <span class="src-status" class:src-healthy={source.source_status === "healthy"}
        class:src-warning={source.source_status === "warning"}
        class:src-error={source.source_status === "error"}
        class:src-unknown={source.source_status === "unknown"}
        aria-describedby="status-desc-{source.source_status}"
        title={source.source_status === "healthy"
         ? "Healthy: Last scan succeeded with no errors."
         : source.source_status === "warning"
          ? `Warning: 1 consecutive scan failure or scan is overdue.${source.last_error ? `\n\nLast error: ${source.last_error}` : ""}`
          : source.source_status === "error"
           ? `Error: 2+ consecutive scan failures or scan is severely overdue.${source.last_error ? `\n\nLast error: ${source.last_error}` : ""}`
           : "Unknown: This source has not been scanned yet."}>
        {source.source_status === "healthy" ? "Healthy" : source.source_status === "warning" ? "Warning" : source.source_status === "error" ? "Error" : "Unknown"}
        {#if source.consecutive_failures > 0}
         <span class="failure-count">({source.consecutive_failures})</span>
        {/if}
       </span>
      </td>
      <td>
       <span class="timestamp">{formatTimestamp(source.last_indexed)}</span>
       <span class="time-ago">{timeAgo(source.last_indexed)}</span>
      </td>
      <td>
       <span class="timestamp">{formatTimestamp(source.last_checked)}</span>
       <span class="time-ago">{timeAgo(source.last_checked)}</span>
      </td>
      <td class="num">{source.file_count}</td>
      <td class="num">{source.chunk_count}</td>
     </tr>
    {/each}
   </tbody>
   <tfoot>
    <tr>
     <td><strong>Total</strong></td>
     <td></td>
     <td></td>
     <td></td>
     <td class="num"><strong>{health.sources.reduce((n, s) => n + s.file_count, 0)}</strong></td>
     <td class="num"><strong>{health.total_chunks}</strong></td>
    </tr>
   </tfoot>
   </table>
  </div>
 </div>
{/if}

<style>
 .visually-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
 }

 .masthead {
  padding: 30px 0;
  border-bottom: 1px solid var(--brand-dark);
  color: #ffffff;
  background-color: var(--brand);
  margin: -40px -30px 0;
  padding-left: 30px;
  padding-right: 30px;
 }

 @media (min-width: 768px) {
  .masthead {
   padding-top: 60px;
   padding-bottom: 60px;
  }
 }

 .masthead__inner {
  max-width: 960px;
  margin: 0 auto;
 }

 .masthead__title {
  color: #ffffff;
  font-size: 2rem;
  line-height: 1.09375;
  font-weight: 700;
  margin-bottom: 15px;
 }

 @media (min-width: 768px) {
  .masthead__title {
   font-size: 3rem;
   line-height: 1.0416666667;
  }
 }

 .masthead__description {
  color: #ffffff;
  font-size: 1.1875rem;
  line-height: 1.3157894737;
  margin-bottom: 0;
 }

 @media (min-width: 768px) {
  .masthead__description {
   font-size: 1.5rem;
   line-height: 1.25;
  }
 }

 @media (max-width: 767px) {
  .masthead {
   margin: -20px -15px 0;
   padding-left: 15px;
   padding-right: 15px;
  }
 }

 .status-page {
  max-width: 960px;
  margin: 0 auto;
  padding-top: 30px;
 }

 .status-msg {
  padding: 60px;
  text-align: center;
  color: var(--text-secondary);
 }

 .error {
  color: var(--error);
 }

 .breadcrumbs {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 16px;
  line-height: 20px;
  flex-wrap: wrap;
  margin-bottom: 30px;
 }

 .breadcrumbs a {
  color: var(--text);
  text-decoration: none;
 }
 .breadcrumbs a:hover {
  text-decoration: underline;
 }
 .breadcrumbs a:visited {
  color: var(--text);
 }
 .sep {
  color: var(--text-secondary);
 }
 .current {
  color: var(--text);
 }

 .status-header {
  display: flex;
  align-items: center;
  gap: 15px;
  margin-bottom: 25px;
 }

 .status-badge {
  font-size: 16px;
  line-height: 20px;
  font-weight: 700;
  padding: 4px 12px;
 }

 .status-badge.ok {
  background: var(--success);
  color: #ffffff;
 }

 .status-badge.warn {
  background: var(--warning);
  color: #ffffff;
 }

 .status-badge.err {
  background: var(--error);
  color: #ffffff;
 }

 :global([data-theme="dark"]) .status-badge.ok,
 :global([data-theme="dark"]) .status-badge.warn,
 :global([data-theme="dark"]) .status-badge.err {
  color: #1a1a1a;
 }

 .refresh-btn {
  font-size: 16px;
  line-height: 20px;
  padding: 12px 16px;
  min-height: 44px;
  min-width: 44px;
  background: var(--bg-surface);
  border: 2px solid var(--border-strong);
  color: var(--text);
  font-weight: 700;
  cursor: pointer;
  transition: background 0.1s;
 }

 .refresh-btn:hover {
  background: var(--bg-hover);
 }

 .refresh-btn:disabled {
  opacity: 0.5;
  cursor: default;
 }

 .source-table-wrap {
  overflow-x: auto;
 }

 .source-table {
  border-collapse: collapse;
  font-size: 16px;
  line-height: 20px;
  width: max-content;
 }

 .source-table th {
  text-align: left;
  font-weight: 700;
  padding: 10px 16px 10px 0;
  border-bottom: 2px solid var(--border-strong);
 }

 .source-table th:first-child,
 .source-table td:first-child {
  padding-left: 8px;
 }

 .sort-btn {
  background: none;
  border: none;
  font: inherit;
  line-height: 20px;
  font-weight: 700;
  color: var(--text);
  cursor: pointer;
  padding: 12px 0;
  min-height: 44px;
  white-space: nowrap;
 }

 .sort-btn:hover {
  text-decoration: underline;
 }

 .sort-btn-right {
  display: block;
  margin-left: auto;
  text-align: right;
 }

 .source-table td {
  padding: 10px 16px 10px 0;
  border-bottom: 1px solid var(--border);
  vertical-align: middle;
 }

 .source-table tbody tr:nth-child(odd) td {
  background: var(--bg-zebra);
 }

 .source-table tfoot td {
  border-bottom: none;
  border-top: 2px solid var(--border-strong);
  padding-top: 12px;
 }

 .num {
  text-align: right;
  font-variant-numeric: tabular-nums;
  width: 1%;
  white-space: nowrap;
 }

 .source-link {
  display: inline-flex;
  align-items: center;
  min-height: 44px;
 }

 .source-tag {
  font-size: 16px;
  line-height: 20px;
  font-weight: bold;
  white-space: nowrap;
 }

 .timestamp {
  font-size: 16px;
  line-height: 20px;
  white-space: nowrap;
 }

 .time-ago {
  font-size: 14px;
  line-height: 20px;
  color: var(--text-muted);
  margin-left: 8px;
  white-space: nowrap;
 }

 .src-status {
  font-size: 14px;
  line-height: 20px;
  font-weight: 700;
  padding: 2px 8px;
  white-space: nowrap;
 }

 .src-healthy {
  color: var(--success);
 }

 .src-warning {
  color: var(--warning);
 }

 .src-error {
  color: var(--error);
 }

 .src-unknown {
  color: var(--text-muted);
 }

 .failure-count {
  font-weight: 400;
  font-size: 12px;
  line-height: 20px;
 }

 @media (max-width: 640px) {
  .time-ago {
   display: none;
  }
  .source-table th,
  .source-table td {
   padding: 8px 8px 8px 0;
  }
 }
</style>
