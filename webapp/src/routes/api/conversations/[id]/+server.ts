import { encodePathParam, invalidPathResponse, proxyDelete, proxyGet } from "$lib/server/api";
import type { RequestHandler } from "./$types";

// encodeURIComponent keeps the ID one segment ("/" becomes %2F), but a URL still resolves "." and "..", so those are
// refused before any upstream call.
export const GET: RequestHandler = async (event) => {
 if (encodePathParam(event.params.id) === null) return invalidPathResponse();
 return proxyGet(event, `/api/conversations/${encodeURIComponent(event.params.id)}`);
};

export const DELETE: RequestHandler = async (event) => {
 if (encodePathParam(event.params.id) === null) return invalidPathResponse();
 return proxyDelete(event, `/api/conversations/${encodeURIComponent(event.params.id)}`);
};
