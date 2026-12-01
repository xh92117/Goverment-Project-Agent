"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";

import { createId } from "@/shared/lib/ids";

import type { Dataset } from "./datasets-api";
import { useNdtScope } from "./hooks";
import { importDatasetPair, pairSoftwareFiles } from "./software-api";
import { ndtKey } from "./workbench-api";

import styles from "./software-workbench.module.css";

interface ImportItem {
  binary: File;
  metadata: File;
  key: string;
  state: "pending" | "succeeded" | "failed";
  error?: string;
}

export function SoftwarePairImport({
  owner,
  project,
  softwareId,
  onImported,
}: {
  owner: string;
  project: string;
  softwareId?: string;
  onImported: (dataset: Dataset) => void;
}) {
  const client = useQueryClient();
  const signal = useNdtScope(owner, `${project}:software-import:${softwareId}`);
  const input = useRef<HTMLInputElement>(null);
  const [items, setItems] = useState<ImportItem[]>([]);
  const [errors, setErrors] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);

  async function upload(rows: ImportItem[]) {
    if (busy || !rows.length) return;
    const current = signal();
    if (current.aborted) return;
    setBusy(true);
    setErrors([]);
    let firstImported: Dataset | null = null;
    try {
      for (const item of rows.filter((row) => row.state !== "succeeded")) {
        if (current.aborted) return;
        try {
          const dataset = await importDatasetPair(
            project,
            item.binary,
            item.metadata,
            item.key,
            current,
            softwareId,
          );
          if (current.aborted) return;
          firstImported ??= dataset;
          setItems((previous) =>
            previous.map((row) =>
              row.key === item.key ? { ...row, state: "succeeded", error: undefined } : row,
            ),
          );
        } catch (caught) {
          if (current.aborted) return;
          setItems((previous) =>
            previous.map((row) =>
              row.key === item.key
                ? { ...row, state: "failed", error: String(caught) }
                : row,
            ),
          );
        }
      }
      if (firstImported) onImported(firstImported);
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
      <input
        ref={input}
        className={styles.visuallyHidden}
        type="file"
        accept=".bin,.oac3"
        multiple
        disabled={busy}
        aria-label="选择同名 BIN 与 OAC3 文件"
        onChange={(event) => {
          const paired = pairSoftwareFiles(Array.from(event.target.files ?? []));
          const next = paired.pairs.map((pair) => ({
            ...pair,
            key: createId(),
            state: "pending" as const,
          }));
          setErrors(paired.errors);
          setItems(next);
          event.target.value = "";
          if (paired.errors.length === 0) void upload(next);
        }}
      />
      <button type="button" title="选择同名 BIN 与 OAC3，可同时上传多组。" disabled={busy} onClick={() => input.current?.click()}>
        {busy ? "正在上传…" : "上传数据"}
      </button>
      {items.some((item) => item.state === "failed") && (
        <button type="button" disabled={busy} onClick={() => void upload(items)}>
          重试未完成项
        </button>
      )}
      {errors.length > 0 && <p role="alert">{errors.join(" ")}</p>}
      {items.some((item) => item.error) && (
        <p role="alert">
          {items.filter((item) => item.error).map((item) => `${item.binary.name}：${item.error}`).join(" ")}
        </p>
      )}
    </div>
  );
}
