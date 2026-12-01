import { afterEach, describe, expect, it, vi } from "vitest";

import {
  frameSampleUpdater,
  panSampleWindow,
  waveformDisplayPoints,
  waveformPath,
  waveformScale,
  zoomSampleWindow,
} from "@/features/ndt/raw-waveform-geometry";

afterEach(() => vi.unstubAllGlobals());

describe("raw waveform geometry and pointer updates", () => {
  it("zooms into the real sample interval under the pointer and keeps original sample numbers", () => {
    expect(zoomSampleWindow([0, 8192], 8192, 0.25, true)).toEqual([512, 6656]);
    expect(zoomSampleWindow([512, 6656], 8192, 0.25, false)).toEqual([0, 8192]);
    expect(zoomSampleWindow([8176, 8192], 8192, 1, true)).toEqual([8176, 8192]);
    expect(waveformPath([{ sample: 512, value: 0 }], 800, 6144, -1, 1, 512)).toBe("M74.00,126.00");
  });
  it("shares original amplitude bounds across channels without changing values", () => {
    const pointSets = [
      [{ sample: 0, value: -2 }, { sample: 5, value: 0.0002 }],
      [{ sample: 0, value: 8 }],
    ];
    const original = structuredClone(pointSets);
    expect(waveformScale(pointSets)).toEqual({ min: -2.8, max: 8.8 });
    expect(pointSets).toEqual(original);
    expect(waveformScale([[], []])).toEqual({ min: -0.001, max: 0.001 });
    expect(waveformScale([[{ sample: 0, value: -10 }]])).toEqual({ min: -10.8, max: -9.2 });
  });

  it("keeps both short-lived extrema while limiting the number of drawn points", () => {
    const points = [0, -1, 8, 0, 1, -9, 6, 2, 0].map((value, sample) => ({ sample, value }));
    expect(waveformDisplayPoints(points, 2).map((point) => point.sample)).toEqual([0, 1, 2, 5, 6, 8]);
    expect(waveformDisplayPoints(points, 10)).toBe(points);
    expect(panSampleWindow([10, 26], 32, 10)).toEqual([16, 32]);
    expect(panSampleWindow([10, 26], 32, -20)).toEqual([0, 16]);
  });

  it("preserves sample coordinates and changes paths with width, total and scale", () => {
    const points = [{ sample: 0, value: -2 }, { sample: 9, value: 8 }];
    expect(waveformPath(points, 800, 10, -2.8, 8.8)).toBe("M74.00,210.48 L774.00,41.52");
    expect(waveformPath(points, 400, 10, -2.8, 8.8)).toBe("M74.00,210.48 L374.00,41.52");
    expect(waveformPath(points, 800, 19, -2.8, 8.8)).toBe("M74.00,210.48 L424.00,41.52");
    expect(waveformPath(points, 800, 10, -2, 8)).toBe("M74.00,224.00 L774.00,28.00");
    expect(waveformPath([{ sample: 0, value: 0 }], 800, 1, -0.001, 0.001)).toBe("M74.00,126.00");
    expect(waveformPath([], 800, 10, -0.001, 0.001)).toBe("");
  });

  it("commits only the last pointer sample per animation frame", () => {
    const callbacks: FrameRequestCallback[] = [];
    vi.stubGlobal("requestAnimationFrame", vi.fn((callback: FrameRequestCallback) => callbacks.push(callback)));
    const commit = vi.fn();
    const updater = frameSampleUpdater(commit);
    for (let sample = 0; sample < 120; sample++) updater.queue(sample);
    expect(callbacks).toHaveLength(1);
    expect(commit).not.toHaveBeenCalled();
    callbacks[0]!(0);
    expect(commit).toHaveBeenCalledExactlyOnceWith(119);
    updater.queue(400);
    expect(callbacks).toHaveLength(2);
    callbacks[1]!(16);
    expect(commit.mock.calls).toEqual([[119], [400]]);
  });

  it("cancels a pending pointer before immediate range updates or scope cleanup", () => {
    const callbacks: FrameRequestCallback[] = [];
    const cancel = vi.fn();
    vi.stubGlobal("requestAnimationFrame", vi.fn((callback: FrameRequestCallback) => callbacks.push(callback)));
    vi.stubGlobal("cancelAnimationFrame", cancel);
    const commit = vi.fn();
    const updater = frameSampleUpdater(commit);
    updater.queue(120);
    updater.cancel();
    commit(700);
    callbacks[0]!(0);
    expect(cancel).toHaveBeenCalledExactlyOnceWith(1);
    expect(commit.mock.calls).toEqual([[700]]);
    updater.queue(900);
    callbacks[1]!(16);
    expect(commit.mock.calls).toEqual([[700], [900]]);
    updater.queue(999);
    updater.cancel();
    callbacks[2]!(32);
    expect(commit.mock.calls).toEqual([[700], [900]]);
  });
});
