import { defineConfig } from "@playwright/test";

import base from "./playwright.config";

export default defineConfig({
  testDir: process.env.NDT_TEST_GATEWAY
    ? "./tests/e2e-real-backend"
    : "./tests/e2e",
  testMatch: "ndt-workbench.spec.ts",
  workers: 1,
  outputDir: process.env.NDT_TEST_GATEWAY
    ? "test-results/ndt-real"
    : "test-results/ndt-mock",
  timeout: 45000,
  reporter: "list",
  webServer:
    process.env.NDT_TEST_GATEWAY || process.env.NDT_UI_BASE_URL
      ? undefined
      : base.webServer,
  use: {
    baseURL: process.env.NDT_UI_BASE_URL ?? "http://localhost:3000",
    channel: process.env.PLAYWRIGHT_CHANNEL,
    trace: "retain-on-failure",
  },
});
