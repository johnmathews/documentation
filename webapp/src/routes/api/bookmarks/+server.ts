import { proxyGet, proxyPost } from "$lib/server/api";
import type { RequestHandler } from "./$types";

export const GET: RequestHandler = async (event) => {
	const userId = event.url.searchParams.get("user_id") || "default";
	return proxyGet(event, `/api/bookmarks?user_id=${encodeURIComponent(userId)}`);
};

export const POST: RequestHandler = async (event) => {
	const body = await event.request.json();
	return proxyPost(event, "/api/bookmarks", body);
};
