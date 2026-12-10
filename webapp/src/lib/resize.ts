// Resizable side panels, following the WAI-ARIA window-splitter pattern:
// https://www.w3.org/WAI/ARIA/apg/patterns/windowsplitter/
//
// The width maths are pure functions. `splitter` is a Svelte action that
// wires them to a handle element for pointer drags and the keyboard, and
// makes it focusable. The ARIA markup (role="separator", aria-value*) stays
// in the component, so the state is visible where it renders.

export const MIN_PANEL_WIDTH = 250;
export const MAX_PANEL_WIDTH = 800;
/** Arrow-key step, in px. */
export const KEY_STEP = 16;
/** Arrow-key step with Shift held, in px. */
export const KEY_STEP_LARGE = 64;

export function clampWidth(width: number, min = MIN_PANEL_WIDTH, max = MAX_PANEL_WIDTH): number {
	return Math.max(min, Math.min(max, Math.round(width)));
}

/** A width read back from localStorage, clamped; `fallback` when absent or unreadable. */
export function storedWidth(saved: string | null, fallback: number): number {
	const parsed = saved === null ? NaN : parseInt(saved, 10);
	return clampWidth(Number.isFinite(parsed) ? parsed : fallback);
}

/** The width a drag from `startX` to `clientX` gives a panel that started at `startWidth`.
 * Both panels are anchored on the left, so dragging right widens them. */
export function widthForDrag(startWidth: number, startX: number, clientX: number): number {
	return clampWidth(startWidth + (clientX - startX));
}

/** The width a key press gives, or null when the key does not resize.
 * Left/Right (and Down/Up) step by KEY_STEP, or KEY_STEP_LARGE with Shift;
 * Home and End jump to the minimum and maximum. */
export function widthForKey(key: string, current: number, shift = false): number | null {
	const step = shift ? KEY_STEP_LARGE : KEY_STEP;
	switch (key) {
		case "ArrowLeft":
		case "ArrowDown":
			return clampWidth(current - step);
		case "ArrowRight":
		case "ArrowUp":
			return clampWidth(current + step);
		case "Home":
			return MIN_PANEL_WIDTH;
		case "End":
			return MAX_PANEL_WIDTH;
		default:
			return null;
	}
}

export interface SplitterOptions {
	getWidth: () => number;
	setWidth: (width: number) => void;
	/** A pointer drag started. */
	onDragStart?: () => void;
	/** A resize finished (drag released or key handled), with the final width. Persist here. */
	onCommit?: (width: number) => void;
}

/** Svelte action: makes `node` a focusable, pointer- and keyboard-operable splitter. */
export function splitter(node: HTMLElement, options: SplitterOptions) {
	let opts = options;
	// A splitter must be in the tab order. The tabindex is set here, not in
	// the markup, because Svelte's a11y check counts every `separator` as
	// non-interactive and warns on a focusable one; the APG window splitter
	// is the focusable case that check cannot tell apart.
	if (node.tabIndex < 0) node.tabIndex = 0;
	let drag: { pointerId: number; startX: number; startWidth: number } | null = null;

	function onPointerDown(e: PointerEvent) {
		if (e.button !== 0) return;
		e.preventDefault();
		drag = { pointerId: e.pointerId, startX: e.clientX, startWidth: opts.getWidth() };
		node.setPointerCapture?.(e.pointerId);
		node.focus();
		opts.onDragStart?.();
	}

	function onPointerMove(e: PointerEvent) {
		if (!drag || e.pointerId !== drag.pointerId) return;
		opts.setWidth(widthForDrag(drag.startWidth, drag.startX, e.clientX));
	}

	function onPointerEnd(e: PointerEvent) {
		if (!drag || e.pointerId !== drag.pointerId) return;
		drag = null;
		if (node.hasPointerCapture?.(e.pointerId)) node.releasePointerCapture(e.pointerId);
		opts.onCommit?.(opts.getWidth());
	}

	function onKeyDown(e: KeyboardEvent) {
		// Leave browser and OS shortcuts alone (Alt+Left and Cmd+Left are Back).
		if (e.altKey || e.ctrlKey || e.metaKey) return;
		const next = widthForKey(e.key, opts.getWidth(), e.shiftKey);
		if (next === null) return;
		e.preventDefault();
		opts.setWidth(next);
		opts.onCommit?.(next);
	}

	node.addEventListener("pointerdown", onPointerDown);
	node.addEventListener("pointermove", onPointerMove);
	node.addEventListener("pointerup", onPointerEnd);
	node.addEventListener("pointercancel", onPointerEnd);
	node.addEventListener("keydown", onKeyDown);

	return {
		update(next: SplitterOptions) {
			opts = next;
		},
		destroy() {
			// Removed mid-drag (e.g. the viewport turned mobile): end the drag, so the
			// owner's "resizing" state clears and the width is kept.
			if (drag) {
				drag = null;
				opts.onCommit?.(opts.getWidth());
			}
			node.removeEventListener("pointerdown", onPointerDown);
			node.removeEventListener("pointermove", onPointerMove);
			node.removeEventListener("pointerup", onPointerEnd);
			node.removeEventListener("pointercancel", onPointerEnd);
			node.removeEventListener("keydown", onKeyDown);
		},
	};
}
