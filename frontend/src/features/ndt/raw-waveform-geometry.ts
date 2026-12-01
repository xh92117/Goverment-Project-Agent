export type WaveformPoint = { sample: number; value: number };
export type SampleWindow = readonly [number, number];
export const MIN_ZOOM_SAMPLES = 16;

export function zoomSampleWindow(
  current: SampleWindow, total: number, fraction: number, zoomIn: boolean,
): SampleWindow {
  const span = current[1] - current[0];
  const nextSpan = Math.min(total, Math.max(MIN_ZOOM_SAMPLES, Math.round(span * (zoomIn ? 0.75 : 1 / 0.75))));
  if (nextSpan === span) return current;
  const start = Math.min(total - nextSpan, Math.max(0, Math.round(current[0] + fraction * (span - nextSpan))));
  return [start, start + nextSpan];
}

export function panSampleWindow(current: SampleWindow, total: number, offset: number): SampleWindow {
  const span = current[1] - current[0];
  const start = Math.min(total - span, Math.max(0, current[0] + Math.round(offset)));
  return start === current[0] ? current : [start, start + span];
}

// Match the server's preview policy: keep both extrema so a brief impact remains visible.
export function waveformDisplayPoints(points: WaveformPoint[], columns: number) {
  const buckets = Math.max(1, Math.floor(columns));
  if (points.length <= 2 * buckets + 2) return points;
  const sampled = [points[0]!];
  for (let bucket = 0; bucket < buckets; bucket++) {
    const start = 1 + Math.floor(bucket * (points.length - 2) / buckets);
    const end = 1 + Math.floor((bucket + 1) * (points.length - 2) / buckets);
    let low = start;
    let high = start;
    for (let index = start + 1; index < end; index++) {
      if (points[index]!.value < points[low]!.value) low = index;
      if (points[index]!.value > points[high]!.value) high = index;
    }
    sampled.push(points[Math.min(low, high)]!);
    if (low !== high) sampled.push(points[Math.max(low, high)]!);
  }
  sampled.push(points[points.length - 1]!);
  return sampled;
}

export function waveformScale(pointSets: WaveformPoint[][]) {
  let low = Infinity;
  let high = -Infinity;
  let hasPoints = false;
  for (const points of pointSets) {
    for (const point of points) {
      hasPoints = true;
      low = Math.min(low, point.value);
      high = Math.max(high, point.value);
    }
  }
  if (!hasPoints) low = high = 0;
  const pad = (high - low) * 0.08 || Math.max(Math.abs(low) * 0.08, 0.001);
  return { min: low - pad, max: high + pad };
}

export function waveformPath(
  points: WaveformPoint[],
  width: number,
  total: number,
  min: number,
  max: number,
  start = 0,
) {
  const plotWidth = Math.max(1, width - 100);
  return points
    .map((point, i) => {
      const x = 74 + ((point.sample - start) / Math.max(1, total - 1)) * plotWidth;
      const y = 224 - ((point.value - min) / (max - min)) * 196;
      return `${i ? "L" : "M"}${x.toFixed(2)},${y.toFixed(2)}`;
    })
    .join(" ");
}

export function frameSampleUpdater(commit: (sample: number) => void) {
  let frame: number | null = null;
  let pending: number | null = null;
  return {
    queue(sample: number) {
      pending = sample;
      if (frame !== null) return;
      frame = requestAnimationFrame(() => {
        frame = null;
        if (pending !== null) commit(pending);
        pending = null;
      });
    },
    cancel() {
      if (frame !== null) cancelAnimationFrame(frame);
      frame = pending = null;
    },
  };
}
