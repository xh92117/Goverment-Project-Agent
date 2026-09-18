import { Suspense } from "react";

import { AuthGate } from "@/features/auth/auth-gate";
import { AgenticWorkspaceShell } from "@/features/ndt/agentic-shell";

export default function WorkspaceLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <Suspense
      fallback={<div className="workspace-loading">正在打开工作台...</div>}
    >
      <AuthGate surface="workspace">
        <AgenticWorkspaceShell>{children}</AgenticWorkspaceShell>
      </AuthGate>
    </Suspense>
  );
}
