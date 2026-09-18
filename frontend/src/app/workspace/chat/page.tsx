import { redirect } from "next/navigation";
import { Suspense } from "react";

import { ChatPage } from "@/legacy/declaration/chat-page";

export default function Page() {
  if (process.env.NEXT_PUBLIC_NDT_LEGACY_ENABLED !== "true")
    redirect("/workspace/ndt");
  return (
    <Suspense
      fallback={<div className="workspace-loading">正在打开对话...</div>}
    >
      <ChatPage />
    </Suspense>
  );
}
