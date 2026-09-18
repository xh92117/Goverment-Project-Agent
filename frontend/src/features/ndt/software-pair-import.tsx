"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { createId } from "@/shared/lib/ids";

import { useNdtScope } from "./hooks";
import { importDatasetPair, pairSoftwareFiles } from "./software-api";
import { ndtKey } from "./workbench-api";

import styles from "./software-workbench.module.css";

interface ImportItem {
  binary: File;
  metadata: File;
  key: string;
  state: "pending" | "running" | "succeeded" | "failed";
  error?: string;
}

export function SoftwarePairImport({
  owner,
  project,
}: {
  owner: string;
  project: string;
}) {
  const client = useQueryClient();
  const signal = useNdtScope(owner, `${project}:software-import`);
  const [items, setItems] = useState<ImportItem[]>([]);
  const [errors, setErrors] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const pending = items.filter((item) => item.state !== "succeeded");
  const complete = items.length - pending.length;

  async function upload() {
    if (busy || !pending.length || errors.length) return;
    const current = signal();
    setBusy(true);
    try {
      for (const item of pending) {
        if (current.aborted) break;
        setItems((rows) =>
          rows.map((row) =>
            row.key === item.key
              ? { ...row, state: "running", error: undefined }
              : row,
          ),
        );
        try {
          await importDatasetPair(
            project,
            item.binary,
            item.metadata,
            item.key,
            current,
          );
          if (current.aborted) break;
          setItems((rows) =>
            rows.map((row) =>
              row.key === item.key ? { ...row, state: "succeeded" } : row,
            ),
          );
        } catch (error) {
          if (current.aborted) break;
          // Retain each pair's key after an uncertain response.
          setItems((rows) =>
            rows.map((row) =>
              row.key === item.key
                ? { ...row, state: "failed", error: String(error) }
                : row,
            ),
          );
        }
      }
      if (!current.aborted)
        await client.invalidateQueries({
          queryKey: [...ndtKey(owner, project), "datasets"],
        });
    } finally {
      if (!current.aborted) setBusy(false);
    }
  }

  if (process.env.NEXT_PUBLIC_NDT_DATASET_IMPORT_ENABLED === "false")
    return null;
  return (
    <div className={styles.importArea}>
      <label>
        导入电杆数据
        <input
          type="file"
          accept=".bin,.oac3"
          multiple
          disabled={busy}
          onChange={(event) => {
            const paired = pairSoftwareFiles(
              Array.from(event.target.files ?? []),
            );
            setErrors(paired.errors);
            setItems(
              paired.pairs.map((pair) => ({
                ...pair,
                key: createId(),
                state: "pending",
              })),
            );
          }}
        />
      </label>
      <p className={styles.muted}>
        同时选择同名的 BIN 与 OAC3，可一次选择多组。
      </p>
      {errors.length > 0 && (
        <ul role="alert">
          {errors.map((error, index) => (
            <li key={index}>{error}</li>
          ))}
        </ul>
      )}
      {items.length > 0 && (
        <>
          <p role="status">
            {complete} / {items.length} 组已入库
          </p>
          <button
            disabled={busy || !pending.length || errors.length > 0}
            onClick={() => void upload()}
          >
            {busy
              ? "正在导入…"
              : complete > 0 || items.some((item) => item.state === "failed")
                ? "重试未完成项"
                : `导入 ${items.length} 组数据`}
          </button>
          <details open={items.some((item) => item.state === "failed")}>
            <summary>逐项导入状态</summary>
            <ul>
              {items.map((item) => (
                <li key={item.key}>
                  {item.binary.name} ·{" "}
                  {
                    {
                      pending: "待导入",
                      running: "正在导入",
                      succeeded: "已入库",
                      failed: "导入未确认",
                    }[item.state]
                  }
                  {item.error && <p role="alert">{item.error}</p>}
                </li>
              ))}
            </ul>
          </details>
        </>
      )}
    </div>
  );
}
