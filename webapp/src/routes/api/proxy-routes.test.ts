// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Every SvelteKit proxy route under src/routes/api: the upstream path and
// method each one calls, with the browser-facing request it receives.

const { logger } = vi.hoisted(() => ({
	logger: { info: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));
vi.mock("$app/env/private", () => ({ API_URL: "http://backend.test:8080", DOCS_PROXY_SECRET: "proxy-secret" }));
vi.mock("$lib/server/logger", () => ({ logger }));

const BASE = "http://backend.test:8080";

type Handler = (event: unknown) => Promise<Response>;
type RouteModule = Partial<Record<"GET" | "POST" | "DELETE", Handler>>;

const routes = import.meta.glob<RouteModule>("./**/+server.ts");

interface Case {
	route: string;
	method: "GET" | "POST" | "DELETE";
	/** Browser-side path + query the route receives. */
	url?: string;
	params?: Record<string, string>;
	body?: unknown;
	upstream: string;
	upstreamMethod?: string;
}

const CASES: Case[] = [
	{ route: "./health/+server.ts", method: "GET", upstream: "/health" },
	{
		route: "./search/+server.ts",
		method: "GET",
		url: "/api/search?q=port+8080&source=docs&exclude_types=not-docs%2Cprompt&limit=100",
		upstream: "/api/search?q=port+8080&source=docs&exclude_types=not-docs%2Cprompt&limit=100",
	},
	{ route: "./sources/tree/+server.ts", method: "GET", upstream: "/api/sources/tree" },
	{
		route: "./sources/[name]/tree/+server.ts",
		method: "GET",
		params: { name: "my source" },
		upstream: "/api/sources/my%20source/tree",
	},
	{
		route: "./documents/[...id]/+server.ts",
		method: "GET",
		params: { id: "src:docs/a.md" },
		// The doc-ID colon must survive: the backend route splits on it.
		upstream: "/api/documents/src:docs/a.md",
	},
	{
		route: "./files/[...id]/+server.ts",
		method: "GET",
		params: { id: "src:docs/a.pdf" },
		upstream: "/api/files/src:docs/a.pdf",
	},
	{ route: "./scan/+server.ts", method: "POST", upstream: "/rescan", body: {} },
	{ route: "./conversations/+server.ts", method: "GET", upstream: "/api/conversations" },
	{
		route: "./conversations/[id]/+server.ts",
		method: "GET",
		params: { id: "abc/123" },
		upstream: "/api/conversations/abc%2F123",
	},
	{
		route: "./conversations/[id]/+server.ts",
		method: "DELETE",
		params: { id: "abc123" },
		upstream: "/api/conversations/abc123",
	},
	{
		route: "./bookmarks/+server.ts",
		method: "GET",
		url: "/api/bookmarks",
		upstream: "/api/bookmarks?user_id=default",
	},
	{
		route: "./bookmarks/+server.ts",
		method: "GET",
		url: "/api/bookmarks?user_id=a%26b",
		upstream: "/api/bookmarks?user_id=a%26b",
	},
	{
		route: "./bookmarks/+server.ts",
		method: "POST",
		body: { doc_id: "src:a.md" },
		upstream: "/api/bookmarks",
	},
	{
		route: "./bookmarks/check/+server.ts",
		method: "POST",
		body: { doc_ids: ["src:a.md"] },
		upstream: "/api/bookmarks/check",
	},
	{
		route: "./bookmarks/[...id]/+server.ts",
		method: "DELETE",
		params: { id: "src:a.md" },
		upstream: "/api/bookmarks/src:a.md",
	},
	{
		route: "./chat/stream/+server.ts",
		method: "POST",
		body: { message: "hi" },
		upstream: "/api/chat/stream",
	},
];

/** What a signed-in browser sends through Cloudflare: the Access JWT, its cookie and the visitor's IP. */
const BROWSER_HEADERS = {
	"Cf-Access-Jwt-Assertion": "eyJ.user.sig",
	Cookie: "CF_Authorization=eyJ.user.sig; theme=dark",
	"CF-Connecting-IP": "203.0.113.5",
	"User-Agent": "test",
};

function eventFor(c: Case) {
	const url = new URL(c.url ?? "/api/x", "http://localhost");
	const headers: Record<string, string> = { ...BROWSER_HEADERS };
	const init: RequestInit = { method: c.method, headers };
	if (c.body !== undefined) {
		init.body = JSON.stringify(c.body);
		headers["Content-Type"] = "application/json";
	}
	return { url, params: c.params ?? {}, request: new Request(url, init), getClientAddress: () => "172.18.0.4" };
}

async function handlerFor(route: string, method: Case["method"]): Promise<Handler> {
	const load = routes[route];
	expect(load, `no route module at ${route}`).toBeDefined();
	const handler = (await load())[method];
	expect(handler, `${route} exports no ${method}`).toBeDefined();
	return handler!;
}

function stubFetch(response: () => Response | Promise<Response>) {
	const fn = vi.fn<typeof fetch>(async () => response());
	vi.stubGlobal("fetch", fn);
	return fn;
}

beforeEach(() => vi.clearAllMocks());
afterEach(() => vi.unstubAllGlobals());

describe("route table", () => {
	it("covers every proxy route exactly as it exists on disk", () => {
		const tested = new Set(CASES.map((c) => c.route));
		expect([...tested].sort()).toEqual(Object.keys(routes).sort());
	});
});

describe.each(CASES)("$method $route", (c) => {
	it(`calls ${c.method === "GET" ? "GET" : c.method} ${c.upstream}`, async () => {
		const fetchMock = stubFetch(() => new Response('{"ok":true}', { headers: { "Content-Type": "application/json" } }));
		const handler = await handlerFor(c.route, c.method);
		const res = await handler(eventFor(c));

		expect(fetchMock).toHaveBeenCalledOnce();
		const [url, init] = fetchMock.mock.calls[0];
		expect(url).toBe(`${BASE}${c.upstream}`);
		expect(init?.method ?? "GET").toBe(c.upstreamMethod ?? c.method);
		if (c.body !== undefined) expect(JSON.parse(String(init?.body))).toEqual(c.body);
		expect(res.status).toBe(200);
	});

	it("forwards the Access JWT, the proxy secret and the visitor IP, and no cookie", async () => {
		const fetchMock = stubFetch(() => new Response("{}"));
		const handler = await handlerFor(c.route, c.method);
		await handler(eventFor(c));
		const sent = Object.fromEntries(new Headers(fetchMock.mock.calls[0][1]?.headers).entries());
		expect(sent["cf-access-jwt-assertion"]).toBe("eyJ.user.sig");
		expect(sent["x-docs-proxy-secret"]).toBe("proxy-secret");
		expect(sent["x-docs-client-ip"]).toBe("203.0.113.5");
		expect(sent).not.toHaveProperty("cookie");
		expect(sent).not.toHaveProperty("user-agent");
		expect(sent).not.toHaveProperty("cf-connecting-ip");
	});

	it("answers 502 when the backend is unreachable", async () => {
		stubFetch(() => {
			throw new TypeError("fetch failed");
		});
		const handler = await handlerFor(c.route, c.method);
		const res = await handler(eventFor(c));
		expect(res.status).toBe(502);
		const text = await res.text();
		// JSON routes answer {"error": ...}; the binary files route answers plain text.
		const message = res.headers.get("Content-Type") === "application/json" ? JSON.parse(text).error : text;
		expect(message).toBe("Backend unavailable");
	});
});

describe("chat/stream", () => {
	const c = CASES.find((x) => x.route === "./chat/stream/+server.ts")!;

	it("streams the upstream SSE body with event-stream headers", async () => {
		const sse = 'event: status\ndata: {"status":"thinking"}\n\nevent: reply\ndata: {"reply":"hi","conversation_id":"c1"}\n\n';
		stubFetch(() => new Response(sse, { headers: { "Content-Type": "text/event-stream" } }));
		const handler = await handlerFor(c.route, "POST");
		const res = await handler(eventFor(c));
		expect(res.status).toBe(200);
		expect(res.headers.get("Content-Type")).toBe("text/event-stream");
		expect(res.headers.get("Cache-Control")).toBe("no-cache");
		expect(await res.text()).toBe(sse);
	});

	it("forwards each event as it arrives, without waiting for the stream to end", async () => {
		const first = 'event: status\ndata: {"status":"thinking"}\n\n';
		let upstreamController!: ReadableStreamDefaultController<Uint8Array>;
		const upstreamBody = new ReadableStream<Uint8Array>({
			start(controller) {
				upstreamController = controller;
				controller.enqueue(new TextEncoder().encode(first));
				// ...and the upstream stays open, as it does while the model thinks.
			},
		});
		stubFetch(() => new Response(upstreamBody, { headers: { "Content-Type": "text/event-stream" } }));
		const handler = await handlerFor(c.route, "POST");
		const res = await handler(eventFor(c));

		const reader = res.body!.getReader();
		const chunk = await reader.read();
		expect(chunk.done).toBe(false);
		expect(new TextDecoder().decode(chunk.value)).toBe(first);

		upstreamController.close();
		expect((await reader.read()).done).toBe(true);
	});

	it("passes an upstream error status through as JSON", async () => {
		stubFetch(() => new Response('{"error":"Chat is misconfigured"}', { status: 503 }));
		const handler = await handlerFor(c.route, "POST");
		const res = await handler(eventFor(c));
		expect(res.status).toBe(503);
		expect(res.headers.get("Content-Type")).toBe("application/json");
		expect(await res.json()).toEqual({ error: "Chat is misconfigured" });
	});
});

describe("search", () => {
	const c = CASES.find((x) => x.route === "./search/+server.ts")!;

	it("forwards X-Search-Degraded from the docs server", async () => {
		stubFetch(() => new Response("[]", { headers: { "X-Search-Degraded": "dense,rerank" } }));
		const handler = await handlerFor(c.route, "GET");
		const res = await handler(eventFor(c));
		expect(res.headers.get("X-Search-Degraded")).toBe("dense,rerank");
	});

	it("sends no X-Search-Degraded when the search was healthy", async () => {
		stubFetch(() => new Response("[]"));
		const handler = await handlerFor(c.route, "GET");
		const res = await handler(eventFor(c));
		expect(res.headers.has("X-Search-Degraded")).toBe(false);
	});

	it("aborts its upstream call when the browser aborts", async () => {
		const fetchMock = stubFetch(() => new Response("[]"));
		const browser = new AbortController();
		const event = eventFor(c);
		const handler = await handlerFor(c.route, "GET");
		await handler({ ...event, request: new Request(event.request, { signal: browser.signal }) });

		const sent = fetchMock.mock.calls[0][1] as RequestInit;
		expect(sent.signal?.aborted).toBe(false);
		browser.abort();
		expect(sent.signal?.aborted).toBe(true);
	});
});

describe("path traversal in route params", () => {
	// SvelteKit decodes params, so DELETE /api/bookmarks/..%2Fconversations%2Fx arrives
	// as id "../conversations/x". Pasted into the upstream URL unencoded, it resolves to
	// /api/conversations/x: a bookmark delete would delete a conversation.
	it("DELETE /api/bookmarks/..%2Fconversations%2Fx answers 400 and makes no upstream call", async () => {
		const fetchMock = stubFetch(() => new Response("{}"));
		const handler = await handlerFor("./bookmarks/[...id]/+server.ts", "DELETE");
		const res = await handler(
			eventFor({ route: "", method: "DELETE", params: { id: "../conversations/x" }, upstream: "" }),
		);
		const reached = fetchMock.mock.calls.map(([u]) => new URL(String(u)).pathname);
		expect(reached, `the upstream call reached ${reached.join(", ")}`).toEqual([]);
		expect(res.status).toBe(400);
	});

	const PARAM_ROUTES: [string, Case["method"], string][] = [
		["./bookmarks/[...id]/+server.ts", "DELETE", "id"],
		["./documents/[...id]/+server.ts", "GET", "id"],
		["./files/[...id]/+server.ts", "GET", "id"],
		["./conversations/[id]/+server.ts", "GET", "id"],
		["./conversations/[id]/+server.ts", "DELETE", "id"],
		["./sources/[name]/tree/+server.ts", "GET", "name"],
	];
	const BAD = ["..", ".", "../conversations/x", "src:docs/../../rescan", "src:docs\\..\\x"];

	describe.each(PARAM_ROUTES)("%s %s", (route, method, param) => {
		it.each(BAD)("refuses %s with 400 and no upstream call", async (value) => {
			const fetchMock = stubFetch(() => new Response("{}"));
			const handler = await handlerFor(route, method);
			const res = await handler(eventFor({ route, method, params: { [param]: value }, upstream: "" }));
			expect(fetchMock).not.toHaveBeenCalled();
			expect(res.status).toBe(400);
			expect(await res.json()).toEqual({ error: "Invalid document ID" });
		});
	});

	it("encodes each segment of a doc ID and keeps the colon and slashes", async () => {
		const fetchMock = stubFetch(() => new Response("{}"));
		const handler = await handlerFor("./documents/[...id]/+server.ts", "GET");
		await handler(eventFor({ route: "", method: "GET", params: { id: "my-src:docs/a b?#.md" }, upstream: "" }));
		expect(fetchMock.mock.calls[0][0]).toBe(`${BASE}/api/documents/my-src:docs/a%20b%3F%23.md`);
	});
});

describe("conversations/[id] DELETE", () => {
	it("passes a 404 through", async () => {
		stubFetch(() => new Response('{"error":"Not found"}', { status: 404 }));
		const handler = await handlerFor("./conversations/[id]/+server.ts", "DELETE");
		const res = await handler(eventFor({ route: "", method: "DELETE", params: { id: "nope" }, upstream: "" }));
		expect(res.status).toBe(404);
		expect(await res.json()).toEqual({ error: "Not found" });
	});
});
