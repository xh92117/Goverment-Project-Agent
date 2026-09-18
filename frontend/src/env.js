import { createEnv } from "@t3-oss/env-nextjs";
import { z } from "zod";

export const env = createEnv({
  server: {},
  client: {
    NEXT_PUBLIC_BACKEND_BASE_URL: z.string().optional(),
    NEXT_PUBLIC_LANGGRAPH_BASE_URL: z.string().optional(),
    NEXT_PUBLIC_NDT_LEGACY_ENABLED: z.enum(["true", "false"]).optional(),
    NEXT_PUBLIC_NDT_ENABLED: z.enum(["true", "false"]).optional(),
    NEXT_PUBLIC_NDT_DATASET_IMPORT_ENABLED: z
      .enum(["true", "false"])
      .optional(),
  },
  runtimeEnv: {
    NEXT_PUBLIC_BACKEND_BASE_URL: process.env.NEXT_PUBLIC_BACKEND_BASE_URL,
    NEXT_PUBLIC_LANGGRAPH_BASE_URL: process.env.NEXT_PUBLIC_LANGGRAPH_BASE_URL,
    NEXT_PUBLIC_NDT_LEGACY_ENABLED: process.env.NEXT_PUBLIC_NDT_LEGACY_ENABLED,
    NEXT_PUBLIC_NDT_ENABLED: process.env.NEXT_PUBLIC_NDT_ENABLED,
    NEXT_PUBLIC_NDT_DATASET_IMPORT_ENABLED:
      process.env.NEXT_PUBLIC_NDT_DATASET_IMPORT_ENABLED,
  },
  skipValidation: Boolean(process.env.SKIP_ENV_VALIDATION),
});
