import { encodePathParam, invalidPathResponse, proxyGet } from "$lib/server/api";
import type { RequestHandler } from "./$types";

export const GET: RequestHandler = async (event) => {
	// encodeURIComponent keeps the name one segment ("/" becomes %2F), but a URL still resolves "." and "..".
	const name = event.params.name ?? "";
	if (encodePathParam(name) === null) return invalidPathResponse();
	return proxyGet(event, `/api/sources/${encodeURIComponent(name)}/tree`);
};
