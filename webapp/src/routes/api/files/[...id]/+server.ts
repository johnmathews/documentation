import { encodePathParam, invalidPathResponse, proxyGetRaw } from "$lib/server/api";
import type { RequestHandler } from "./$types";

export const GET: RequestHandler = async (event) => {
 const id = encodePathParam(event.params.id);
 if (id === null) return invalidPathResponse();
 return proxyGetRaw(event, `/api/files/${id}`);
};
