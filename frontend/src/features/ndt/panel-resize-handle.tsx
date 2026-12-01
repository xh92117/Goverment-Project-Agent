"use client";

import { useRef } from "react";

import styles from "./agentic.module.css";

export function PanelResizeHandle({ side, width, onResize }: {
  side: "left" | "right";
  width: number;
  onResize: (width: number) => void;
}) {
  const drag = useRef<{ x: number; width: number } | null>(null);
  const min = side === "left" ? 200 : 280;
  const max = side === "left" ? 420 : 600;
  const direction = side === "left" ? 1 : -1;
  function resize(value: number, element: HTMLElement) {
    const workbench = side === "right" ? element.closest(`.${styles.workbench}`) : null;
    const container = workbench ?? element.parentElement?.parentElement;
    const available = container?.clientWidth ?? Infinity;
    const limit = Math.max(min, Math.min(max, available - (side === "left" ? 640 : 320)));
    onResize(Math.round(Math.max(min, Math.min(limit, value))));
  }
  return <div
    className={styles.resizeHandle}
    data-side={side}
    role="separator"
    tabIndex={0}
    aria-label={side === "left" ? "调整导航栏宽度" : "调整产物面板宽度"}
    aria-orientation="vertical"
    aria-valuemin={min}
    aria-valuemax={max}
    aria-valuenow={width}
    onPointerDown={(event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      drag.current = { x: event.clientX, width: event.currentTarget.parentElement?.getBoundingClientRect().width ?? width };
      event.currentTarget.setPointerCapture(event.pointerId);
    }}
    onPointerMove={(event) => {
      if (drag.current) resize(drag.current.width + direction * (event.clientX - drag.current.x), event.currentTarget);
    }}
    onPointerUp={(event) => {
      drag.current = null;
      if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
    }}
    onLostPointerCapture={() => { drag.current = null; }}
    onPointerCancel={() => { drag.current = null; }}
    onKeyDown={(event) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      resize(width + direction * (event.key === "ArrowRight" ? 16 : -16), event.currentTarget);
    }}
  />;
}
