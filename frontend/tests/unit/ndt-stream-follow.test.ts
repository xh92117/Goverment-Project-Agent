import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { bindStreamFollow } from "@/features/ndt/stream-follow";

let resize: () => void;
let frames: Map<number, FrameRequestCallback>;
let disconnect: ReturnType<typeof vi.fn>;

function page() {
  let top = 0;
  const document = Object.assign(new EventTarget(), { getSelection: () => null as Selection | null });
  const viewport = Object.assign(new EventTarget(), { scrollHeight: 1000, clientHeight: 200, ownerDocument: document });
  Object.defineProperty(viewport, "scrollTop", {
    get: () => top,
    set: (value: number) => { top = Math.max(0, Math.min(value, viewport.scrollHeight - viewport.clientHeight)); },
  });
  const content = { contains: () => true };
  return { viewport: viewport as unknown as HTMLElement, document, content: content as unknown as HTMLElement };
}
function flush() {
  const pending = [...frames.values()];
  frames.clear();
  pending.forEach((callback) => callback(0));
}
function fire(target: EventTarget, type: string, properties = {}) {
  target.dispatchEvent(Object.assign(new Event(type), properties));
}
function grow(viewport: HTMLElement) {
  Object.defineProperty(viewport, "scrollHeight", { value: viewport.scrollHeight + 100, writable: true });
  resize(); flush();
}

beforeEach(() => {
  frames = new Map();
  let id = 0;
  disconnect = vi.fn();
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => { frames.set(++id, callback); return id; });
  vi.stubGlobal("cancelAnimationFrame", (frame: number) => frames.delete(frame));
  vi.stubGlobal("ResizeObserver", class {
    constructor(callback: () => void) { resize = callback; }
    observe = vi.fn();
    disconnect = disconnect;
  });
});
afterEach(() => vi.unstubAllGlobals());

describe("NDT stream following", () => {
  it("follows initial messages, streamed text and expert layout growth within the chat viewport", () => {
    const { viewport, content } = page();
    const dispose = bindStreamFollow(viewport, content);
    flush(); expect(viewport.scrollTop).toBe(800);
    // A render can move/clamp scrollTop before its ResizeObserver is delivered.
    Object.defineProperty(viewport, "scrollHeight", { value: 1100, writable: true });
    viewport.scrollTop = 750; fire(viewport, "scroll"); resize(); flush();
    expect(viewport.scrollTop).toBe(900);
    grow(viewport); expect(viewport.scrollTop).toBe(1000);
    grow(viewport); expect(viewport.scrollTop).toBe(1100);
    dispose();
  });
  it("cancels a queued follow on wheel input, stays put during output, and resumes at the bottom", () => {
    const { viewport, content } = page();
    const dispose = bindStreamFollow(viewport, content);
    fire(viewport, "wheel", { deltaY: -100 });
    flush(); expect(viewport.scrollTop).toBe(0);
    viewport.scrollTop = 400; fire(viewport, "scroll");
    grow(viewport); expect(viewport.scrollTop).toBe(400);
    viewport.scrollTop = 900; fire(viewport, "scroll");
    flush(); grow(viewport); expect(viewport.scrollTop).toBe(1000);
    dispose();
  });
  it("holds position during pointer selection and resumes after dragging the scrollbar back down", () => {
    const { viewport, document, content } = page();
    const dispose = bindStreamFollow(viewport, content);
    flush(); fire(viewport, "pointerdown");
    grow(viewport); expect(viewport.scrollTop).toBe(800);
    fire(document, "pointerup");
    grow(viewport); expect(viewport.scrollTop).toBe(800);
    fire(viewport, "pointerdown");
    viewport.scrollTop = 1000; fire(viewport, "scroll");
    fire(document, "pointerup"); flush();
    grow(viewport); expect(viewport.scrollTop).toBe(1100);
    dispose();
  });
  it("does not follow a drag that selected text, and End explicitly returns to live output", () => {
    const { viewport, document, content } = page();
    const dispose = bindStreamFollow(viewport, content);
    flush(); fire(viewport, "pointerdown");
    document.getSelection = () => ({ isCollapsed: false, anchorNode: {} }) as Selection;
    viewport.scrollTop = 600; fire(viewport, "scroll");
    viewport.scrollTop = 800; fire(viewport, "scroll"); fire(document, "pointerup");
    grow(viewport); expect(viewport.scrollTop).toBe(800);
    fire(viewport, "keydown", { key: "End", shiftKey: false }); flush();
    expect(viewport.scrollTop).toBe(900);
    dispose();
  });
  it("cleans up observers, pending frames and input handlers when leaving the conversation", () => {
    const { viewport, content } = page();
    const dispose = bindStreamFollow(viewport, content);
    dispose(); flush(); grow(viewport);
    fire(viewport, "keydown", { key: "End" }); flush();
    expect(viewport.scrollTop).toBe(0);
    expect(frames.size).toBe(0);
    expect(disconnect).toHaveBeenCalledOnce();
  });
});
