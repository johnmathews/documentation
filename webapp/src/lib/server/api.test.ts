// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { env, logger } = vi.hoisted(() => ({
	env: {} as Record<string, string | undefined>,
	logger: { info: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));
// A getter so each test can change API_URL after the module is imported.
vi.mock("$app/env/private", () => ({
	get API_URL() {
		return env.API_URL;
	},
}));
vi.mock("$lib/server/logger", () => ({ logger }));

import { getApiBase, proxyDelete, proxyGet, proxyGetRaw, proxyPost } from "$lib/server/api";

const BASE = "http://backend.test:8080";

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

describe("proxyGet", () => {
	it("builds the upstream URL from API_URL and the path", async () => {
		const fetchMock = mockFetch(async () => upstream("[]"));
		await proxyGet("/api/sources/tree");
		expect(fetchMock).toHaveBeenCalledWith(`${BASE}/api/sources/tree`);
	});

	it("passes the status and body through as JSON", async () => {
		mockFetch(async () => upstream('{"error":"Not found"}', { status: 404 }));
		const res = await proxyGet("/api/documents/x:y.md");
		expect(res.status).toBe(404);
		expect(res.headers.get("Content-Type")).toBe("application/json");
		expect(await res.json()).toEqual({ error: "Not found" });
	});

	it("returns 502 and logs upstream_error when the backend is unreachable", async () => {
		mockFetch(async () => {
			throw new TypeError("fetch failed");
		});
		const res = await proxyGet("/health");
		expect(res.status).toBe(502);
		expect(await res.json()).toEqual({ error: "Backend unavailable" });
		expect(logger.error).toHaveBeenCalledWith(
			"Upstream call failed",
			expect.objectContaining({ event: "upstream_error", method: "GET", upstream_path: "/health", error: "fetch failed" }),
		);
	});

	it("logs a 5xx upstream status as an error", async () => {
		mockFetch(async () => upstream("{}", { status: 503 }));
		await proxyGet("/health");
		expect(logger.error).toHaveBeenCalledWith(
			"Upstream returned server error",
			expect.objectContaining({ event: "upstream_call", upstream_status: 503 }),
		);
	});

	it("logs a 4xx upstream status as a warning", async () => {
		mockFetch(async () => upstream("{}", { status: 400 }));
		await proxyGet("/api/search?q=x&limit=abc");
		expect(logger.warn).toHaveBeenCalledWith(
			"Upstream returned client error",
			expect.objectContaining({ upstream_status: 400, upstream_path: "/api/search?q=x&limit=abc" }),
		);
		expect(logger.error).not.toHaveBeenCalled();
	});

	it("logs a slow successful call as a warning", async () => {
		mockFetch(async () => upstream("{}"));
		elapse(1500);
		await proxyGet("/api/search?q=x");
		expect(logger.warn).toHaveBeenCalledWith(
			"Slow upstream call",
			expect.objectContaining({ duration_ms: 1500, upstream_status: 200 }),
		);
	});

	it("logs nothing for a fast successful call", async () => {
		mockFetch(async () => upstream("{}"));
		elapse(20);
		await proxyGet("/health");
		expect(logger.info).not.toHaveBeenCalled();
		expect(logger.warn).not.toHaveBeenCalled();
		expect(logger.error).not.toHaveBeenCalled();
	});

	it("passes a listed upstream header and drops an unlisted one", async () => {
		mockFetch(async () =>
			upstream("[]", { headers: { "X-Search-Degraded": "dense", "X-Internal": "secret" } }),
		);
		const res = await proxyGet("/api/search?q=x", ["X-Search-Degraded"]);
		expect(res.headers.get("X-Search-Degraded")).toBe("dense");
		expect(res.headers.get("X-Internal")).toBeNull();
		expect(res.headers.get("Content-Type")).toBe("application/json");
	});

	it("leaves out a listed header the upstream did not send", async () => {
		mockFetch(async () => upstream("[]"));
		const res = await proxyGet("/api/search?q=x", ["X-Search-Degraded"]);
		expect(res.headers.has("X-Search-Degraded")).toBe(false);
	});

	it("passes no upstream headers when none are listed", async () => {
		mockFetch(async () => upstream("[]", { headers: { "X-Search-Degraded": "dense" } }));
		const res = await proxyGet("/api/search?q=x");
		expect(res.headers.has("X-Search-Degraded")).toBe(false);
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
		const res = await proxyGetRaw("/api/files/src:docs/a.pdf");
		expect(fetchMock).toHaveBeenCalledWith(`${BASE}/api/files/src:docs/a.pdf`);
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
		const res = await proxyGetRaw("/api/files/src:a.bin");
		expect(res.headers.get("Content-Type")).toBe("application/octet-stream");
		expect(res.headers.has("Content-Disposition")).toBe(false);
	});

	it("passes an upstream error status through", async () => {
		mockFetch(async () => upstream("missing", { status: 404, headers: { "Content-Type": "text/plain" } }));
		const res = await proxyGetRaw("/api/files/src:gone.pdf");
		expect(res.status).toBe(404);
		expect(logger.warn).toHaveBeenCalled();
	});

	it("returns a plain-text 502 when the backend is unreachable", async () => {
		mockFetch(async () => {
			throw new Error("ECONNREFUSED");
		});
		const res = await proxyGetRaw("/api/files/src:a.pdf");
		expect(res.status).toBe(502);
		expect(res.headers.get("Content-Type")).toBe("text/plain");
		expect(await res.text()).toBe("Backend unavailable");
	});
});

describe("proxyDelete", () => {
	it("sends DELETE to the upstream path and passes the status through", async () => {
		const fetchMock = mockFetch(async () => upstream('{"deleted":true}'));
		const res = await proxyDelete("/api/bookmarks/src:a.md");
		expect(fetchMock).toHaveBeenCalledWith(`${BASE}/api/bookmarks/src:a.md`, { method: "DELETE" });
		expect(res.status).toBe(200);
		expect(await res.json()).toEqual({ deleted: true });
	});

	it("returns 502 when the backend is unreachable", async () => {
		mockFetch(async () => {
			throw new Error("down");
		});
		const res = await proxyDelete("/api/bookmarks/src:a.md");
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
		const res = await proxyPost("/api/bookmarks", { doc_id: "src:a.md" });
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
		const res = await proxyPost("/rescan", {});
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
		const pending = proxyPost("/rescan", {});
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
