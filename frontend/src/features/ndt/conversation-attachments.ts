import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useRef, useState } from "react";

import { createId } from "@/shared/lib/ids";

import { importDataset, type Dataset } from "./datasets-api";
import { importDatasetPair, resumeDatasetPair } from "./software-api";

export interface ConversationUpload {
  key: string;
  file: File;
  companion?: File;
  previous?: Dataset;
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
  const sent = useRef(new Map<string, Dataset[]>());
  function remember(thread: string, items: ConversationUpload[]) {
    const key = JSON.stringify([owner, project, thread]);
    const consumed = new Set(items.map((item) => item.previous?.dataset_id));
    const previous = (sent.current.get(key) ?? []).filter((item) => !consumed.has(item.dataset_id));
    const loose = items.flatMap(({ dataset }) => dataset && !dataset.companion && /\.(bin|oac3)$/i.test(dataset.filename) ? [dataset] : []);
    sent.current.set(key, [...new Map([...loose, ...previous].map((item) => [item.dataset_id, item])).values()].slice(0, 100));
  }

  function prepare(files: File[], thread: string | undefined) {
    const added = groupConversationFiles(files);
    const used = new Set<string>();
    const earlier = sent.current.get(JSON.stringify([owner, project, thread])) ?? [];
    const available = [...uploads.flatMap((row) => row.dataset ? [row.dataset] : []), ...earlier];
    for (const item of added) {
      const name = /^(.*)\.(bin|oac3)$/i.exec(item.file.name);
      if (item.companion || !name) continue;
      const extension = name[2]?.toLowerCase() === "bin" ? "oac3" : "bin";
      const candidates = [...new Map(available.filter((row) => {
        const previous = /^(.*)\.(bin|oac3)$/i.exec(row.filename);
        return !row.companion && previous?.[1] === name[1] && previous?.[2]?.toLowerCase() === extension && !used.has(row.dataset_id);
      }).map((row) => [row.dataset_id, row])).values()];
      if (candidates.length === 1) {
        item.previous = candidates[0];
        used.add(candidates[0]!.dataset_id);
      }
    }
    const retained = uploads.filter((row) => !row.dataset || !used.has(row.dataset.dataset_id));
    if (retained.length + added.length > 100)
      throw new Error("每条消息最多附加 100 组检测数据。");
    setUploads([...retained, ...added]);
    return added;
  }

  async function upload(items: ConversationUpload[], signal: AbortSignal) {
    setUploading(true);
    try {
      for (const item of items) {
        if (signal.aborted) return;
        try {
          let dataset: Dataset;
          if (item.previous) {
            dataset = await resumeDatasetPair(project, item.previous, item.file, item.key, signal);
          } else if (item.companion) {
            dataset = await importDatasetPair(project, item.file, item.companion, item.key, signal);
          } else {
            dataset = await importDataset(project, item.file, item.key, signal);
          }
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
  return { uploads, setUploads, uploading, upload, clear, prepare, remember };
}
