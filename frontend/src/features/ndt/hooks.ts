"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef } from "react";

import { apiJson } from "@/shared/api/client";

// Each mounted project owns its requests. A late response cannot populate another project.
export function useNdtScope(owner: string, project: string) {
  const client = useQueryClient();
  const scope = useMemo(() => ({ owner, project }), [owner, project]);
  const controller = useRef<{ scope: typeof scope; controller: AbortController } | null>(null);
  useEffect(() => {
    const active = new AbortController();
    controller.current = { scope, controller: active };
    return () => {
      active.abort();
      if (controller.current?.controller === active) controller.current = null;
      void client.cancelQueries({ queryKey: ["ndt", scope.owner, scope.project] });
      client.removeQueries({ queryKey: ["ndt", scope.owner, scope.project] });
    };
  }, [client, scope]);
  return () => controller.current?.scope === scope
    ? controller.current.controller.signal
    : AbortSignal.abort();
}

export function useNdtQuery<T>(key: readonly unknown[], path: string) {
  return useQuery({
    queryKey: key,
    queryFn: ({ signal }) => apiJson<T>(path, { signal }),
    gcTime: 0,
    retry: false,
  });
}
