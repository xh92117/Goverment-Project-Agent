"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";

import { AnalysisExportMenu } from "./analysis-export-menu";
import type { IaeResultData } from "./workbench-api";

import styles from "./software-workbench.module.css";

type Axes = IaeResultData["axes"];

const number = new Intl.NumberFormat("zh-CN", { maximumSignificantDigits: 8, useGrouping: false });
const font = '12px system-ui, "Microsoft YaHei", sans-serif';

export function rulerTicks(start: number, end: number, length: number, labelSpacing: number) {
  if (start === end || length < labelSpacing) {
    return [{ fraction: 0.5, label: start === end ? number.format(start) : undefined }];
  }

  const low = Math.min(start, end);
  const high = Math.max(start, end);
  const requestedStep = (high - low) / Math.floor(length / labelSpacing);
  const magnitude = 10 ** Math.floor(Math.log10(requestedStep));
  const factor = [1, 2, 2.5, 5].find((candidate) => candidate * magnitude >= requestedStep) ?? 10;
  const subdivisions = factor === 2 ? 4 : 5;
  const minorStep = factor * magnitude / subdivisions;
  const first = Math.ceil(low / minorStep - 1e-7);
  const last = Math.floor(high / minorStep + 1e-7);
  return Array.from({ length: Math.max(0, last - first + 1) }, (_, offset) => {
    const index = first + offset;
    const value = index * minorStep;
    return {
      // Keep the SDK orientation when survey mileage runs in descending order.
      fraction: Math.min(1, Math.max(0, (value - start) / (end - start))),
      label: index % subdivisions === 0 ? number.format(value) : undefined,
    };
  });
}

function horizontalLabel(axes: Axes) {
  return axes.x_quantity === "depth" ? "测试深度（m）" : "频率（SDK 单位）";
}

function drawRulers(canvas: HTMLCanvasElement, image: ImageBitmap, axes: Axes, availableWidth: number, density = 1) {
  const context = canvas.getContext("2d");
  if (!context) throw new Error("Canvas unavailable");
  context.font = font;
  const labelWidth = (start: number, end: number) => Math.ceil(Math.max(
    context.measureText(number.format(start)).width,
    context.measureText(number.format(end)).width,
  ));
  const left = labelWidth(axes.y_start, axes.y_end) + 36;
  const xLabelWidth = labelWidth(axes.x_start, axes.x_end);
  const right = Math.max(14, Math.ceil(xLabelWidth / 2) + 4);
  const top = 13;
  const width = Math.max(1, Math.min(image.width, availableWidth - left - right));
  const height = Math.max(1, Math.round(image.height * width / image.width));
  const bottom = top + height;
  const figureWidth = left + width + right;
  const figureHeight = bottom + 51;
  canvas.width = Math.ceil(figureWidth * density);
  canvas.height = Math.ceil(figureHeight * density);
  context.setTransform(density, 0, 0, density, 0, 0);
  context.fillStyle = "#ffffff";
  context.fillRect(0, 0, figureWidth, figureHeight);
  context.drawImage(image, left, top, width, height);
  context.strokeStyle = "#334155";
  context.strokeRect(left - 0.5, top - 0.5, width + 1, height + 1);
  context.fillStyle = "#1e293b";
  context.font = font;

  context.beginPath();
  context.textAlign = "center";
  context.textBaseline = "top";
  for (const { fraction, label } of rulerTicks(axes.x_start, axes.x_end, width, Math.max(36, xLabelWidth + 10))) {
    const x = left + width * fraction;
    context.moveTo(x, bottom);
    context.lineTo(x, bottom + (label === undefined ? 4 : 8));
    if (label !== undefined) context.fillText(label, x, bottom + 11);
  }
  context.fillText(horizontalLabel(axes), left + width / 2, bottom + 33);
  context.textAlign = "right";
  context.textBaseline = "middle";
  for (const { fraction, label } of rulerTicks(axes.y_start, axes.y_end, height, 30)) {
    const y = bottom - height * fraction;
    context.moveTo(left, y);
    context.lineTo(left - (label === undefined ? 4 : 8), y);
    if (label !== undefined) context.fillText(label, left - 11, y);
  }
  context.stroke();
  context.translate(14, top + height / 2);
  context.rotate(-Math.PI / 2);
  context.textAlign = "center";
  context.fillText("测线里程（m）", 0, 0);
}

export function IaeContourRuler({
  axes, previewUrl, imageWidth, filename, children, exportContainer,
}: {
  axes: Axes;
  previewUrl: string;
  imageWidth: number;
  filename: string;
  children: ReactNode;
  exportContainer?: HTMLElement | null;
}) {
  const frame = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const bitmap = useRef<ImageBitmap | null>(null);
  const [status, setStatus] = useState<"loading" | "ready" | "failed">("loading");
  const [downloadFailed, setDownloadFailed] = useState(false);

  useEffect(() => {
    const container = frame.current;
    const target = canvas.current;
    if (!container || !target) return;
    const controller = new AbortController();
    let resize: ResizeObserver | undefined;

    const load = async () => {
      try {
        const response = await fetch(previewUrl, { credentials: "include", signal: controller.signal });
        if (!response.ok) throw new Error("Contour image unavailable");
        const image = await createImageBitmap(await response.blob());
        if (controller.signal.aborted) {
          image.close();
          return;
        }
        bitmap.current = image;
        let lastWidth = 0;
        resize = new ResizeObserver(([entry]) => {
          if (!entry || controller.signal.aborted) return;
          const width = Math.floor(entry.contentRect.width);
          if (width <= 0 || width === lastWidth) return;
          lastWidth = width;
          try {
            drawRulers(target, image, axes, width, window.devicePixelRatio);
            setStatus("ready");
          } catch {
            setStatus("failed");
          }
        });
        resize.observe(container);
      } catch {
        if (!controller.signal.aborted) setStatus("failed");
      }
    };

    void load();
    return () => {
      controller.abort();
      resize?.disconnect();
      bitmap.current?.close();
      bitmap.current = null;
    };
  }, [axes, previewUrl]);

  function download() {
    if (!bitmap.current) return;
    setDownloadFailed(false);
    try {
      const output = document.createElement("canvas");
      drawRulers(output, bitmap.current, axes, Infinity);
      output.toBlob((blob) => {
        if (!blob) {
          setDownloadFailed(true);
          return;
        }
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = filename;
        link.click();
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      }, "image/png");
    } catch {
      setDownloadFailed(true);
    }
  }

  const description = "IAE 冲击回波频谱等值线，" + horizontalLabel(axes) +
    " " + number.format(axes.x_start) + "–" + number.format(axes.x_end) +
    "，测线里程（m）" + number.format(axes.y_start) + "–" + number.format(axes.y_end);
  return (
    <>
      <div ref={frame} className={styles.contourRuler} style={{ maxWidth: imageWidth + 144 }}>
        <canvas ref={canvas} role="img" aria-label={description} hidden={status !== "ready"} />
        {status === "loading" && <p role="status">正在读取图像…</p>}
        {status === "failed" && <p role="alert">图像预览暂不可读取。</p>}
      </div>
      <AnalysisExportMenu container={exportContainer}>
        <button type="button" className={styles.rulerDownload} onClick={download} disabled={status !== "ready"}>
          下载带标尺 PNG
        </button>
        {children}
      </AnalysisExportMenu>
      {downloadFailed && <p role="alert">带标尺 PNG 暂不可下载。</p>}
    </>
  );
}
