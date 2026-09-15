import { redirect } from "next/navigation";

export default function HomePage() {
  redirect(
    process.env.NEXT_PUBLIC_NDT_ENABLED === "false"
      ? "/workspace/projects"
      : "/workspace/ndt",
  );
}
