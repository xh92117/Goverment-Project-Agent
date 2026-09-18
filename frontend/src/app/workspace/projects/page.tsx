import { redirect } from "next/navigation";

import { ProjectsLandingPage } from "@/legacy/declaration/projects/projects-landing-page";

export default function Page() {
  if (
    process.env.NEXT_PUBLIC_NDT_LEGACY_ENABLED !== "true" ||
    process.env.NEXT_PUBLIC_NDT_ENABLED !== "false"
  )
    redirect("/workspace/ndt");
  return <ProjectsLandingPage />;
}
