import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "@testing-library/svelte";
import "@testing-library/jest-dom/vitest";
import { createRawSnippet } from "svelte";

// The layout reads the current path from $app/state and navigates with goto; jsdom has no SvelteKit runtime.
vi.mock("$app/state", () => ({ page: { url: new URL("http://localhost/") } }));
vi.mock("$app/navigation", () => ({ goto: vi.fn() }));

import Layout from "./+layout.svelte";
import type { AccessScope } from "$lib/api";

const children = createRawSnippet(() => ({ render: () => "<p>Page content</p>" }));

function renderLayout(scope: AccessScope | undefined) {
	// LayoutProps also carries params; the layout reads only data.scope.
	const props = { children, data: scope === undefined ? undefined : { scope } } as never;
	return render(Layout, { props });
}

beforeEach(() => {
	// Sidebar and SearchPanel load the source list on mount.
	vi.stubGlobal(
		"fetch",
		vi.fn(async () => Response.json({ sources: [] })),
	);
	// jsdom has no matchMedia; the layout's MediaQuery needs one.
	vi.stubGlobal(
		"matchMedia",
		vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() })),
	);
});

afterEach(() => vi.unstubAllGlobals());

describe("layout in the public scope", () => {
	it("shows the public demo banner as a GOV.UK notification banner", () => {
		const { container } = renderLayout("public");
		const banner = container.querySelector("#public-demo-banner");
		expect(banner).not.toBeNull();
		expect(banner).toHaveClass("govuk-notification-banner");
		expect(banner).toHaveAttribute("role", "region");
		// No "Important" title row (John, 2026-12-11); the region is named by aria-label.
		expect(banner).toHaveAttribute("aria-label", "Public demo notice");
		expect(banner).not.toHaveTextContent("Important");
		expect(banner).toHaveTextContent(
			"This is a public demo. It shows documentation from public GitHub repositories only.",
		);
	});

	it("puts the public demo banner at the very top, above the header (John, 2026-12-11)", () => {
		const { container } = renderLayout("public");
		const layout = container.querySelector(".app-layout");
		expect(layout?.firstElementChild).toHaveAttribute("id", "public-demo-banner");
		const banner = container.querySelector("#public-demo-banner")!;
		const header = container.querySelector(".govuk-header")!;
		expect(banner.compareDocumentPosition(header) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
	});

	it("renders no scan button, no bookmarks link and no server status link", () => {
		const { container } = renderLayout("public");
		expect(container.querySelector("#scan-now-button")).toBeNull();
		expect(container.querySelector('[aria-label="Scan now"]')).toBeNull();
		expect(container.querySelector("#bookmarks-nav-link")).toBeNull();
		expect(container.querySelector('a[href="/bookmarks"]')).toBeNull();
		expect(container.querySelector('a[href="/status"]')).toBeNull();
		expect(container).toHaveTextContent("Page content");
	});

	it("fails closed: no scope at all is treated as public", () => {
		const { container } = renderLayout(undefined);
		expect(container.querySelector("#public-demo-banner")).not.toBeNull();
		expect(container.querySelector("#scan-now-button")).toBeNull();
	});
});

describe("layout in the private scope", () => {
	it("shows no banner and keeps scan, bookmarks and status", () => {
		const { container } = renderLayout("private");
		expect(container.querySelector("#public-demo-banner")).toBeNull();
		expect(container.querySelector("#scan-now-button")).not.toBeNull();
		expect(container.querySelector("#bookmarks-nav-link")).not.toBeNull();
		expect(container.querySelector("#server-status-link")).not.toBeNull();
	});
});
