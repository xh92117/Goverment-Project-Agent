/**
 * Run `build` or `dev` with `SKIP_ENV_VALIDATION` to skip env validation. This is especially useful
 * for Docker builds.
 */
import { readFileSync } from "node:fs";
import { parseEnv } from "node:util";

// Standalone `pnpm dev` sees the same public NDT defaults as the backend.
// Explicit process/frontend env values still take precedence.
try {
  const rootEnv = parseEnv(
    readFileSync(new URL("../.env", import.meta.url), "utf8"),
  );
  for (const key of [
    "NEXT_PUBLIC_NDT_ENABLED",
    "NEXT_PUBLIC_NDT_LEGACY_ENABLED",
    "NEXT_PUBLIC_NDT_DATASET_IMPORT_ENABLED",
  ]) {
    if (process.env[key] === undefined && rootEnv[key] !== undefined) {
      process.env[key] = rootEnv[key];
    }
  }
} catch (error) {
  if (error.code !== "ENOENT") throw error;
}

await import("./src/env.js");

function getInternalServiceURL(envKey, legacyEnvKey, fallbackURL) {
  const configured =
    process.env[envKey]?.trim() || process.env[legacyEnvKey]?.trim();
  return configured && configured.length > 0
    ? configured.replace(/\/+$/, "")
    : fallbackURL;
}

/** @type {import("next").NextConfig} */
const config = {
  allowedDevOrigins: ["127.0.0.1", "localhost", "192.168.2.120"],
  output:
    process.env.NEXT_CONFIG_BUILD_OUTPUT === "standalone"
      ? "standalone"
      : undefined,
  devIndicators: false,
  async rewrites() {
    const rewrites = [];
    const gatewayURL = getInternalServiceURL(
      "AGENT_BASE_INTERNAL_GATEWAY_BASE_URL",
      "DEER_FLOW_INTERNAL_GATEWAY_BASE_URL",
      "http://127.0.0.1:10086",
    );

    if (!process.env.NEXT_PUBLIC_LANGGRAPH_BASE_URL) {
      rewrites.push({
        source: "/api/langgraph",
        destination: `${gatewayURL}/api`,
      });
      rewrites.push({
        source: "/api/langgraph/:path*",
        destination: `${gatewayURL}/api/:path*`,
      });
    }

    if (!process.env.NEXT_PUBLIC_BACKEND_BASE_URL) {
      rewrites.push({
        source: "/api/agents",
        destination: `${gatewayURL}/api/agents`,
      });
      rewrites.push({
        source: "/api/agents/:path*",
        destination: `${gatewayURL}/api/agents/:path*`,
      });
      rewrites.push({
        source: "/api/skills",
        destination: `${gatewayURL}/api/skills`,
      });
      rewrites.push({
        source: "/api/skills/:path*",
        destination: `${gatewayURL}/api/skills/:path*`,
      });

      // Catch-all for remaining gateway API routes (models, threads, memory,
      // mcp, artifacts, uploads, runs, etc.) that don't have
      // their own NEXT_PUBLIC_* env var toggle.
      //
      // NOTE: this must come AFTER the /api/langgraph rewrite above so that
      // LangGraph-compatible routes keep their public prefix while Gateway
      // receives its native /api/* paths.
      rewrites.push({
        source: "/api/:path*",
        destination: `${gatewayURL}/api/:path*`,
      });
    }

    return rewrites;
  },
};

export default config;
