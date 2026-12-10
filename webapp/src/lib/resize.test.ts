import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
	KEY_STEP,
	KEY_STEP_LARGE,
	MAX_PANEL_WIDTH,
	MIN_PANEL_WIDTH,
	clampWidth,
	splitter,
	storedWidth,
	widthForDrag,
	widthForKey,
} from "$lib/resize";

describe("clampWidth", () => {
	it("keeps a width inside the panel bounds", () => {
		expect(clampWidth(100)).toBe(MIN_PANEL_WIDTH);
		expect(clampWidth(5000)).toBe(MAX_PANEL_WIDTH);
		expect(clampWidth(400.6)).toBe(401);
	});
});

describe("storedWidth", () => {
	it("clamps a saved width and falls back when there is none or it is junk", () => {
		expect(storedWidth("420", 320)).toBe(420);
		expect(storedWidth("9999", 320)).toBe(MAX_PANEL_WIDTH);
		expect(storedWidth(null, 320)).toBe(320);
		expect(storedWidth("wide", 320)).toBe(320);
	});
});

describe("widthForDrag", () => {
	it("widens when dragged right and narrows when dragged left, within bounds", () => {
		expect(widthForDrag(320, 100, 180)).toBe(400);
		expect(widthForDrag(320, 100, 40)).toBe(260);
		expect(widthForDrag(320, 100, -500)).toBe(MIN_PANEL_WIDTH);
	});
});

describe("widthForKey", () => {
	it("steps with the arrow keys, further with Shift", () => {
		expect(widthForKey("ArrowRight", 320)).toBe(320 + KEY_STEP);
		expect(widthForKey("ArrowUp", 320)).toBe(320 + KEY_STEP);
		expect(widthForKey("ArrowLeft", 320)).toBe(320 - KEY_STEP);
		expect(widthForKey("ArrowDown", 320)).toBe(320 - KEY_STEP);
		expect(widthForKey("ArrowRight", 320, true)).toBe(320 + KEY_STEP_LARGE);
	});

	it("jumps to the bounds with Home and End, and clamps steps", () => {
		expect(widthForKey("Home", 500)).toBe(MIN_PANEL_WIDTH);
		expect(widthForKey("End", 500)).toBe(MAX_PANEL_WIDTH);
		expect(widthForKey("ArrowLeft", MIN_PANEL_WIDTH)).toBe(MIN_PANEL_WIDTH);
	});

	it("ignores keys that do not resize", () => {
		expect(widthForKey("Enter", 320)).toBeNull();
		expect(widthForKey("a", 320)).toBeNull();
	});
});

describe("splitter action on a handle element", () => {
	let handle: HTMLDivElement;
	let width: number;
	let action: ReturnType<typeof splitter>;
	const onDragStart = vi.fn();
	const onCommit = vi.fn();

	function key(k: string, shiftKey = false, mods: KeyboardEventInit = {}): KeyboardEvent {
		const e = new KeyboardEvent("keydown", { key: k, shiftKey, bubbles: true, cancelable: true, ...mods });
		handle.dispatchEvent(e);
		return e;
	}

	function pointer(type: string, clientX: number, init: PointerEventInit = {}) {
		handle.dispatchEvent(
			new PointerEvent(type, { clientX, pointerId: 1, button: 0, bubbles: true, cancelable: true, ...init }),
		);
	}

	beforeEach(() => {
		handle = document.createElement("div");
		handle.setAttribute("role", "separator");
		document.body.appendChild(handle);
		width = 320;
		onDragStart.mockClear();
		onCommit.mockClear();
		action = splitter(handle, {
			getWidth: () => width,
			setWidth: (w) => (width = w),
			onDragStart,
			onCommit,
		});
	});

	afterEach(() => {
		action.destroy();
		handle.remove();
	});

	it("puts the handle in the tab order", () => {
		expect(handle.tabIndex).toBe(0);
	});

	it("responds to the arrow keys and commits each step", () => {
		const right = key("ArrowRight");
		expect(width).toBe(320 + KEY_STEP);
		expect(right.defaultPrevented).toBe(true);
		expect(onCommit).toHaveBeenLastCalledWith(320 + KEY_STEP);

		key("ArrowLeft");
		key("ArrowLeft");
		expect(width).toBe(320 - KEY_STEP);

		key("ArrowRight", true);
		expect(width).toBe(320 - KEY_STEP + KEY_STEP_LARGE);
	});

	it("responds to Home and End", () => {
		key("End");
		expect(width).toBe(MAX_PANEL_WIDTH);
		key("Home");
		expect(width).toBe(MIN_PANEL_WIDTH);
	});

	it("leaves other keys alone", () => {
		const tab = key("Tab");
		expect(tab.defaultPrevented).toBe(false);
		expect(width).toBe(320);
		expect(onCommit).not.toHaveBeenCalled();
	});

	it("resizes with a pointer drag and commits on release", () => {
		pointer("pointerdown", 100);
		expect(onDragStart).toHaveBeenCalledOnce();
		expect(document.activeElement).toBe(handle);
		pointer("pointermove", 160);
		expect(width).toBe(380);
		expect(onCommit).not.toHaveBeenCalled();
		pointer("pointerup", 160);
		expect(onCommit).toHaveBeenCalledWith(380);
		pointer("pointermove", 400);
		expect(width).toBe(380);
	});

	it("ignores a secondary-button press and moves from another pointer", () => {
		pointer("pointerdown", 100, { button: 2 });
		pointer("pointermove", 300);
		expect(width).toBe(320);
		pointer("pointerdown", 100);
		pointer("pointermove", 300, { pointerId: 2 });
		expect(width).toBe(320);
	});

	it("leaves browser shortcuts with Alt, Ctrl or Meta alone", () => {
		for (const mods of [{ altKey: true }, { ctrlKey: true }, { metaKey: true }]) {
			const e = key("ArrowLeft", false, mods);
			expect(e.defaultPrevented).toBe(false);
		}
		expect(width).toBe(320);
		expect(onCommit).not.toHaveBeenCalled();
	});

	it("ends a drag cleanly when destroyed mid-drag", () => {
		pointer("pointerdown", 100);
		pointer("pointermove", 140);
		action.destroy();
		expect(onCommit).toHaveBeenCalledWith(360);
	});

	it("stops listening once destroyed", () => {
		action.destroy();
		key("ArrowRight");
		expect(width).toBe(320);
	});
});
