import { afterEach, describe, expect, it, vi } from "vitest";

import {
  frameSampleUpdater,
  waveformPath,
  waveformScale,
} from "@/features/ndt/raw-waveform-geometry";

afterEach(() => vi.unstubAllGlobals());

describe("raw waveform geometry and pointer updates", () => {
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
