import { getApiBase, upstreamHeaders } from "$lib/server/api";
import type { RequestHandler } from "./$types";

// Streams the body as it arrives, so it calls fetch itself rather than a proxy helper (which buffer or log on
// completion); it forwards the same identity headers through upstreamHeaders.
export const POST: RequestHandler = async (event) => {
	try {
		const body = await event.request.json();
		const res = await fetch(`${getApiBase()}/api/chat/stream`, {
			method: "POST",
			headers: { ...upstreamHeaders(event), "Content-Type": "application/json" },
			body: JSON.stringify(body),
		});

		if (!res.ok) {
			return new Response(res.body, {
				status: res.status,
				headers: { "Content-Type": "application/json" },
			});
		}

		return new Response(res.body, {
			status: 200,
			headers: {
				"Content-Type": "text/event-stream",
				"Cache-Control": "no-cache",
				"Connection": "keep-alive",
			},
		});
	} catch {
		return new Response(JSON.stringify({ error: "Backend unavailable" }), {
			status: 502,
			headers: { "Content-Type": "application/json" },
		});
	}
};
