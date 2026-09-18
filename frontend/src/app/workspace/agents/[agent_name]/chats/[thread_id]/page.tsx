"use client";

import { useRouter } from "next/navigation";
import { use, useEffect, useState } from "react";

import type { ThreadRecord } from "@/features/chat/api";
import { apiJson } from "@/shared/api/client";

export default function LegacyChatPage({
  params,
}: Readonly<{ params: Promise<{ agent_name: string; thread_id: string }> }>) {
  const { agent_name: agentName, thread_id: threadId } = use(params);
  const router = useRouter();
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    if (agentName !== "ndt") {
      const query =
        threadId && threadId !== "new"
          ? `?thread=${encodeURIComponent(threadId)}`
          : "";
      router.replace(`/workspace/chat${query}`);
    } else if (!threadId || threadId === "new") {
      router.replace("/workspace/ndt");
    } else {
      void apiJson<ThreadRecord>(
        `/api/threads/${encodeURIComponent(threadId)}`,
        { signal: controller.signal },
      )
        .then((thread) => {
          if (controller.signal.aborted) return;
          const project = thread.metadata?.project_id;
          const mode = thread.metadata?.ndt_mode;
          if (
            thread.metadata?.source !== "ndt-workbench" ||
            typeof project !== "string" ||
            typeof mode !== "string" ||
            !["qa", "plan", "analysis", "report"].includes(mode)
          ) {
            throw new Error("此会话缺少有效的 NDT 项目或工作模式。");
          }
          router.replace(
            `/workspace/ndt?${new URLSearchParams({ project, mode, thread: threadId })}`,
          );
        })
        .catch(() => {
          if (!controller.signal.aborted)
            setError("无法打开此 NDT 会话，请从工作台重新选择。");
        });
    }
    return () => controller.abort();
  }, [agentName, threadId, router]);
  return <p role="status">{error || "正在打开会话…"}</p>;
}
