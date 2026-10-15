import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

describe("runtime path settings", () => {
  const pageSource = readFileSync(
    new URL("../../src/features/settings/settings-page.tsx", import.meta.url),
    "utf8",
  );
  const apiSource = readFileSync(
    new URL("../../src/features/settings/api.ts", import.meta.url),
    "utf8",
  );

  it("loads and persists runtime paths through the dedicated settings API", () => {
    expect(apiSource).toContain("loadRuntimePathConfig");
    expect(apiSource).toContain("updateRuntimePathConfig");
    expect(apiSource).toContain('"/api/settings/runtime-paths"');
  });

  it("exposes only current personal directories", () => {
    expect(pageSource).toContain('id: "storage"');
    expect(pageSource).toContain("存储目录");
    expect(pageSource).toContain("默认工作区目录");
    expect(pageSource).toContain("个人知识库目录");
    expect(pageSource).not.toContain("NDT_AGENT_HOME");
  });
});
