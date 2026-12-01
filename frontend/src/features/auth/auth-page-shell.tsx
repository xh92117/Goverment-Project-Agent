"use client";

import { MoonIcon, SunIcon } from "lucide-react";
import Link from "next/link";
import type { ReactNode } from "react";

import { useThemeMode } from "@/shared/theme/use-theme";

import { WORKSPACE_HOME } from "./route-policy";

export function AuthPageShell({
  title,
  children,
}: Readonly<{
  title: string;
  children: ReactNode;
}>) {
  const { theme, toggleTheme } = useThemeMode();

  return (
    <main className="auth-page">
      <header className="auth-topbar">
        <Link
          className="auth-brand"
          href={WORKSPACE_HOME}
          aria-label="升拓无损检测助手"
        >
          <span className="auth-brand-mark" aria-hidden="true">检</span>
          <strong>升拓 · NDT Agent</strong>
        </Link>
        <button
          className="auth-theme-button"
          type="button"
          onClick={toggleTheme}
          aria-label="切换明暗主题"
        >
          {theme === "dark" ? <SunIcon /> : <MoonIcon />}
        </button>
      </header>

      <div className="auth-layout">
        <section className="auth-panel" aria-labelledby="auth-title">
          <header className="auth-panel-heading">
            <h1 id="auth-title">{title}</h1>
          </header>
          <div className="auth-panel-content">{children}</div>
        </section>
      </div>
    </main>
  );
}
