"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";

import { apiJson } from "@/shared/api/client";

// Each mounted project owns its requests. A late response cannot populate another project.
export function useNdtScope(owner: string, project: string) {
  const client = useQueryClient();
  const controller = useRef<AbortController | null>(null);
  useEffect(() => {
    controller.current = new AbortController();
    return () => {
      controller.current?.abort();
      void client.cancelQueries({ queryKey: ["ndt", owner, project] });
      client.removeQueries({ queryKey: ["ndt", owner, project] });
    };
  }, [client, owner, project]);
  return () => controller.current!.signal;
}

export function useNdtQuery<T>(key: readonly unknown[], path: string) {
  return useQuery({
    queryKey: key,
    queryFn: ({ signal }) => apiJson<T>(path, { signal }),
    gcTime: 0,
    retry: false,
  });
}
