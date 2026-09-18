import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useState } from "react";

import { createId } from "@/shared/lib/ids";

import { importDataset, type Dataset } from "./datasets-api";
import { importDatasetPair } from "./software-api";

export interface ConversationUpload {
  key: string;
  file: File;
  companion?: File;
  dataset?: Dataset;
  error?: string;
}

export function groupConversationFiles(files: File[]): ConversationUpload[] {
  const names = new Set<string>();
  for (const file of files) {
    const name = file.name.toLowerCase();
    if (names.has(name))
      throw new Error(`${file.name} 存在同名文件，请分批上传。`);
    names.add(name);
  }
  const used = new Set<File>();
  const groups: ConversationUpload[] = [];
  for (const file of files) {
    if (used.has(file)) continue;
    const stem = file.name.replace(/\.(bin|oac3)$/i, "");
    const binary = /\.(bin|oac3)$/i.test(file.name)
      ? files.find(
          (item) => item.name.toLowerCase() === `${stem}.bin`.toLowerCase(),
        )
      : undefined;
    const metadata = binary
      ? files.find(
          (item) => item.name.toLowerCase() === `${stem}.oac3`.toLowerCase(),
        )
      : undefined;
    if (binary && metadata) {
      used.add(binary);
      used.add(metadata);
      groups.push({
        key: createId(),
        file: binary,
        companion: metadata,
      });
    } else {
      used.add(file);
      groups.push({ key: createId(), file });
    }
  }
  if (groups.length > 100) throw new Error("每条消息最多附加 100 组检测数据。");
  return groups;
}

export function attachmentReferences(items: ConversationUpload[]) {
  return {
    inputs: items.map(({ dataset }) => {
      if (!dataset)
        throw new Error("请等待附件保存成功，或移除上传失败的附件。");
      return {
        dataset_id: dataset.dataset_id,
        dataset_version: dataset.version,
        raw_sha256: dataset.raw_sha256,
        input_manifest_sha256: dataset.input_manifest_sha256 ?? null,
      };
    }),
  };
}

export function useConversationUploads(owner: string, project: string) {
  const client = useQueryClient();
  const [uploads, setUploads] = useState<ConversationUpload[]>([]);
  const [uploading, setUploading] = useState(false);
  async function upload(items: ConversationUpload[], signal: AbortSignal) {
    setUploading(true);
    try {
      for (const item of items) {
        if (signal.aborted) return;
        try {
          const dataset = item.companion
            ? await importDatasetPair(
                project,
                item.file,
                item.companion,
                item.key,
                signal,
              )
            : await importDataset(project, item.file, item.key, signal);
          if (!signal.aborted)
            setUploads((rows) =>
              rows.map((row) =>
                row.key === item.key
                  ? { ...row, dataset, error: undefined }
                  : row,
              ),
            );
          if (!signal.aborted)
            void client.invalidateQueries({
              queryKey: ["ndt", owner, project, "datasets"],
            });
        } catch (error) {
          if (!signal.aborted)
            setUploads((rows) =>
              rows.map((row) =>
                row.key === item.key ? { ...row, error: String(error) } : row,
              ),
            );
        }
      }
    } finally {
      if (!signal.aborted) setUploading(false);
    }
  }
  const clear = useCallback(() => {
    setUploads([]);
    setUploading(false);
  }, []);
  return { uploads, setUploads, uploading, upload, clear };
}
