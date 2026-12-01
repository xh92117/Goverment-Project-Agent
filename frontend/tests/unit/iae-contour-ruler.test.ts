import { expect, test } from "vitest";

import { rulerTicks } from "../../src/features/ndt/iae-contour-ruler";

test("ruler marks use SDK bounds and keep reversed mileage oriented from bottom to top", () => {
  const bounds = [841, 828.5] as const;
  const ticks = rulerTicks(...bounds, 300, 36);
  expect(ticks.some((tick) => tick.label === undefined)).toBe(true);
  expect(ticks.every((tick) => tick.fraction >= 0 && tick.fraction <= 1)).toBe(true);
  expect(ticks.find((tick) => tick.label === "840")?.fraction).toBeCloseTo(1 / 12.5);
  expect(ticks.find((tick) => tick.label === "830")?.fraction).toBeCloseTo(11 / 12.5);
  expect(rulerTicks(829, 829, 300, 36)).toEqual([{ fraction: 0.5, label: "829" }]);
});
