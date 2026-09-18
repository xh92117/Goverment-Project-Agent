import { redirect } from "next/navigation";

import { DraftsPage } from "@/legacy/declaration/drafts/drafts-page";

export default function Page() {
  if (process.env.NEXT_PUBLIC_NDT_LEGACY_ENABLED !== "true")
    redirect("/workspace/ndt");
  return <DraftsPage />;
}
