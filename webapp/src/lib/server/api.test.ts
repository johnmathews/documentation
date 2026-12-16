// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { env, logger } = vi.hoisted(() => ({
	env: {} as Record<string, string | undefined>,
	logger: { info: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));
// Getters so each test can change the variables after the module is imported.
vi.mock("$app/env/private", () => ({
	get API_URL() {
		return env.API_URL;
	},
	get DOCS_PROXY_SECRET() {
		return env.DOCS_PROXY_SECRET;
	},
}));
vi.mock("$lib/server/logger", () => ({ logger }));

import {
	encodePathParam,
	getApiBase,
	proxyDelete,
	proxyGet,
	proxyGetRaw,
	proxyPost,
	upstreamHeaders,
	type IncomingRequest,
} from "$lib/server/api";

const BASE = "http://backend.test:8080";

/** An incoming browser request as a route sees it. */
function incoming(headers: Record<string, string> = {}, clientAddress = "192.0.2.10"): IncomingRequest {
	return {
		request: new Request("http://webapp.test/api/x", { headers }),
		getClientAddress: () => clientAddress,
	};
}

/** A request with no identity, from 192.0.2.10. */
const EV = incoming();

/** The headers of the n-th upstream call, as a plain lower-cased map. */
function sentHeaders(fetchMock: ReturnType<typeof vi.fn>, n = 0): Record<string, string> {
	const init = fetchMock.mock.calls[n][1] as RequestInit | undefined;
	return Object.fromEntries(new Headers(init?.headers).entries());
}

function upstream(body: BodyInit | null, init: ResponseInit = {}): Response {
	return new Response(body, init);
}

function mockFetch(impl: (...args: Parameters<typeof fetch>) => Promise<Response>) {
	const fn = vi.fn(impl);
	vi.stubGlobal("fetch", fn);
	return fn;
}

/** Make the next upstream call appear to take `ms` milliseconds. */
function elapse(ms: number) {
	vi.spyOn(performance, "now").mockReturnValueOnce(0).mockReturnValueOnce(ms);
}

beforeEach(() => {
	env.API_URL = BASE;
	env.DOCS_PROXY_SECRET = undefined;
	vi.clearAllMocks();
});

afterEach(() => {
	vi.restoreAllMocks();
	vi.unstubAllGlobals();
	vi.useRealTimers();
});

describe("getApiBase", () => {
	it("uses API_URL when set", () => {
		expect(getApiBase()).toBe(BASE);
	});

	it("defaults to the backend's local port", () => {
		env.API_URL = undefined;
		expect(getApiBase()).toBe("http://localhost:8080");
	});
});

describe("upstreamHeaders", () => {
	it("forwards the Access JWT unchanged, the proxy secret and the client IP", () => {
		env.DOCS_PROXY_SECRET = "s3cret";
		const headers = upstreamHeaders(incoming({ "Cf-Access-Jwt-Assertion": "eyJ.a.b" }, "198.51.100.7"));
		expect(headers).toEqual({
			"Cf-Access-Jwt-Assertion": "eyJ.a.b",
			"X-Docs-Proxy-Secret": "s3cret",
			"X-Docs-Client-IP": "198.51.100.7",
		});
	});

	it("sends no JWT header when the browser sent none, and no secret when it is unset", () => {
		expect(upstreamHeaders(incoming())).toEqual({ "X-Docs-Client-IP": "192.0.2.10" });
	});

	it("prefers CF-Connecting-IP over the socket address", () => {
		const headers = upstreamHeaders(incoming({ "CF-Connecting-IP": " 203.0.113.9 " }, "10.0.0.1"));
		expect(headers["X-Docs-Client-IP"]).toBe("203.0.113.9");
	});

	it("leaves out the client IP when the address is unavailable", () => {
		const event: IncomingRequest = {
			request: new Request("http://webapp.test/"),
			getClientAddress: () => {
				throw new Error("no address");
			},
		};
		expect(upstreamHeaders(event)).toEqual({});
	});

	it("forwards no cookie, Authorization or other incoming header", () => {
		env.DOCS_PROXY_SECRET = "s3cret";
		const headers = upstreamHeaders(
			incoming({
				Cookie: "CF_Authorization=eyJ.cookie; other=1",
				Authorization: "Bearer browser-token",
				"X-Docs-Proxy-Secret": "forged",
				"X-Docs-Client-IP": "127.0.0.1",
				"X-Forwarded-For": "10.9.9.9",
				"User-Agent": "test",
			}),
		);
		expect(Object.keys(headers).sort()).toEqual(["X-Docs-Client-IP", "X-Docs-Proxy-Secret"]);
		expect(headers["X-Docs-Proxy-Secret"]).toBe("s3cret");
		expect(headers["X-Docs-Client-IP"]).toBe("192.0.2.10");
	});
});

describe("every proxy helper forwards identity and nothing else", () => {
	const browser = () =>
		incoming(
			{
				"Cf-Access-Jwt-Assertion": "eyJ.user.sig",
				Cookie: "CF_Authorization=eyJ.cookie",
				Authorization: "Bearer nope",
				"User-Agent": "test",
			},
			"198.51.100.20",
		);
	const helpers: [string, (ev: IncomingRequest) => Promise<Response>][] = [
		["proxyGet", (ev) => proxyGet(ev, "/health")],
		["proxyGetRaw", (ev) => proxyGetRaw(ev, "/api/files/src:a.pdf")],
		["proxyDelete", (ev) => proxyDelete(ev, "/api/bookmarks/src:a.md")],
		["proxyPost", (ev) => proxyPost(ev, "/api/bookmarks", { doc_id: "src:a.md" })],
	];

	it.each(helpers)("%s", async (_name, call) => {
		env.DOCS_PROXY_SECRET = "s3cret";
		const fetchMock = mockFetch(async () => upstream("{}"));
		await call(browser());
		const sent = sentHeaders(fetchMock);
		expect(sent["cf-access-jwt-assertion"]).toBe("eyJ.user.sig");
		expect(sent["x-docs-proxy-secret"]).toBe("s3cret");
		expect(sent["x-docs-client-ip"]).toBe("198.51.100.20");
		expect(sent).not.toHaveProperty("cookie");
		expect(sent).not.toHaveProperty("authorization");
		expect(sent).not.toHaveProperty("user-agent");
	});
});

describe("encodePathParam", () => {
	it.each([
		["src:docs/a.md", "src:docs/a.md"],
		["src:docs/a b#1?.md", "src:docs/a%20b%231%3F.md"],
		["src:.github/x.md", "src:.github/x.md"],
		["src:docs/...md", "src:docs/...md"],
	])("encodes %s as %s", (input, expected) => {
		expect(encodePathParam(input)).toBe(expected);
	});

	it.each(["../conversations/x", "src:docs/../../x", "./x", "src:docs/.", "..", "src:docs\\..\\x", "a\\b"])(
		"refuses %s",
		(input) => {
			expect(encodePathParam(input)).toBeNull();
		},
	);
});

describe("proxyGet", () => {
	it("builds the upstream URL from API_URL and the path", async () => {
		const fetchMock = mockFetch(async () => upstream("[]"));
		await proxyGet(EV, "/api/sources/tree");
		expect(fetchMock.mock.calls[0][0]).toBe(`${BASE}/api/sources/tree`);
	});

	it("passes the status and body through as JSON", async () => {
		mockFetch(async () => upstream('{"error":"Not found"}', { status: 404 }));
		const res = await proxyGet(EV, "/api/documents/x:y.md");
		expect(res.status).toBe(404);
		expect(res.headers.get("Content-Type")).toBe("application/json");
		expect(await res.json()).toEqual({ error: "Not found" });
	});

	it("returns 502 and logs upstream_error when the backend is unreachable", async () => {
		mockFetch(async () => {
			throw new TypeError("fetch failed");
		});
		const res = await proxyGet(EV, "/health");
		expect(res.status).toBe(502);
		expect(await res.json()).toEqual({ error: "Backend unavailable" });
		expect(logger.error).toHaveBeenCalledWith(
			"Upstream call failed",
			expect.objectContaining({ event: "upstream_error", method: "GET", upstream_path: "/health", error: "fetch failed" }),
		);
	});

	it("logs a 5xx upstream status as an error", async () => {
		mockFetch(async () => upstream("{}", { status: 503 }));
		await proxyGet(EV, "/health");
		expect(logger.error).toHaveBeenCalledWith(
			"Upstream returned server error",
			expect.objectContaining({ event: "upstream_call", upstream_status: 503 }),
		);
	});

	it("logs a 4xx upstream status as a warning", async () => {
		mockFetch(async () => upstream("{}", { status: 400 }));
		await proxyGet(EV, "/api/search?q=x&limit=abc");
		expect(logger.warn).toHaveBeenCalledWith(
			"Upstream returned client error",
			expect.objectContaining({ upstream_status: 400, upstream_path: "/api/search?q=x&limit=abc" }),
		);
		expect(logger.error).not.toHaveBeenCalled();
	});

	it("logs a slow successful call as a warning", async () => {
		mockFetch(async () => upstream("{}"));
		elapse(1500);
		await proxyGet(EV, "/api/search?q=x");
		expect(logger.warn).toHaveBeenCalledWith(
			"Slow upstream call",
			expect.objectContaining({ duration_ms: 1500, upstream_status: 200 }),
		);
	});

	it("logs nothing for a fast successful call", async () => {
		mockFetch(async () => upstream("{}"));
		elapse(20);
		await proxyGet(EV, "/health");
		expect(logger.info).not.toHaveBeenCalled();
		expect(logger.warn).not.toHaveBeenCalled();
		expect(logger.error).not.toHaveBeenCalled();
	});

	it("passes a listed upstream header and drops an unlisted one", async () => {
		mockFetch(async () =>
			upstream("[]", { headers: { "X-Search-Degraded": "dense", "X-Internal": "secret" } }),
		);
		const res = await proxyGet(EV, "/api/search?q=x", ["X-Search-Degraded"]);
		expect(res.headers.get("X-Search-Degraded")).toBe("dense");
		expect(res.headers.get("X-Internal")).toBeNull();
		expect(res.headers.get("Content-Type")).toBe("application/json");
	});

	it("leaves out a listed header the upstream did not send", async () => {
		mockFetch(async () => upstream("[]"));
		const res = await proxyGet(EV, "/api/search?q=x", ["X-Search-Degraded"]);
		expect(res.headers.has("X-Search-Degraded")).toBe(false);
	});

	it("passes no upstream headers when none are listed", async () => {
		mockFetch(async () => upstream("[]", { headers: { "X-Search-Degraded": "dense" } }));
		const res = await proxyGet(EV, "/api/search?q=x");
		expect(res.headers.has("X-Search-Degraded")).toBe(false);
	});

	it("aborts the upstream fetch when the browser aborts, and logs it as abandoned", async () => {
		const browser = new AbortController();
		const event: IncomingRequest = {
			request: new Request("http://webapp.test/api/search?q=x", { signal: browser.signal }),
			getClientAddress: () => "192.0.2.10",
		};
		let upstreamSignal: AbortSignal | undefined;
		mockFetch(
			(_url, init) =>
				new Promise((resolve, reject) => {
					upstreamSignal = init?.signal ?? undefined;
					upstreamSignal?.addEventListener("abort", () =>
						reject(new DOMException("This operation was aborted", "AbortError")),
					);
					setTimeout(() => resolve(upstream("[]")), 50);
				}),
		);

		const pending = proxyGet(event, "/api/search?q=x");
		browser.abort();
		const res = await pending;

		expect(upstreamSignal?.aborted).toBe(true);
		expect(res.status).toBe(499);
		expect(logger.error).not.toHaveBeenCalled();
		expect(logger.info).toHaveBeenCalledWith(
			"Upstream call abandoned: the browser went away",
			expect.objectContaining({ event: "upstream_abandoned", method: "GET", upstream_path: "/api/search?q=x" }),
		);
	});

	it("leaves the upstream fetch alone while the browser stays", async () => {
		const fetchMock = mockFetch(async () => upstream("[]"));
		const res = await proxyGet(EV, "/api/search?q=x");
		const init = fetchMock.mock.calls[0][1] as RequestInit;
		expect(init.signal?.aborted).toBe(false);
		expect(res.status).toBe(200);
	});
});

describe("proxyGetRaw", () => {
	it("preserves Content-Type and Content-Disposition and sets Content-Length", async () => {
		const pdf = new Uint8Array([0x25, 0x50, 0x44, 0x46, 0x2d]);
		const fetchMock = mockFetch(async () =>
			upstream(pdf, {
				headers: {
					"Content-Type": "application/pdf",
					"Content-Disposition": 'inline; filename="a.pdf"',
				},
			}),
		);
		const res = await proxyGetRaw(EV, "/api/files/src:docs/a.pdf");
		expect(fetchMock.mock.calls[0][0]).toBe(`${BASE}/api/files/src:docs/a.pdf`);
		expect(res.status).toBe(200);
		expect(res.headers.get("Content-Type")).toBe("application/pdf");
		expect(res.headers.get("Content-Disposition")).toBe('inline; filename="a.pdf"');
		expect(res.headers.get("Content-Length")).toBe("5");
		expect(new Uint8Array(await res.arrayBuffer())).toEqual(pdf);
	});

	it("falls back to octet-stream and omits Content-Disposition when upstream sends neither", async () => {
		mockFetch(async () => {
			const res = upstream("raw");
			res.headers.delete("Content-Type");
			return res;
		});
		const res = await proxyGetRaw(EV, "/api/files/src:a.bin");
		expect(res.headers.get("Content-Type")).toBe("application/octet-stream");
		expect(res.headers.has("Content-Disposition")).toBe(false);
	});

	it("passes an upstream error status through", async () => {
		mockFetch(async () => upstream("missing", { status: 404, headers: { "Content-Type": "text/plain" } }));
		const res = await proxyGetRaw(EV, "/api/files/src:gone.pdf");
		expect(res.status).toBe(404);
		expect(logger.warn).toHaveBeenCalled();
	});

	it("returns a plain-text 502 when the backend is unreachable", async () => {
		mockFetch(async () => {
			throw new Error("ECONNREFUSED");
		});
		const res = await proxyGetRaw(EV, "/api/files/src:a.pdf");
		expect(res.status).toBe(502);
		expect(res.headers.get("Content-Type")).toBe("text/plain");
		expect(await res.text()).toBe("Backend unavailable");
	});
});

describe("proxyDelete", () => {
	it("sends DELETE to the upstream path and passes the status through", async () => {
		const fetchMock = mockFetch(async () => upstream('{"deleted":true}'));
		const res = await proxyDelete(EV, "/api/bookmarks/src:a.md");
		expect(fetchMock.mock.calls[0][0]).toBe(`${BASE}/api/bookmarks/src:a.md`);
		expect(fetchMock.mock.calls[0][1]).toMatchObject({ method: "DELETE" });
		expect(res.status).toBe(200);
		expect(await res.json()).toEqual({ deleted: true });
	});

	it("returns 502 when the backend is unreachable", async () => {
		mockFetch(async () => {
			throw new Error("down");
		});
		const res = await proxyDelete(EV, "/api/bookmarks/src:a.md");
		expect(res.status).toBe(502);
		expect(logger.error).toHaveBeenCalledWith(
			"Upstream call failed",
			expect.objectContaining({ method: "DELETE" }),
		);
	});
});

describe("proxyPost", () => {
	it("POSTs the body as JSON and passes the response through", async () => {
		const fetchMock = mockFetch(async () => upstream('{"ok":true}', { status: 201 }));
		const res = await proxyPost(EV, "/api/bookmarks", { doc_id: "src:a.md" });
		const [url, init] = fetchMock.mock.calls[0];
		expect(url).toBe(`${BASE}/api/bookmarks`);
		expect(init).toMatchObject({
			method: "POST",
			headers: { "Content-Type": "application/json" },
			body: '{"doc_id":"src:a.md"}',
		});
		expect(init?.signal).toBeInstanceOf(AbortSignal);
		expect(res.status).toBe(201);
		expect(await res.json()).toEqual({ ok: true });
	});

	it("returns 502 'Backend unavailable' when the backend is unreachable", async () => {
		mockFetch(async () => {
			throw new Error("ECONNREFUSED");
		});
		const res = await proxyPost(EV, "/rescan", {});
		expect(res.status).toBe(502);
		expect(await res.json()).toEqual({ error: "Backend unavailable" });
	});

	it("aborts after 90 s and returns 502 'Request timed out'", async () => {
		vi.useFakeTimers();
		mockFetch(
			(_url, init) =>
				new Promise((_resolve, reject) => {
					init?.signal?.addEventListener("abort", () =>
						reject(Object.assign(new Error("aborted"), { name: "AbortError" })),
					);
				}),
		);
		const pending = proxyPost(EV, "/rescan", {});
		await vi.advanceTimersByTimeAsync(89_999);
		expect(logger.error).not.toHaveBeenCalled();
		await vi.advanceTimersByTimeAsync(1);
		const res = await pending;
		expect(res.status).toBe(502);
		expect(await res.json()).toEqual({ error: "Request timed out" });
		expect(logger.error).toHaveBeenCalledWith(
			"Upstream call failed",
			expect.objectContaining({ method: "POST", error: "Request timed out after 90s" }),
		);
	});
});
