import { encodePathParam, invalidPathResponse, proxyGet } from "$lib/server/api";
import type { RequestHandler } from "./$types";

export const GET: RequestHandler = async (event) => {
 const id = encodePathParam(event.params.id);
 if (id === null) return invalidPathResponse();
 return proxyGet(event, `/api/documents/${id}`);
};
