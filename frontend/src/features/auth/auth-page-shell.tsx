"use client";

import {
  DatabaseIcon,
  MoonIcon,
  ShieldCheckIcon,
  SparklesIcon,
  SunIcon,
  UsersIcon,
} from "lucide-react";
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

      <div className="auth-layout">
        <section className="auth-story" aria-label="平台能力">
          <div className="auth-story-kicker">
            <SparklesIcon aria-hidden="true" />
            工程结构无损检测工作台
          </div>
          <h1>{admin ? "从安全的管理员账号开始" : "让每一次检测，更有依据"}</h1>
          {admin ? (
            <p>创建首位管理员后，项目文件、对话和个人知识将按账号隔离。</p>
          ) : null}
          <div className="auth-capabilities">
            <div>
              <span>
                <UsersIcon aria-hidden="true" />
              </span>
              <strong>账号空间隔离</strong>
            </div>
            <div>
              <span>
                <DatabaseIcon aria-hidden="true" />
              </span>
              <strong>双层知识体系</strong>
            </div>
            <div>
              <span>
                <ShieldCheckIcon aria-hidden="true" />
              </span>
              <strong>会话安全保护</strong>
            </div>
          </div>
        </section>

        <section className="auth-panel" aria-label={title}>
          <div className="auth-panel-heading">
            <span>{eyebrow}</span>
            <h2>{title}</h2>
            {description ? <p>{description}</p> : null}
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
