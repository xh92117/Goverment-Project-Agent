import { redirect } from "next/navigation";

import { ProjectWorkspacePage } from "@/legacy/declaration/projects/project-workspace-page";

export default async function Page({
  params,
}: Readonly<{ params: Promise<{ project_id: string; thread_id: string }> }>) {
  const { project_id: projectId, thread_id: threadId } = await params;
  if (process.env.NEXT_PUBLIC_NDT_LEGACY_ENABLED !== "true")
    redirect("/workspace/ndt");
  return (
    <ProjectWorkspacePage projectId={projectId} initialThreadId={threadId} />
  );
}
