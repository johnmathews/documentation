import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, waitFor } from "@testing-library/svelte";
import "@testing-library/jest-dom/vitest";
import type { AccessScope, FullDocument, HealthStatus, SourceTree } from "$lib/api";

// Pages that hold a write control or private data, rendered in each scope. The scope reaches a page as
// data.scope from +layout.server.ts.

vi.mock("$app/state", () => ({
	page: { params: { id: "src:docs/a.md" }, url: new URL("http://localhost/") },
}));
vi.mock("$app/navigation", () => ({ goto: vi.fn() }));

const api = vi.hoisted(() => ({
	fetchDocument: vi.fn(),
	fetchHealth: vi.fn(),
	checkBookmarks: vi.fn(),
	listBookmarks: vi.fn(),
	fetchAllSourcesTree: vi.fn(),
}));
vi.mock("$lib/api", async (importOriginal) => ({
	...(await importOriginal<typeof import("$lib/api")>()),
	...api,
}));

import DocPage from "./doc/[id]/+page.svelte";
import BookmarksPage from "./bookmarks/+page.svelte";
import StatusPage from "./status/+page.svelte";
import HomePage from "./+page.svelte";
import FloatingDocControls from "$lib/components/FloatingDocControls.svelte";

const DOC: FullDocument = {
	doc_id: "src:docs/a.md",
	source: "src",
	file_path: "docs/a.md",
	title: "A",
	content: "# A\n\nBody text.",
	created_at: null,
	modified_at: null,
	size_bytes: 10,
};

const HEALTH: HealthStatus = {
	status: "healthy",
	total_sources: 1,
	total_chunks: 1,
	poll_interval_seconds: 60,
	sources: [
		{
			source: "src",
			source_status: "healthy",
			file_count: 1,
			consecutive_failures: 0,
		} as HealthStatus["sources"][number],
	],
};

const TREE: SourceTree = { source: "src", files: [] } as unknown as SourceTree;

function props(scope: AccessScope) {
	return { props: { data: { scope } } as never };
}

beforeEach(() => {
	for (const fn of Object.values(api)) fn.mockReset();
	api.fetchDocument.mockResolvedValue(DOC);
	api.fetchHealth.mockResolvedValue(HEALTH);
	api.checkBookmarks.mockResolvedValue({ [DOC.doc_id]: false });
	api.listBookmarks.mockResolvedValue([]);
	api.fetchAllSourcesTree.mockResolvedValue({ sources: [TREE] });
	vi.stubGlobal("ResizeObserver", class {
		observe() {}
		disconnect() {}
	});
	vi.stubGlobal("IntersectionObserver", class {
		observe() {}
		disconnect() {}
		unobserve() {}
	});
});

afterEach(() => vi.unstubAllGlobals());

describe("doc page", () => {
	it("public: no bookmark toggle and no bookmark lookup", async () => {
		const { container, findByText } = render(DocPage, props("public"));
		expect(await findByText("Body text.")).toBeInTheDocument();
		expect(api.checkBookmarks).not.toHaveBeenCalled();
		expect(container.querySelector(".bookmark-btn")).toBeNull();
		expect(container.querySelector('[aria-label="Add bookmark"]')).toBeNull();
		expect(container.querySelector('[aria-label="Remove bookmark"]')).toBeNull();
	});

	it("private: the bookmark controls render as before", async () => {
		const { container, findByText } = render(DocPage, props("private"));
		expect(await findByText("Body text.")).toBeInTheDocument();
		await waitFor(() => expect(api.checkBookmarks).toHaveBeenCalledWith([DOC.doc_id]));
		expect(container.querySelector(".bookmark-btn")).not.toBeNull();
		expect(container.querySelectorAll('[aria-label="Add bookmark"]').length).toBe(2);
	});
});

describe("FloatingDocControls", () => {
	it("renders no bookmark toggle when canBookmark is false", () => {
		const { container } = render(FloatingDocControls, {
			props: { docId: "src:a.md", bookmarked: false, canBookmark: false },
		});
		expect(container.querySelector('[aria-label="Add bookmark"]')).toBeNull();
		expect(container.querySelector('[aria-label="Reading progress"]')).not.toBeNull();
	});

	it("renders the bookmark toggle by default", () => {
		const { container } = render(FloatingDocControls, { props: { docId: "src:a.md", bookmarked: false } });
		expect(container.querySelector('[aria-label="Add bookmark"]')).not.toBeNull();
	});
});

describe("bookmarks page", () => {
	it("public: says bookmarks are not available and lists none", async () => {
		const { container, getByRole } = render(BookmarksPage, props("public"));
		expect(getByRole("heading", { level: 1, name: "Bookmarks" })).toBeInTheDocument();
		expect(container.querySelector("#not-in-public-demo")).toHaveTextContent(
			"Bookmarks are not available in the public demo.",
		);
		await new Promise((r) => setTimeout(r, 0));
		expect(api.listBookmarks).not.toHaveBeenCalled();
	});

	it("private: loads the bookmarks", async () => {
		render(BookmarksPage, props("private"));
		await waitFor(() => expect(api.listBookmarks).toHaveBeenCalled());
	});
});

describe("status page", () => {
	it("public: says status is not available and never fetches health", async () => {
		const { container } = render(StatusPage, props("public"));
		expect(container.querySelector("#not-in-public-demo")).toHaveTextContent(
			"Server status is not available in the public demo.",
		);
		await new Promise((r) => setTimeout(r, 0));
		expect(api.fetchHealth).not.toHaveBeenCalled();
	});
});

describe("home page", () => {
	it("public: no Status column, no health summary, no health fetch", async () => {
		const { container, findByText } = render(HomePage, props("public"));
		expect(await findByText("Src")).toBeInTheDocument();
		expect(api.fetchHealth).not.toHaveBeenCalled();
		expect(container.querySelector(".col-status")).toBeNull();
		expect(container.querySelector(".home-summary")).toBeNull();
	});

	it("private: the Status column and health summary render as before", async () => {
		const { container } = render(HomePage, props("private"));
		await waitFor(() => expect(container.querySelector(".home-summary")).not.toBeNull());
		expect(container.querySelectorAll(".col-status").length).toBeGreaterThan(0);
	});
});
