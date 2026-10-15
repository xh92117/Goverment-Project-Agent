import { beforeEach, describe, expect, it, vi } from "vitest";

const lifecycle = vi.hoisted(() => ({
  ref: { current: null as unknown },
  memo: undefined as { dependencies: unknown[]; value: unknown } | undefined,
  setup: undefined as (() => (() => void)) | undefined,
  cancelQueries: vi.fn(),
  removeQueries: vi.fn(),
}));

vi.mock("react", () => ({
  useRef: () => lifecycle.ref,
  useMemo: (create: () => unknown, dependencies: unknown[]) => {
    if (!lifecycle.memo || dependencies.some((value, index) => !Object.is(value, lifecycle.memo!.dependencies[index])))
      lifecycle.memo = { dependencies, value: create() };
    return lifecycle.memo.value;
  },
  useEffect: (setup: () => (() => void)) => { lifecycle.setup = setup; },
}));
vi.mock("@tanstack/react-query", () => ({
  useQueryClient: () => lifecycle,
  useQuery: vi.fn(),
}));
vi.mock("@/shared/api/client", () => ({ apiJson: vi.fn() }));

import { useNdtScope } from "@/features/ndt/hooks";

describe("NDT scope request ownership", () => {
  beforeEach(() => {
    lifecycle.ref.current = null;
    lifecycle.memo = undefined;
    lifecycle.setup = undefined;
    vi.clearAllMocks();
  });

  it("rejects requests before setup and after unmount without dereferencing an empty controller", () => {
    const signal = useNdtScope("owner", "project");
    expect(signal().aborted).toBe(true);
    const cleanup = lifecycle.setup!();
    const active = signal();
    expect(active.aborted).toBe(false);
    cleanup();
    expect(active.aborted).toBe(true);
    expect(signal().aborted).toBe(true);
    expect(lifecycle.cancelQueries).toHaveBeenCalledWith({ queryKey: ["ndt", "owner", "project"] });
    expect(lifecycle.removeQueries).toHaveBeenCalledWith({ queryKey: ["ndt", "owner", "project"] });
  });

  it.each([
    ["owner", "project-B"],
    ["owner-B", "project"],
    ["owner-B", "project-B"],
  ])("keeps an old getter aborted after changing to %s / %s", (owner, project) => {
    const oldGetter = useNdtScope("owner", "project");
    const cleanup = lifecycle.setup!();
    const oldSignal = oldGetter();
    const nextGetter = useNdtScope(owner, project);
    const nextSetup = lifecycle.setup!;
    expect(nextGetter().aborted).toBe(true);
    cleanup();
    const nextCleanup = nextSetup();
    const nextSignal = nextGetter();
    expect(oldSignal.aborted).toBe(true);
    expect(oldGetter().aborted).toBe(true);
    expect(nextSignal.aborted).toBe(false);
    // A late cleanup belongs to its captured controller, never the replacement.
    cleanup();
    expect(nextSignal.aborted).toBe(false);
    nextCleanup();
  });

  it("allocates a fresh live controller for StrictMode effect cleanup and replay", () => {
    const getter = useNdtScope("owner", "project");
    const setup = lifecycle.setup!;
    const firstCleanup = setup();
    const first = getter();
    firstCleanup();
    const secondCleanup = setup();
    const second = getter();
    expect(second).not.toBe(first);
    expect(first.aborted).toBe(true);
    expect(second.aborted).toBe(false);
    firstCleanup();
    expect(second.aborted).toBe(false);
    secondCleanup();
    expect(getter().aborted).toBe(true);
  });

  it("preserves live ownership on the same scope rerender", () => {
    const firstGetter = useNdtScope("owner", "project");
    const cleanup = lifecycle.setup!();
    const first = firstGetter();
    const secondGetter = useNdtScope("owner", "project");
    expect(secondGetter()).toBe(first);
    expect(firstGetter().aborted).toBe(false);
    cleanup();
  });
});
