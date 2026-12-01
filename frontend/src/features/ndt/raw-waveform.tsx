"use client";

import { useQueries, type UseQueryResult } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import { getRawPreview, type Dataset, type RawDatasetPreview } from "./datasets-api";
import {
  MIN_ZOOM_SAMPLES,
  frameSampleUpdater,
  panSampleWindow,
  waveformDisplayPoints,
  waveformPath,
  waveformScale,
  zoomSampleWindow,
  type SampleWindow,
  type WaveformPoint,
} from "./raw-waveform-geometry";
import { ndtKey } from "./workbench-api";

import styles from "./software-workbench.module.css";

const EMPTY_POINTS: WaveformPoint[] = [];

function combinePreviews(results: UseQueryResult<RawDatasetPreview>[]) {
  const previews = results.map(({ data, isPending, error, refetch }) => ({
    points: data?.points ?? EMPTY_POINTS,
    isPending,
    error,
    refetch,
  }));
  // useQueries structurally shares pointSets across unrelated result changes.
  return { previews, pointSets: previews.map((preview) => preview.points) };
}

function WaveformSeries({ path, width }: { path: string; width: number }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const redraw = useRef<(() => void) | null>(null);
  useEffect(() => {
    const element = canvas.current;
    const context = element?.getContext("2d");
    if (!context || !element) return;
    const series = new Path2D(path);
    const draw = () => {
      const density = window.devicePixelRatio || 1;
      const pixelWidth = Math.round(width * density);
      const pixelHeight = Math.round(264 * density);
      if (element.width !== pixelWidth) element.width = pixelWidth;
      if (element.height !== pixelHeight) element.height = pixelHeight;
      context.setTransform(density, 0, 0, density, 0, 0);
      context.clearRect(0, 0, pixelWidth / density, pixelHeight / density);
      context.strokeStyle = getComputedStyle(element).getPropertyValue("--waveform-line").trim();
      context.lineWidth = 1.25;
      context.stroke(series);
    };
    redraw.current = draw;
    draw();
  }, [path, width]);
  useEffect(() => {
    const observer = new MutationObserver(() => redraw.current?.());
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    return () => observer.disconnect();
  }, []);
  return <canvas ref={canvas} className={styles.waveformSeries} aria-hidden="true" />;
}

export function RawWaveform({
  owner,
  project,
  dataset,
}: {
  owner: string;
  project: string;
  dataset: Dataset;
}) {
  const total = dataset.software_metadata?.points_per_record ?? 8192;
  const [record, setRecord] = useState(0);
  const [sample, setSample] = useState(0);
  const container = useRef<HTMLElement>(null);
  const drag = useRef<{ pointerId: number; clientX: number; window: SampleWindow } | null>(null);
  const [width, setWidth] = useState(800);
  const [sampleWindow, setSampleWindow] = useState<SampleWindow>([0, total]);
  const plotWidth = Math.max(1, width - 100);
  const [start, end] = sampleWindow;
  const span = end - start;
  useEffect(() => {
    const element = container.current;
    if (!element) return;
    const observer = new ResizeObserver(([entry]) => {
      if (entry && entry.contentRect.width > 0)
        setWidth(entry.contentRect.width);
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    const element = container.current;
    if (!element) return;
    const onWheel = (event: WheelEvent) => {
      if (event.ctrlKey || !event.deltaY || !(event.target instanceof Element)) return;
      const plot = event.target.closest("[data-channel]")?.querySelector("svg[data-waveform-plot]");
      if (!plot) return;
      const bounds = plot.getBoundingClientRect();
      if (!bounds.width) return;
      const fraction = (((event.clientX - bounds.left) / bounds.width) * width - 74) / plotWidth;
      // Keep the wheel in the chart at both zoom limits, including its axis margins.
      event.preventDefault();
      const anchor = Math.min(1, Math.max(0, fraction));
      setSampleWindow((previous) => zoomSampleWindow(previous, total, anchor, event.deltaY < 0));
    };
    element.addEventListener("wheel", onWheel, { passive: false });
    return () => element.removeEventListener("wheel", onWheel);
  }, [plotWidth, total, width]);
  const channels = dataset.software_metadata?.channels ?? 0;
  const { previews, pointSets } = useQueries({
    queries: Array.from({ length: channels }, (_, channel) => ({
      queryKey: [
        ...ndtKey(owner, project),
        "raw-preview",
        dataset.dataset_id,
        dataset.version,
        record,
        channel,
      ],
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        getRawPreview(project, dataset, record, channel, signal),
      gcTime: 0,
      retry: false,
    })),
    combine: combinePreviews,
  });
  const { min, max } = useMemo(() => waveformScale(pointSets), [pointSets]);
  const paths = useMemo(
    () => pointSets.map((points) => waveformPath(waveformDisplayPoints(points.slice(start, end), plotWidth), width, span, min, max, start)),
    [pointSets, plotWidth, width, span, min, max, start, end],
  );
  const pointerSample = useMemo(() => frameSampleUpdater(setSample), [setSample]);
  useLayoutEffect(() => () => pointerSample.cancel(), [
    pointerSample,
    owner,
    project,
    dataset.dataset_id,
    dataset.version,
    record,
    channels,
    total,
    sampleWindow,
  ]);
  const x = (index: number) => 74 + ((index - start) / Math.max(1, span - 1)) * plotWidth;
  const y = (value: number) => 224 - ((value - min) / (max - min)) * 196;
  const format = (value: number) =>
    value !== 0 && (Math.abs(value) < 0.001 || Math.abs(value) >= 10000)
      ? value.toExponential(2)
      : Number(value.toPrecision(4)).toString();
  const hasWaveform = pointSets.some((points) => points.length > 0);
  const zoomAtCenter = (zoomIn: boolean) => setSampleWindow((previous) => zoomSampleWindow(previous, total, 0.5, zoomIn));
  const resetZoom = () => setSampleWindow([0, total]);

  return (
    <section ref={container} className={styles.waveform} aria-label="原始波形">
      <div className={styles.toolbar}>
        <h3>原始波形</h3>
        <div className={styles.waveformZoom} role="group" aria-label="波形缩放">
          <button type="button" disabled={!hasWaveform || span === total} onClick={() => zoomAtCenter(false)}>缩小</button>
          <button type="button" disabled={!hasWaveform || span <= MIN_ZOOM_SAMPLES} onClick={() => zoomAtCenter(true)}>放大</button>
          <button type="button" disabled={!hasWaveform || span === total} onClick={resetZoom}>重置缩放</button>
        </div>
      </div>
      <div className={styles.waveformControls}>
        <div className={styles.recordControls}>
          <label>
            记录
            <select
              aria-label="记录"
              value={record}
              onChange={(event) => {
                pointerSample.cancel();
                const full: SampleWindow = [0, total];
                setSampleWindow(full);
                setSample(0);
                setRecord(Number(event.target.value));
              }}
            >
              {Array.from(
                { length: dataset.software_metadata?.records ?? 0 },
                (_, i) => (
                  <option key={i} value={i}>
                    第 {i + 1} 条
                  </option>
                ),
              )}
            </select>
          </label>
        </div>
      </div>
      {previews.map((preview, channel) => {
        const points = preview.points;
        const inspected = points[Math.min(end - 1, Math.max(start, sample))];
        return (
          <div
            className={styles.channelWaveform}
            key={channel}
            data-channel={channel}
            role="group"
            aria-label={`通道 ${channel + 1}`}
          >
            <div className={styles.toolbar}>
              <h4>通道 {channel + 1}</h4>
              {inspected && (
                <output className={styles.sampleValue}>
                  采样点 {inspected.sample} · 原始幅值 {format(inspected.value)}
                </output>
              )}
            </div>
            {preview.isPending && (
              <p role="status">正在读取通道 {channel + 1}…</p>
            )}
            {preview.error && (
              <p role="alert">
                通道 {channel + 1} 读取失败：{String(preview.error)}{" "}
                <button type="button" onClick={() => void preview.refetch()}>
                  重试
                </button>
              </p>
            )}
            {points.length > 0 && (
              <div className={styles.waveformFrame}>
              <WaveformSeries path={paths[channel] ?? ""} width={width} />
              <svg
                className={styles.waveformPlot}
                viewBox={`0 0 ${width} 264`}
                role="img"
                data-waveform-plot
                tabIndex={0}
                aria-label={`${dataset.filename} 第 ${record + 1} 条记录，通道 ${channel + 1} 原始波形`}
                onKeyDown={(event) => {
                  if (!["+", "=", "-", "0"].includes(event.key)) return;
                  event.preventDefault();
                  if (event.key === "0") resetZoom();
                  else zoomAtCenter(event.key !== "-");
                }}
                onPointerDown={(event) => {
                  if (!event.isPrimary || event.button !== 0 || span === total) return;
                  pointerSample.cancel();
                  event.currentTarget.setPointerCapture(event.pointerId);
                  drag.current = { pointerId: event.pointerId, clientX: event.clientX, window: sampleWindow };
                }}
                onLostPointerCapture={(event) => {
                  if (drag.current?.pointerId === event.pointerId) drag.current = null;
                }}
                onPointerMove={(event) => {
                  const bounds = event.currentTarget.getBoundingClientRect();
                  if (!bounds.width) return;
                  if (drag.current?.pointerId === event.pointerId) {
                    const { clientX, window: initial } = drag.current;
                    const offset = ((clientX - event.clientX) * width / bounds.width / plotWidth) * (initial[1] - initial[0]);
                    const next = panSampleWindow(initial, total, offset);
                    setSampleWindow((previous) => previous[0] === next[0] && previous[1] === next[1] ? previous : next);
                    return;
                  }
                  pointerSample.queue(
                    Math.max(
                      start,
                      Math.min(
                        start + span - 1,
                        Math.round(
                          start + ((((event.clientX - bounds.left) / bounds.width) *
                            width -
                            74) /
                            plotWidth) *
                            (span - 1),
                        ),
                      ),
                    ),
                  );
                }}
              >
                <text x="8" y="18">
                  原始幅值
                </text>
                {[0, 0.5, 1].map((fraction) => {
                  const value = min + (max - min) * fraction;
                  return (
                    <g key={fraction}>
                      <line
                        x1="74"
                        x2={width - 26}
                        y1={y(value)}
                        y2={y(value)}
                        className={styles.plotGrid}
                      />
                      <text x="66" y={y(value) + 4} textAnchor="end">
                        {format(value)}
                      </text>
                    </g>
                  );
                })}
                {[start, start + Math.floor((span - 1) / 2), start + span - 1].map((index) => (
                  <text key={index} x={x(index)} y="246" textAnchor="middle">
                    {index}
                  </text>
                ))}
                <text x={width - 26} y="261" textAnchor="end">
                  采样点
                </text>
                {inspected && (
                  <>
                    <line
                      x1={x(inspected.sample)}
                      x2={x(inspected.sample)}
                      y1="28"
                      y2="224"
                      className={styles.plotCursor}
                    />
                    <line x1="74" x2={width - 26} y1={y(inspected.value)} y2={y(inspected.value)} className={styles.plotCursor} />
                    <circle
                      cx={x(inspected.sample)}
                      cy={y(inspected.value)}
                      r="4"
                      className={styles.plotPoint}
                    />
                  </>
                )}
              </svg>
              </div>
            )}
          </div>
        );
      })}
      <p className={styles.muted}>
        {total} 点 / 通道 · 采样时间与幅值单位待确认
      </p>
    </section>
  );
}
