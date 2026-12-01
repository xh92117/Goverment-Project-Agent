"use client";

import { useQuery } from "@tanstack/react-query";
import dynamic from "next/dynamic";
import { useState } from "react";

import {
  libraryApi,
  type Document,
  type Reference,
  type Scope,
} from "./library-api";
import type { GraphTriple } from "./library-graph-layout";

import styles from "./library-workspace.module.css";

const GraphCanvas = dynamic(() => import("./library-graph-canvas"), {
  ssr: false,
  loading: () => <p role="status">正在加载画布…</p>,
});

export interface GraphPage {
  triples: GraphTriple[];
  total: number;
  next_offset: number | null;
  indexed: boolean;
}

// Mounted only after an explicit show action. Unmount aborts the request and
// releases data and the canvas; returning to this page always starts hidden.
function LoadedGraph({
  doc,
  owner,
  scope,
  revision,
  busy,
  onRead,
}: {
  doc: Document;
  owner: string;
  scope: Scope;
  revision: number;
  busy: boolean;
  onRead: (reference: Reference) => void;
}) {
  const graph = useQuery({
    queryKey: [
      "ndt-library-graph",
      owner,
      scope,
      doc.document_id,
      doc.generation,
      revision,
    ],
    gcTime: 0,
    refetchOnWindowFocus: false,
    queryFn: async ({ signal }) => {
      let offset = 0;
      const triples: GraphTriple[] = [];
      let page: GraphPage;
      do {
        page = await libraryApi<GraphPage>(
          scope,
          `/documents/${doc.document_id}/graph?${new URLSearchParams({ generation: doc.generation, offset: String(offset), limit: "100" })}`,
          undefined,
          undefined,
          signal,
        );
        triples.push(...page.triples);
        offset = page.next_offset ?? 0;
      } while (offset);
      return { ...page, triples };
    },
  });
  if (graph.isPending) return <p role="status">正在读取图谱…</p>;
  if (graph.isError)
    return (
      <p role="alert">
        图谱读取失败。
        <button
          className={styles.textButton}
          onClick={() => void graph.refetch()}
        >
          重试
        </button>
      </p>
    );
  if (!graph.data.triples.length)
    return (
      <p className={styles.empty}>
        {graph.data.indexed ? "暂无三元组" : "待重建索引"}
      </p>
    );
  return (
    <GraphCanvas
      data={graph.data}
      preferenceKey={`ndt-graph-colors:${owner}:${scope}:${doc.document_id}`}
      busy={busy}
      onRead={onRead}
    />
  );
}

function GraphDisplay(props: Parameters<typeof LoadedGraph>[0]) {
  const [visible, setVisible] = useState(false);
  return (
    <>
      <div className={styles.toolbar}>
        <button
          className={styles.button}
          aria-expanded={visible}
          aria-controls="knowledge-graph-display"
          onClick={() => setVisible(!visible)}
        >
          {visible ? "隐藏图谱" : "显示图谱"}
        </button>
      </div>
      <div id="knowledge-graph-display">
        {visible && <LoadedGraph {...props} />}
      </div>
    </>
  );
}

export function LibraryGraph({
  initialDocument,
  owner,
  scope,
  documents,
  active,
  revision,
  busy,
  onUpload,
  onRead,
}: {
  initialDocument?: string;
  owner: string;
  scope: Scope;
  documents: Document[];
  active: string | null;
  revision: number;
  busy: boolean;
  onUpload: () => void;
  onRead: (reference: Reference) => void;
}) {
  const files = documents.filter(
    (doc) => doc.method === "graph" && !doc.deleted,
  );
  const [selected, setSelected] = useState(initialDocument ?? "");
  const doc = files.find((item) => item.document_id === selected) ?? files[0];
  const identity = JSON.stringify([
    owner,
    scope,
    doc?.document_id,
    doc?.generation,
    revision,
  ]);
  return (
    <>
      <div className={styles.parameterHeading}>
        {doc && (
          <label className={`${styles.field} ${styles.graphSource}`}>
            <span>图谱资料</span>
            <select
              value={doc.document_id}
              onChange={(event) => {
                setSelected(event.target.value);
              }}
            >
              {files.map((item) => (
                <option key={item.document_id} value={item.document_id}>
                  {item.title} ·{" "}
                  {item.generation === active ? "已启用" : "待启用"}
                </option>
              ))}
            </select>
          </label>
        )}
        <button className={styles.primary} disabled={busy} onClick={onUpload}>
          添加图谱资料
        </button>
      </div>
      {!doc ? (
        <p className={styles.empty}>暂无图谱资料</p>
      ) : (
        <GraphDisplay
          key={identity}
          doc={doc}
          owner={owner}
          scope={scope}
          revision={revision}
          busy={busy}
          onRead={onRead}
        />
      )}
    </>
  );
}
