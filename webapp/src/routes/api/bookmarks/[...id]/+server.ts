import { encodePathParam, invalidPathResponse, proxyDelete } from "$lib/server/api";
import type { RequestHandler } from "./$types";

export const DELETE: RequestHandler = async (event) => {
	const id = encodePathParam(event.params.id);
	if (id === null) return invalidPathResponse();
	return proxyDelete(event, `/api/bookmarks/${id}`);
};
