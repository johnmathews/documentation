import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render } from "@testing-library/svelte";
import "@testing-library/jest-dom/vitest";
import SearchPanel from "./SearchPanel.svelte";

beforeEach(() => {
	localStorage.clear();
	global.fetch = vi.fn().mockResolvedValue({
		ok: true,
		json: () => Promise.resolve({ sources: [] }),
	} as unknown as Response) as typeof fetch;
});

afterEach(() => {
	vi.restoreAllMocks();
});

describe("SearchPanel exclude-help", () => {
	it("explains the toggle in a native details element", async () => {
		const { container, getByText } = render(SearchPanel);
		const details = container.querySelector("details.exclude-help");
		expect(details).not.toBeNull();
		expect(details).not.toHaveAttribute("open");

		const summary = getByText("What does this exclude?");
		expect(summary.tagName).toBe("SUMMARY");
		await fireEvent.click(summary);
		expect(details).toHaveAttribute("open");
		expect(details).toHaveTextContent("wins over this box");
	});

	it("has no focusable role=img element", () => {
		const { container } = render(SearchPanel);
		expect(container.querySelectorAll('[role="img"][tabindex]')).toHaveLength(0);
	});
});

describe("SearchPanel stale responses", () => {
	type Pending = {
		query: string;
		signal: AbortSignal | undefined;
		resolve: (results: unknown[], headers?: Record<string, string>) => void;
	};

	function hit(title: string): unknown {
		return {
			doc_id: `s:${title}.md`,
			source: "s",
			file_path: `${title}.md`,
			title,
			created_at: null,
			modified_at: null,
			score: 1,
			snippet: `snippet ${title}`,
			type: "docs",
		};
	}

	// Routes /api/search to deferred promises the test resolves by hand.
	function mockSearchFetch(): Pending[] {
		const pending: Pending[] = [];
		global.fetch = vi.fn((url: string, init?: RequestInit) => {
			if (String(url).startsWith("/api/search")) {
				const query = new URL(String(url), "http://x").searchParams.get("q") ?? "";
				return new Promise((resolve) => {
					pending.push({
						query,
						signal: init?.signal ?? undefined,
						resolve: (results, headers = {}) =>
							resolve({
								ok: true,
								headers: new Headers(headers),
								json: () => Promise.resolve(results),
							} as unknown as Response),
					});
				});
			}
			return Promise.resolve({
				ok: true,
				json: () => Promise.resolve({ sources: [] }),
			} as unknown as Response);
		}) as unknown as typeof fetch;
		return pending;
	}

	async function typeQuery(input: HTMLElement, value: string): Promise<void> {
		await fireEvent.input(input, { target: { value } });
		await vi.advanceTimersByTimeAsync(300);
	}

	beforeEach(() => {
		vi.useFakeTimers();
	});

	afterEach(() => {
		vi.useRealTimers();
	});

	it("shows the latest query's results when responses arrive out of order", async () => {
		const pending = mockSearchFetch();
		const { getByLabelText, queryByText, getAllByText } = render(SearchPanel);
		const input = getByLabelText("Search documentation");

		await typeQuery(input, "first");
		await typeQuery(input, "second");
		expect(pending.map((p) => p.query)).toEqual(["first", "second"]);

		pending[1].resolve([hit("second-hit")]);
		await vi.advanceTimersByTimeAsync(0);
		pending[0].resolve([hit("first-hit")]);
		await vi.advanceTimersByTimeAsync(0);

		expect(getAllByText("second-hit.md").length).toBeGreaterThan(0);
		expect(queryByText("first-hit.md")).toBeNull();
	});

	it("keeps 'Searching...' until the latest request finishes", async () => {
		const pending = mockSearchFetch();
		const { getByLabelText, getByText } = render(SearchPanel);
		const input = getByLabelText("Search documentation");

		await typeQuery(input, "first");
		await typeQuery(input, "second");
		pending[0].resolve([hit("first-hit")]);
		await vi.advanceTimersByTimeAsync(0);

		expect(getByText("Searching...")).toBeInTheDocument();
	});

	it("drops an older response that lands while a newer query waits on the debounce", async () => {
		const pending = mockSearchFetch();
		const { getByLabelText, queryByText, getByText } = render(SearchPanel);
		const input = getByLabelText("Search documentation");

		await typeQuery(input, "first");
		// Typed again; the debounce has not fired yet, so "second" is not sent.
		await fireEvent.input(input, { target: { value: "second" } });
		pending[0].resolve([hit("first-hit")]);
		await vi.advanceTimersByTimeAsync(0);

		expect(queryByText("first-hit.md")).toBeNull();
		expect(getByText("Searching...")).toBeInTheDocument();
	});

	it("does not bring results back when a late response lands after the box is cleared", async () => {
		const pending = mockSearchFetch();
		const { getByLabelText, queryByText } = render(SearchPanel);
		const input = getByLabelText("Search documentation");

		await typeQuery(input, "first");
		expect(pending).toHaveLength(1);
		await fireEvent.input(input, { target: { value: "" } });

		pending[0].resolve([hit("late-hit")]);
		await vi.advanceTimersByTimeAsync(0);

		expect(queryByText("late-hit.md")).toBeNull();
		expect(queryByText("Searching...")).toBeNull();
		expect(queryByText("No results found")).toBeNull();
	});

	it("aborts the search in flight when a newer query supersedes it", async () => {
		const pending = mockSearchFetch();
		const { getByLabelText } = render(SearchPanel);
		const input = getByLabelText("Search documentation");

		await typeQuery(input, "first");
		expect(pending[0].signal?.aborted).toBe(false);
		// A keystroke supersedes it at once, before the debounce sends "second".
		await fireEvent.input(input, { target: { value: "second" } });
		expect(pending[0].signal?.aborted).toBe(true);

		await vi.advanceTimersByTimeAsync(300);
		expect(pending.map((p) => p.query)).toEqual(["first", "second"]);
		expect(pending[1].signal?.aborted).toBe(false);
	});

	it("aborts the search in flight when the box is cleared", async () => {
		const pending = mockSearchFetch();
		const { getByLabelText } = render(SearchPanel);
		const input = getByLabelText("Search documentation");

		await typeQuery(input, "first");
		await fireEvent.input(input, { target: { value: "" } });
		expect(pending[0].signal?.aborted).toBe(true);
	});

	const DEGRADED = { "X-Search-Degraded": "dense" };
	const noticeIn = (container: HTMLElement) => container.querySelector("#search-degraded-notice");

	it("shows a notice when the search ran degraded, and hides it on a healthy one", async () => {
		const pending = mockSearchFetch();
		const { container, getByLabelText } = render(SearchPanel);
		const input = getByLabelText("Search documentation");

		await typeQuery(input, "first");
		pending[0].resolve([hit("first-hit")], DEGRADED);
		await vi.advanceTimersByTimeAsync(0);

		const notice = noticeIn(container);
		expect(notice).not.toBeNull();
		expect(notice?.closest('[role="status"]')).not.toBeNull();
		expect(notice).toHaveTextContent("Some relevant documents may be missing");
		expect(notice?.textContent).not.toMatch(/dense|rerank|embed/);

		await typeQuery(input, "second");
		pending[1].resolve([hit("second-hit")]);
		await vi.advanceTimersByTimeAsync(0);

		expect(noticeIn(container)).toBeNull();
	});

	it("hides the notice when the box is cleared", async () => {
		const pending = mockSearchFetch();
		const { container, getByLabelText } = render(SearchPanel);
		const input = getByLabelText("Search documentation");

		await typeQuery(input, "first");
		pending[0].resolve([hit("first-hit")], DEGRADED);
		await vi.advanceTimersByTimeAsync(0);
		expect(noticeIn(container)).not.toBeNull();

		await fireEvent.input(input, { target: { value: "" } });
		expect(noticeIn(container)).toBeNull();
	});

	it("does not show the notice for a stale degraded response", async () => {
		const pending = mockSearchFetch();
		const { container, getByLabelText, getAllByText } = render(SearchPanel);
		const input = getByLabelText("Search documentation");

		await typeQuery(input, "first");
		await typeQuery(input, "second");
		pending[1].resolve([hit("second-hit")]);
		await vi.advanceTimersByTimeAsync(0);
		pending[0].resolve([hit("first-hit")], DEGRADED);
		await vi.advanceTimersByTimeAsync(0);

		expect(getAllByText("second-hit.md").length).toBeGreaterThan(0);
		expect(noticeIn(container)).toBeNull();
	});

	it("does not hide the notice for a stale healthy response", async () => {
		const pending = mockSearchFetch();
		const { container, getByLabelText } = render(SearchPanel);
		const input = getByLabelText("Search documentation");

		await typeQuery(input, "first");
		await typeQuery(input, "second");
		pending[1].resolve([hit("second-hit")], DEGRADED);
		await vi.advanceTimersByTimeAsync(0);
		pending[0].resolve([hit("first-hit")]);
		await vi.advanceTimersByTimeAsync(0);

		expect(noticeIn(container)).not.toBeNull();
	});
});
