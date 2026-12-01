/** Keep streaming content in view until the reader takes control of the scroll. */
export function bindStreamFollow(viewport: HTMLElement, content: HTMLElement) {
  let following = true;
  let pointerDown = false;
  let pointerMoved = false;
  let previousTop = viewport.scrollTop;
  let frame: number | null = null;
  const document = viewport.ownerDocument;
  const atBottom = () => viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop <= 2;

  function follow() {
    if (!following || pointerDown || frame !== null) return;
    frame = requestAnimationFrame(() => {
      frame = null;
      if (!following || pointerDown) return;
      viewport.scrollTop = viewport.scrollHeight;
      previousTop = viewport.scrollTop;
    });
  }
  function pause() {
    following = false;
    if (frame !== null) cancelAnimationFrame(frame);
    frame = null;
  }
  function wheel(event: WheelEvent) {
    if (!event.deltaY) return;
    pause();
    if (event.deltaY > 0 && atBottom() && !pointerDown) {
      following = true;
      follow();
    }
  }
  function startPointer() {
    pointerDown = true;
    pointerMoved = false;
    pause();
  }
  function scroll() {
    const top = viewport.scrollTop;
    if (Math.abs(top - previousTop) < 0.5) return;
    previousTop = top;
    if (pointerDown) {
      pointerMoved = true;
      return;
    }
    // Layout and our own scroll writes also emit scroll events. Only explicit
    // reader input pauses following; a delayed event must not cancel it.
    if (atBottom()) {
      following = true;
      follow();
    }
  }
  function endPointer() {
    if (!pointerDown) return;
    pointerDown = false;
    const selection = document.getSelection();
    const selecting = selection && !selection.isCollapsed && content.contains(selection.anchorNode);
    if (pointerMoved && atBottom() && !selecting) {
      following = true;
      follow();
    }
  }
  function keydown(event: KeyboardEvent) {
    if (["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "].includes(event.key)) pause();
    if (event.key === "End" && !event.shiftKey) {
      following = true;
      follow();
    }
  }

  const observer = new ResizeObserver(follow);
  observer.observe(viewport);
  observer.observe(content);
  viewport.addEventListener("wheel", wheel, { passive: true });
  viewport.addEventListener("pointerdown", startPointer);
  viewport.addEventListener("scroll", scroll, { passive: true });
  viewport.addEventListener("keydown", keydown);
  document.addEventListener("pointerup", endPointer);
  document.addEventListener("pointercancel", endPointer);
  follow();
  return () => {
    pause();
    observer.disconnect();
    viewport.removeEventListener("wheel", wheel);
    viewport.removeEventListener("pointerdown", startPointer);
    viewport.removeEventListener("scroll", scroll);
    viewport.removeEventListener("keydown", keydown);
    document.removeEventListener("pointerup", endPointer);
    document.removeEventListener("pointercancel", endPointer);
  };
}
