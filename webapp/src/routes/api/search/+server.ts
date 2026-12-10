import { proxyGet } from "$lib/server/api";
import type { RequestHandler } from "./$types";

export const GET: RequestHandler = async ({ url }) => {
 const query = url.searchParams.toString();
 // The docs server names the stages that failed (e.g. "dense,rerank");
 // the search panel shows a notice when it is set.
 return proxyGet(`/api/search?${query}`, ["X-Search-Degraded"]);
};
