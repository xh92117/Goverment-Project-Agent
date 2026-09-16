"use client";

import { MoonIcon, SunIcon } from "lucide-react";
import Link from "next/link";
import type { ReactNode } from "react";

import { useThemeMode } from "@/shared/theme/use-theme";

import { WORKSPACE_HOME } from "./route-policy";

export function AuthPageShell({
  eyebrow,
  title,
  description,
  children,
  admin = false,
}: Readonly<{
  eyebrow: string;
  title: string;
  description?: string;
  children: ReactNode;
  admin?: boolean;
}>) {
  const { theme, toggleTheme } = useThemeMode();

  return (
    <main className="auth-page">
      <div className="auth-orb auth-orb-one" aria-hidden="true" />
      <div className="auth-orb auth-orb-two" aria-hidden="true" />

      <header className="auth-topbar">
        <Link
          className="auth-brand"
          href={WORKSPACE_HOME}
          aria-label="升拓无损检测助手"
        >
          <span className="auth-brand-mark">检</span>
          <span>
            <strong>升拓 · NDT</strong>
            <small>无损检测助手</small>
          </span>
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

      <div className="auth-layout auth-centered">
        <section className="auth-panel" aria-label={title}>
          <div className="auth-panel-heading">
            <span>{eyebrow}</span>
            <h1>{title}</h1>
            {description ? <p>{description}</p> : null}
            {admin && (
              <p>创建首位管理员后，项目文件、对话和个人知识将按账号隔离。</p>
            )}
          </div>
          {children}
        </section>
      </div>

      <footer className="auth-footer">
        <span>© 2026 升拓 · NDT</span>
      </footer>
    </main>
  );
}
