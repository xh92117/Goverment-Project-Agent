export type WaveformPoint = { sample: number; value: number };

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
) {
  const plotWidth = Math.max(1, width - 100);
  return points
    .map((point, i) => {
      const x = 74 + (point.sample / Math.max(1, total - 1)) * plotWidth;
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
