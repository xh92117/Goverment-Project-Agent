import { redirect } from "next/navigation";

import { WORKSPACE_HOME } from "@/features/auth/route-policy";


export default function WorkspacePage() {
  redirect(WORKSPACE_HOME);
}
