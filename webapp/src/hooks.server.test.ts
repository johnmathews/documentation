// @vitest-environment node
import { beforeEach, describe, expect, it, vi } from "vitest";

const { logger } = vi.hoisted(() => ({
	logger: { info: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));
vi.mock("$env/dynamic/private", () => ({ env: { API_URL: "http://backend.test:8080" } }));
vi.mock("$lib/server/logger", () => ({ logger, newRequestId: () => "req1" }));

import { handle, handleError } from "./hooks.server";
import { buildCspHeader } from "$lib/server/csp";

type HandleInput = Parameters<typeof handle>[0];
type ErrorInput = Parameters<typeof handleError>[0];

function event(path: string, method = "GET") {
	const url = new URL(`http://localhost${path}`);
	return { url, request: new Request(url, { method }), locals: {} as { requestId?: string } };
}

async function run(path: string, response: Response, method = "GET") {
	const ev = event(path, method);
	const resolve = vi.fn(async () => response);
	const res = await handle({ event: ev, resolve } as unknown as HandleInput);
	return { ev, res, resolve };
}

beforeEach(() => {
	logger.info.mockClear();
	logger.warn.mockClear();
	logger.error.mockClear();
});

describe("module start-up", () => {
	it("logged server_start with the resolved API URL", async () => {
		vi.resetModules();
		await import("./hooks.server");
		expect(logger.info).toHaveBeenCalledWith(
			"Webapp starting",
			expect.objectContaining({ event: "server_start", api_url: "http://backend.test:8080" }),
		);
	});
});

describe("handle", () => {
	it("sets the CSP header when the response has none", async () => {
		const { res, resolve } = await run("/", new Response("ok"));
		expect(resolve).toHaveBeenCalledOnce();
		expect(res.headers.get("content-security-policy")).toBe(buildCspHeader());
	});

	it("keeps a CSP header the route already set", async () => {
		const own = new Response("ok", { headers: { "content-security-policy": "default-src 'none'" } });
		const { res } = await run("/api/files/x", own);
		expect(res.headers.get("content-security-policy")).toBe("default-src 'none'");
	});

	it("stores a request id on locals and logs request_done at info for a 2xx", async () => {
		const { ev } = await run("/doc/src:a.md", new Response("ok"));
		expect(ev.locals.requestId).toBe("req1");
		expect(logger.info).toHaveBeenCalledWith(
			"Request completed",
			expect.objectContaining({
				event: "request_done",
				request_id: "req1",
				method: "GET",
				path: "/doc/src:a.md",
				status: 200,
			}),
		);
	});

	it("logs a 4xx at warn and a 5xx at error", async () => {
		await run("/missing", new Response("no", { status: 404 }));
		expect(logger.warn).toHaveBeenCalledWith("Request completed", expect.objectContaining({ status: 404 }));

		await run("/api/scan", new Response("boom", { status: 502 }), "POST");
		expect(logger.error).toHaveBeenCalledWith(
			"Request completed",
			expect.objectContaining({ status: 502, method: "POST" }),
		);
	});
});

describe("handleError", () => {
	it("logs server_error with the request id and stack and hides the detail", () => {
		const ev = event("/doc/x");
		ev.locals.requestId = "req9";
		const err = new Error("kaboom");
		const out = handleError({ error: err, event: ev } as unknown as ErrorInput);
		expect(out).toEqual({ message: "Internal server error" });
		expect(logger.error).toHaveBeenCalledWith(
			"Unhandled server error",
			expect.objectContaining({
				event: "server_error",
				request_id: "req9",
				path: "/doc/x",
				error: "kaboom",
				stack: err.stack,
			}),
		);
	});

	it("stringifies a non-Error throw and omits the stack", () => {
		handleError({ error: "plain string", event: event("/x") } as unknown as ErrorInput);
		expect(logger.error).toHaveBeenCalledWith(
			"Unhandled server error",
			expect.objectContaining({ error: "plain string", stack: undefined }),
		);
	});
});
