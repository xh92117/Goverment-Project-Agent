import { Children, isValidElement, type ReactNode } from "react";
import { expect, it, vi } from "vitest";

import { PublishedResults } from "@/features/ndt/deliverables";

vi.mock("@/features/ndt/hooks", () => ({
  useNdtQuery: () => ({
    data: [
      { published_result_id: "selected-snapshot", title: "已选结果", metrics: {}, published_at: "2026-11-30T00:00:00Z" },
      { published_result_id: "other-snapshot", title: "其他结果", metrics: {}, published_at: "2026-11-30T00:00:00Z" },
    ],
  }),
}));

function findComposeAction(tree: ReactNode): (() => void) | undefined {
  for (const child of Children.toArray(tree)) {
    if (!isValidElement<{ children?: ReactNode; onClick?: () => void }>(child)) continue;
    if (child.type === "button" && child.props.children === "用于编制检测报告") return child.props.onClick;
    const action = findComposeAction(child.props.children);
    if (action) return action;
  }
}

it("passes only selected snapshot IDs returned for the current project to report composition", () => {
  const onCompose = vi.fn();
  const results = PublishedResults({
    owner: "owner", project: "project", selected: ["selected-snapshot", "stale-snapshot"], onSelect: vi.fn(), onCompose,
  });

  const compose = findComposeAction(results);
  expect(compose).toBeTypeOf("function");
  compose?.();
  expect(onCompose).toHaveBeenCalledExactlyOnceWith(["selected-snapshot"]);
});
