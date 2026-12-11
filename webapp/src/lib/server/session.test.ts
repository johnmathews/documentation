// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { logger } = vi.hoisted(() => ({
	logger: { info: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));
vi.mock("$app/env/private", () => ({ API_URL: "http://backend.test:8080", DOCS_PROXY_SECRET: "proxy-secret" }));
vi.mock("$lib/server/logger", () => ({ logger }));

import { loadScope } from "$lib/server/session";
import type { IncomingRequest } from "$lib/server/api";

function incoming(headers: Record<string, string> = {}): IncomingRequest {
	return { request: new Request("http://webapp.test/", { headers }), getClientAddress: () => "192.0.2.1" };
}

function stubFetch(impl: () => Response | Promise<Response>) {
	const fn = vi.fn<typeof fetch>(async () => impl());
	vi.stubGlobal("fetch", fn);
	return fn;
}

beforeEach(() => vi.clearAllMocks());
afterEach(() => vi.unstubAllGlobals());

describe("loadScope", () => {
	it("asks the docs server, forwarding the Access JWT, secret and client IP", async () => {
		const fetchMock = stubFetch(() => Response.json({ scope: "private" }));
		const scope = await loadScope(incoming({ "Cf-Access-Jwt-Assertion": "eyJ.a.b", Cookie: "x=1" }));
		expect(scope).toBe("private");
		const [url, init] = fetchMock.mock.calls[0];
		expect(url).toBe("http://backend.test:8080/api/session");
		const sent = Object.fromEntries(new Headers(init?.headers).entries());
		expect(sent).toEqual({
			"cf-access-jwt-assertion": "eyJ.a.b",
			"x-docs-proxy-secret": "proxy-secret",
			"x-docs-client-ip": "192.0.2.1",
		});
	});

	it("returns public when the docs server says so", async () => {
		stubFetch(() => Response.json({ scope: "public" }));
		expect(await loadScope(incoming())).toBe("public");
	});

	it.each([
		["a non-2xx status", () => new Response("{}", { status: 404 })],
		["an unknown scope", () => Response.json({ scope: "admin" })],
		["a body that is not JSON", () => new Response("<html>")],
		["a null body", () => Response.json(null)],
	])("fails closed to public on %s", async (_label, respond) => {
		stubFetch(respond);
		expect(await loadScope(incoming())).toBe("public");
	});

	it("fails closed to public and logs when the docs server is unreachable", async () => {
		stubFetch(() => {
			throw new TypeError("fetch failed");
		});
		expect(await loadScope(incoming())).toBe("public");
		expect(logger.warn).toHaveBeenCalledWith(
			"Session lookup failed; treating the visitor as public",
			expect.objectContaining({ event: "session_error", error: "fetch failed" }),
		);
	});
});
