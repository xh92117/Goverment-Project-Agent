import { afterEach, expect, it, vi } from "vitest";

import { createId } from "@/shared/lib/ids";

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it("creates a valid idempotency key on HTTP even with a short random suffix", () => {
  vi.stubGlobal("crypto", {});
  vi.spyOn(Math, "random").mockReturnValue(0);
  expect(createId().length).toBeGreaterThanOrEqual(16);
});

it("uses UUID when available and handles an unavailable UUID method", () => {
  vi.stubGlobal("crypto", { randomUUID: () => "valid-uuid" });
  expect(createId()).toBe("valid-uuid");
  vi.stubGlobal("crypto", { randomUUID: undefined });
  expect(createId().length).toBeGreaterThanOrEqual(16);
});
