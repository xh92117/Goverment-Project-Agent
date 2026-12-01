"use client";

import { useState } from "react";

import { apiUrl } from "@/shared/api/client";

import type { Catalog } from "./library-api";

import styles from "./library-workspace.module.css";

interface InstallPreview {
  package_id: string;
  expected_version: number;
  changes: {
    document_id: string;
    title: string;
    conflict: boolean;
    revoked: boolean;
    incoming_revision: string | null;
    current_revision: string | null;
    current_source: string | null;
    incoming_source: string | null;
    current_method: string | null;
    incoming_method: string | null;
    default_action: "keep" | "adopt";
  }[];
}

export function LibraryPackages({
  data,
  busy,
  request,
  run,
}: {
  data: Catalog;
  busy: boolean;
  request: <T>(path: string, body?: unknown, method?: string) => Promise<T>;
  run: (action: () => Promise<void>) => Promise<void>;
}) {
  const [generation, setGeneration] = useState("");
  const [test, setTest] = useState("");
  const [parent, setParent] = useState("");
  const [prepared, setPrepared] = useState("");
  const [preview, setPreview] = useState<InstallPreview | null>(null);
  const [choices, setChoices] = useState<Record<string, string>>({});
  const [candidate, setCandidate] = useState("");
  const capabilities = data.capabilities?.packages;
  return (
    <section className={styles.panel}>
      <h2>公共知识包</h2>
      <details>
        <summary>准备发行文件</summary>
        <label className={styles.field}>
          版本
          <select
            value={generation}
            onChange={(e) => {
              setGeneration(e.target.value);
              setPrepared("");
            }}
          >
            <option value="">选择已构建版本</option>
            {data.generations
              .filter((g) => g.status === "ready")
              .map((g) => (
                <option key={g.id} value={g.id}>
                  {g.created_at.slice(0, 19)} · {g.id.slice(-6)}
                </option>
              ))}
          </select>
        </label>
        <label className={styles.field}>
          回归题集
          <select value={test} onChange={(e) => setTest(e.target.value)}>
            <option value="">选择题集</option>
            {data.test_sets.map((t) => (
              <option key={t.id} value={t.id}>
                {t.name}
              </option>
            ))}
          </select>
        </label>
        <label className={styles.field}>
          父包标识（留空生成完整包）
          <input value={parent} onChange={(e) => setParent(e.target.value)} />
        </label>
        {!capabilities?.signing && (
          <p className={styles.notice}>部署尚未配置发行签名。</p>
        )}
        <button
          className={styles.button}
          disabled={busy || !generation || !test || !capabilities?.signing}
          onClick={() =>
            void run(async () => {
              const result = await request<{ package_id: string }>(
                "/packages/export",
                { generation, test_id: test, parent: parent || null },
              );
              setPrepared(result.package_id);
            })
          }
        >
          准备知识包
        </button>
        {prepared && (
          <p>
            已准备，尚未分发：
            <a
              href={apiUrl(
                `/api/ndt/library/public/packages/${prepared}/download`,
              )}
            >
              下载签名知识包
            </a>
            <br />
            包标识：{prepared}
          </p>
        )}
      </details>
      <label className={styles.field}>
        检查待安装知识包
        <input
          type="file"
          accept=".zip"
          disabled={busy || !capabilities?.trust}
          onChange={(event) => {
            const file = event.target.files?.[0];
            event.target.value = "";
            if (!file) return;
            setPreview(null);
            setCandidate("");
            setChoices({});
            void run(async () => {
              const form = new FormData();
              form.append("file", file);
              setPreview(
                await request<InstallPreview>("/packages/stage", form),
              );
            });
          }}
        />
      </label>
      {!capabilities?.trust && (
        <p className={styles.notice}>部署尚未配置信任的发行方。</p>
      )}
      {preview && (
        <>
          <p>签名已核验 · {preview.changes.length} 份资料</p>
          {preview.changes.map((change) => (
            <div className={styles.step} key={change.document_id}>
              <strong>{change.title}</strong> ·{" "}
              {change.incoming_revision ? "新增／更新" : "停用"}
              {change.default_action === "keep" && (
                <span> · 发行内容未变，保留本地修订</span>
              )}
              {change.conflict && (
                <p className={styles.muted}>
                  当前 {change.current_revision?.slice(0, 8) ?? "无"} → 包内{" "}
                  {change.incoming_revision?.slice(0, 8) ?? "停用"}
                  {change.current_source !== change.incoming_source
                    ? " · 原件有变化"
                    : " · 原件未变化"}
                  {change.current_method !== change.incoming_method
                    ? " · 构建方法有变化"
                    : ""}
                </p>
              )}
              {change.revoked ? (
                <span> · 当前已停用，保持停用</span>
              ) : (
                change.conflict && (
                  <label className={styles.field}>
                    修订冲突
                    <select
                      value={choices[change.document_id] ?? ""}
                      onChange={(e) =>
                        setChoices((previous) => ({
                          ...previous,
                          [change.document_id]: e.target.value,
                        }))
                      }
                    >
                      <option value="">请选择处理方式</option>
                      <option value="keep">保留当前修订</option>
                      <option value="adopt">采用包内修订</option>
                    </select>
                  </label>
                )
              )}
            </div>
          ))}
          <button
            className={styles.primary}
            disabled={
              busy ||
              preview.changes.some(
                (c) => c.conflict && !c.revoked && !choices[c.document_id],
              )
            }
            onClick={() =>
              void run(async () => {
                const result = await request<{
                  generation: string;
                  status: string;
                }>("/packages/install", {
                  package_id: preview.package_id,
                  expected_version: preview.expected_version,
                  choices: {
                    ...choices,
                    ...Object.fromEntries(
                      preview.changes
                        .filter((c) => c.revoked)
                        .map((c) => [c.document_id, "keep"]),
                    ),
                  },
                });
                if (result.status !== "ready")
                  throw new Error("安装候选尚未就绪，请核查版本日志。");
                setCandidate(result.generation);
              })
            }
          >
            构建安装候选
          </button>
          <button
            className={styles.button}
            disabled={busy}
            onClick={() =>
              void run(async () => {
                setPreview(
                  await request<InstallPreview>(
                    `/packages/${preview.package_id}`,
                  ),
                );
                setChoices({});
              })
            }
          >
            刷新冲突
          </button>
        </>
      )}
      {candidate && (
        <p className={styles.notice}>
          候选 {candidate.slice(-6)} 已生成。请先召回测试，再在版本列表启用。
        </p>
      )}
    </section>
  );
}
