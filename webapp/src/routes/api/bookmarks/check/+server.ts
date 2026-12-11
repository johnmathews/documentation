import { proxyPost } from "$lib/server/api";
import type { RequestHandler } from "./$types";

export const POST: RequestHandler = async (event) => {
	const body = await event.request.json();
	return proxyPost(event, "/api/bookmarks/check", body);
};
