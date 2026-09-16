"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { apiJson, jsonBody } from "@/shared/api/client";

import type {
  NdtDeliverable,
  NdtDeliverableKind,
  NdtDeliverableVersion,
} from "./api";
import { useNdtQuery, useNdtScope } from "./hooks";
import {
  createCandidate,
  deliverablePath,
  exportDraft,
  ndtKey,
  projectPath,
  reviewDraft,
  type Readiness,
} from "./workbench-api";

import styles from "./workbench.module.css";

export function Deliverables({
  owner,
  project,
  kind,
  filterKind = false,
}: {
  owner: string;
  project: string;
  kind: NdtDeliverableKind;
  filterKind?: boolean;
}) {
  const prefix = [...ndtKey(owner, project), "deliverables"];
  const items = useNdtQuery<NdtDeliverable[]>(
    prefix,
    `${projectPath(project)}/deliverables`,
  );
  const [selected, setSelected] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [keyword, setKeyword] = useState("");
  const filtered = items.data?.filter(
    (item) =>
      (!filterKind || item.kind === kind) &&
      item.title.includes(keyword.trim()),
  );
  const signal = useNdtScope(owner, `${project}:deliverables`);
  async function create() {
    const current = signal();
    setBusy(true);
    setError("");
    try {
      const item = await createCandidate(
        project,
        kind,
        crypto.randomUUID(),
        current,
      );
      if (!current.aborted) {
        await items.refetch();
        setSelected(item.deliverable_id);
      }
    } catch (caught) {
      if (!current.aborted) setError(String(caught));
    } finally {
      if (!current.aborted) setBusy(false);
    }
  }
  return (
    <div>
      <button onClick={() => void create()} disabled={busy}>
        {busy ? "生成中…" : `生成候选${kind === "plan" ? "方案" : "报告"}`}
      </button>
      {items.isPending && <p role="status">正在读取成果…</p>}
      {(error || items.error) && (
        <p role="alert">
          {error || String(items.error)}{" "}
          <button onClick={() => void items.refetch()}>重新读取</button>
        </p>
      )}
      {filterKind && (
        <div className={styles.datasetControls}>
          <input
            aria-label="搜索成果"
            placeholder="搜索成果名称"
            value={keyword}
            onChange={(e) => setKeyword(e.target.value)}
          />
          <span>{filtered?.length ?? 0} 项成果</span>
        </div>
      )}
      {items.data?.length === 0 && <p>此项目还没有方案或报告。</p>}
      {!!items.data?.length && filtered?.length === 0 && (
        <p>没有匹配的成果。</p>
      )}
      <div className={styles.tableWrap}>
        <table className={styles.table}>
          <thead>
            <tr>
              <th>成果名称</th>
              <th>类型 / 版本</th>
            </tr>
          </thead>
          <tbody>
            {filtered?.map((item) => (
              <tr key={item.deliverable_id}>
                <td>
                  <button
                    aria-pressed={selected === item.deliverable_id}
                    onClick={() => setSelected(item.deliverable_id)}
                  >
                    {item.title}
                  </button>
                </td>
                <td>
                  {" "}
                  {item.kind === "plan" ? "方案" : "报告"} · 草稿 · 修订{" "}
                  {item.version}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {selected &&
        items.data?.some((item) => item.deliverable_id === selected) && (
          <Draft
            key={selected}
            owner={owner}
            project={project}
            value={selected}
          />
        )}
    </div>
  );
}

function Draft({
  owner,
  project,
  value,
}: {
  owner: string;
  project: string;
  value: string;
}) {
  const client = useQueryClient();
  const prefix = [...ndtKey(owner, project), "deliverables"];
  const head = useNdtQuery<NdtDeliverable>(
    [...prefix, value],
    deliverablePath(value),
  );
  const versions = useNdtQuery<NdtDeliverableVersion[]>(
    [...prefix, value, "versions"],
    `${deliverablePath(value)}/versions`,
  );
  const readiness = useNdtQuery<Readiness>(
    [...prefix, value, "readiness"],
    `${deliverablePath(value)}/readiness`,
  );
  const [versionId, setVersionId] = useState("");
  const [edit, setEdit] = useState<{
    title: string;
    content: string;
    revision: number;
  } | null>(null);
  const [findings, setFindings] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const signal = useNdtScope(owner, `${project}:draft:${value}`);
  const version = versions.data?.find(
    (item) => item.version_id === (versionId || readiness.data?.version_id),
  );
  const current = version?.version_id === readiness.data?.version_id;
  async function act(operation: "save" | "review" | "md" | "docx") {
    if (!head.data || !version || !readiness.data) return;
    const active = signal();
    setBusy(true);
    setError("");
    setNotice("");
    try {
      if (operation === "save" && edit) {
        await apiJson<NdtDeliverable>(deliverablePath(value), {
          method: "PATCH",
          signal: active,
          headers: { "Idempotency-Key": crypto.randomUUID() },
          body: jsonBody({
            title: edit.title,
            content: edit.content,
            expected_version: edit.revision,
          }),
        });
        if (!active.aborted) {
          setEdit(null);
          setVersionId("");
          setNotice("已保存新正文版本，需重新复核。");
        }
      } else if (operation === "review") {
        await reviewDraft(
          value,
          {
            expected_version: readiness.data.version,
            version_id: version.version_id,
            content_hash: version.content_hash,
            findings: findings.trim(),
          },
          crypto.randomUUID(),
          active,
        );
        if (!active.aborted) {
          setFindings("");
          setNotice("本人复核意见已记录，成果仍为草稿。");
        }
      } else if (operation === "md" || operation === "docx") {
        const blob = await exportDraft(
          value,
          version.version_id,
          operation,
          active,
        );
        if (!active.aborted) {
          const url = URL.createObjectURL(blob);
          const link = document.createElement("a");
          link.href = url;
          link.download = `NDT-${version.version_id}.${operation}`;
          link.click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
          setNotice(`已下载正文版本 ${version.version} 的草稿。`);
        }
      }
      if (!active.aborted) await client.invalidateQueries({ queryKey: prefix });
    } catch (caught) {
      if (!active.aborted)
        setError(`${String(caught)}。版本冲突时请先取消编辑并重新读取。`);
    } finally {
      if (!active.aborted) setBusy(false);
    }
  }
  const loadError = head.error ?? versions.error ?? readiness.error;
  return (
    <section aria-label="成果版本详情">
      {(head.isPending || versions.isPending || readiness.isPending) && (
        <p role="status">正在读取版本…</p>
      )}
      {(loadError ?? error) && (
        <p role="alert">
          {String(loadError ?? error)}{" "}
          <button
            disabled={busy}
            onClick={() => {
              setEdit(null);
              void client.invalidateQueries({ queryKey: prefix });
            }}
          >
            重新读取
          </button>
        </p>
      )}
      {notice && <p role="status">{notice}</p>}
      {head.data && readiness.data && (
        <>
          <label>
            正文版本
            <select
              value={version?.version_id ?? ""}
              disabled={busy || !!edit}
              onChange={(e) => setVersionId(e.target.value)}
            >
              {versions.data?.map((item) => (
                <option key={item.version_id} value={item.version_id}>
                  版本 {item.version} ·{" "}
                  {new Date(item.created_at).toLocaleString()}
                </option>
              ))}
            </select>
          </label>
          {version && (
            <>
              {edit ? (
                <>
                  <label>
                    标题
                    <input
                      value={edit.title}
                      maxLength={200}
                      onChange={(e) =>
                        setEdit({ ...edit, title: e.target.value })
                      }
                    />
                  </label>
                  <label>
                    草稿正文
                    <textarea
                      rows={15}
                      value={edit.content}
                      onChange={(e) =>
                        setEdit({ ...edit, content: e.target.value })
                      }
                    />
                  </label>
                  <button
                    disabled={busy || !edit.title.trim()}
                    onClick={() => void act("save")}
                  >
                    保存新版本
                  </button>
                  <button disabled={busy} onClick={() => setEdit(null)}>
                    取消编辑
                  </button>
                </>
              ) : (
                <>
                  <pre>{version.content}</pre>
                  {current && (
                    <button
                      disabled={busy}
                      onClick={() =>
                        setEdit({
                          title: head.data.title,
                          content: version.content,
                          revision: head.data.version,
                        })
                      }
                    >
                      编辑当前草稿
                    </button>
                  )}
                </>
              )}
              <details>
                <summary>版本来源</summary>
                <p>正文版本 ID：{version.version_id}</p>
                <p>内容 SHA256：{version.content_hash}</p>
              </details>
              <button disabled={busy || !!edit} onClick={() => void act("md")}>
                下载 Markdown 草稿
              </button>
              <button
                disabled={busy || !!edit}
                onClick={() => void act("docx")}
              >
                下载 Word 草稿
              </button>
              {current && !edit && (
                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    void act("review");
                  }}
                >
                  <label>
                    本人复核意见
                    <textarea
                      rows={3}
                      value={findings}
                      required
                      onChange={(e) => setFindings(e.target.value)}
                    />
                  </label>
                  <button disabled={busy || !findings.trim()}>
                    记录复核意见
                  </button>
                </form>
              )}
            </>
          )}
          <details>
            <summary>复核记录（{readiness.data.reviews.length}）</summary>
            <ul>
              {readiness.data.reviews.map((review) => (
                <li key={review.review_id}>
                  {readiness.data.current_reviews.includes(review.review_id)
                    ? "当前版本"
                    : "历史版本"}{" "}
                  · {review.reviewer_id} ·{" "}
                  {new Date(review.created_at).toLocaleString()}
                  <p>{review.findings}</p>
                </li>
              ))}
            </ul>
          </details>
          <p>批准与定稿暂不可用：</p>
          <ul>
            {readiness.data.blockers.map((blocker) => (
              <li key={blocker}>{blocker}</li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}
