"use client";

import {
  BookOpenIcon,
  FolderKanbanIcon,
  MoonIcon,
  Settings2Icon,
  SunIcon,
} from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect } from "react";

import { WORKSPACE_HOME } from "@/features/auth/route-policy";
import { useThemeMode } from "@/shared/theme/use-theme";

const nav = [
  ...(process.env.NEXT_PUBLIC_NDT_ENABLED === "false"
    ? []
    : [
        { href: "/workspace/ndt", label: "检测工作台", icon: FolderKanbanIcon },
      ]),
  { href: "/workspace/projects", label: "项目", icon: FolderKanbanIcon },
  { href: "/workspace/knowledge", label: "知识库", icon: BookOpenIcon },
  { href: "/workspace/settings", label: "设置", icon: Settings2Icon },
];

export function TopNav() {
  const pathname = usePathname();
  const router = useRouter();
  const { theme, toggleTheme } = useThemeMode();

  useEffect(() => {
    for (const item of nav) {
      if (item.href !== pathname) router.prefetch(item.href);
    }
  }, [pathname, router]);

  return (
    <header className="topbar">
      <Link className="brand" href={WORKSPACE_HOME}>
        <div className="brand-seal">检</div>
        <div className="brand-meta">
          <div className="brand-name">升拓 · NDT</div>
          <div className="brand-tag">无损检测助手</div>
        </div>
      </Link>

      <nav className="main-nav" aria-label="主导航">
        {nav.map((item) => {
          const Icon = item.icon;
          const active = pathname.startsWith(item.href);
          return (
            <Link
              key={item.href}
              className={`main-nav-item${active ? "active" : ""}`}
              href={item.href}
              prefetch
              onFocus={() => router.prefetch(item.href)}
              onPointerEnter={() => router.prefetch(item.href)}
            >
              <Icon size={15} />
              {item.label}
            </Link>
          );
        })}
      </nav>

      <div className="topbar-right">
        <button
          type="button"
          className="theme-toggle"
          aria-label="切换主题"
          title="切换主题"
          onClick={toggleTheme}
        >
          {theme === "dark" ? <SunIcon size={16} /> : <MoonIcon size={16} />}
        </button>
      </div>
    </header>
  );
}
