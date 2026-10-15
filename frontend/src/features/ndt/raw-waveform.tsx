"use client";

import { useQueries, type UseQueryResult } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import { getRawPreview, type Dataset, type RawDatasetPreview } from "./datasets-api";
import {
  frameSampleUpdater,
  waveformPath,
  waveformScale,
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

export function RawWaveform({
  owner,
  project,
  dataset,
}: {
  owner: string;
  project: string;
  dataset: Dataset;
}) {
  const [record, setRecord] = useState(0);
  const [sample, setSample] = useState(0);
  const container = useRef<HTMLElement>(null);
  const [width, setWidth] = useState(800);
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
  const total = dataset.software_metadata?.points_per_record ?? 8192;
  const paths = useMemo(
    () => pointSets.map((points) => waveformPath(points, width, total, min, max)),
    [pointSets, width, total, min, max],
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
  ]);
  const plotWidth = Math.max(1, width - 100);
  const x = (index: number) => 74 + (index / Math.max(1, total - 1)) * plotWidth;
  const y = (value: number) => 224 - ((value - min) / (max - min)) * 196;
  const format = (value: number) =>
    value !== 0 && (Math.abs(value) < 0.001 || Math.abs(value) >= 10000)
      ? value.toExponential(2)
      : Number(value.toPrecision(4)).toString();

  return (
    <section ref={container} className={styles.waveform} aria-label="原始波形">
      <div className={styles.toolbar}>
        <h3>原始波形</h3>
        <span className={styles.muted}>
          {dataset.filename} · v{dataset.version} · {channels} 通道
        </span>
      </div>
      <div className={styles.waveformControls}>
        <label>
          记录
          <select
            aria-label="记录"
            value={record}
            onChange={(event) => {
              pointerSample.cancel();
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
        <label className={styles.sampleInspector}>
          查看采样点
          <input
            type="range"
            min={0}
            max={total - 1}
            value={sample}
            onChange={(event) => {
              pointerSample.cancel();
              setSample(Number(event.target.value));
            }}
          />
        </label>
      </div>
      {previews.map((preview, channel) => {
        const points = preview.points;
        const inspected = points.reduce<
          { sample: number; value: number } | undefined
        >(
          (best, point) =>
            !best ||
            Math.abs(point.sample - sample) < Math.abs(best.sample - sample)
              ? point
              : best,
          undefined,
        );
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
              <svg
                className={styles.waveformPlot}
                viewBox={`0 0 ${width} 264`}
                role="img"
                aria-label={`${dataset.filename} 第 ${record + 1} 条记录，通道 ${channel + 1} 原始波形`}
                onPointerMove={(event) => {
                  const bounds = event.currentTarget.getBoundingClientRect();
                  pointerSample.queue(
                    Math.max(
                      0,
                      Math.min(
                        total - 1,
                        Math.round(
                          ((((event.clientX - bounds.left) / bounds.width) *
                            width -
                            74) /
                            plotWidth) *
                            (total - 1),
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
                <path d={paths[channel]} className={styles.plotLine} />
                {[0, Math.floor((total - 1) / 2), total - 1].map((index) => (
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
                    <circle
                      cx={x(inspected.sample)}
                      cy={y(inspected.value)}
                      r="4"
                      className={styles.plotPoint}
                    />
                  </>
                )}
              </svg>
            )}
          </div>
        );
      })}
      <p className={styles.muted}>
        {total} 点 / 通道 · 峰谷保留预览 · 采样时间与幅值单位待确认
      </p>
    </section>
  );
}
