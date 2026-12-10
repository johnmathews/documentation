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
