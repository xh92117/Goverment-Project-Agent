"use client";

import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";

import { createId } from "@/shared/lib/ids";

import {
  libraryApi,
  standardsCorpusPath,
  uploadStandardsCorpus,
  type Permissions,
  type StandardsCorpusCatalog,
  type StandardsCorpusDiff,
  type StandardsCorpusDiffSection,
  type StandardsCorpusDocument,
  type StandardsCorpusVersions,
} from "./library-api";
import { StandardsPublishedSearch } from "./standards-published-search";
import { CorpusLicenseEditor } from "./standards-update";

import styles from "./library-workspace.module.css";

const emptyRollback = "empty";
const changeLabels = {
  added: "新增",
  changed: "修改",
  removed: "删除",
  unchanged: "未变",
};
const newPermissions: Permissions = {
  authorization_source: "",
  store_full_text: false,
  display: false,
  snippets: false,
  export: false,
  external_model: false,
  external_embedding: false,
};
const editablePermissions = [
  ["store_full_text", "允许存储原文"],
  ["external_model", "允许智能体使用"],
  ["display", "允许页面展示"],
  ["snippets", "允许搜索展示条款片段"],
] as const;

function versionLabel(digest: string | null) {
  return digest ? digest.slice(0, 12) : "未启用";
}

function diffSummary(counts: StandardsCorpusDiffSection["counts"]) {
  return `新增 ${counts.added} · 修改 ${counts.changed} · 删除 ${counts.removed}`;
}

function CorpusDifference({
  title,
  section,
}: {
  title: string;
  section: StandardsCorpusDiffSection;
}) {
  const changes = Object.entries(section.by_standard).filter(
    ([, counts]) => counts.added || counts.changed || counts.removed,
  );
  return (
    <details>
      <summary>
        {title} · {diffSummary(section.counts)}
      </summary>
      {changes.length > 0 && (
        <ul>
          {changes.map(([number, counts]) => (
            <li key={number}>
              {number} · {diffSummary(counts)}
            </li>
          ))}
        </ul>
      )}
      {section.by_standard_truncated && <p>按标准统计仅显示前部分记录。</p>}
      {section.examples.length > 0 && (
        <table className={styles.table}>
          <thead>
            <tr>
              <th>变化</th>
              <th>标准</th>
              <th>位置</th>
            </tr>
          </thead>
          <tbody>
            {section.examples.map((item) => (
              <tr key={item.identity_sha256}>
                <td>{changeLabels[item.change]}</td>
                <td>{item.standard_id ?? "—"}</td>
                <td>{item.locator ?? item.record_key ?? item.kind}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {section.examples_truncated && (
        <p>差异明细仅显示前部分记录，统计包含全部变化。</p>
      )}
    </details>
  );
}

function CorpusPermissionForm({
  document,
  busy,
  onSave,
}: {
  document: StandardsCorpusDocument;
  busy: boolean;
  onSave: (permissions: Permissions) => void;
}) {
  const existing = document.policy?.permissions ?? newPermissions;
  const [permissions, setPermissions] = useState(existing);

  if (document.policy?.deleted) return <p>该版标准已停用。</p>;
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (permissions.authorization_source.trim())
      onSave({
        ...permissions,
        authorization_source: permissions.authorization_source.trim(),
      });
  }
  return (
    <form onSubmit={submit}>
      <fieldset disabled={busy} className={styles.parameterFields}>
        <label className={styles.field}>
          <span>授权来源</span>
          <input
            required
            maxLength={2000}
            value={permissions.authorization_source}
            onChange={(event) =>
              setPermissions({
                ...permissions,
                authorization_source: event.target.value,
              })
            }
          />
        </label>
        {editablePermissions.map(([field, label]) => (
          <label key={field} className={styles.check}>
            <input
              type="checkbox"
              checked={permissions[field]}
              onChange={(event) =>
                setPermissions({
                  ...permissions,
                  [field]: event.target.checked,
                })
              }
            />
            {label}
          </label>
        ))}
        <button
          type="submit"
          className={styles.button}
          disabled={!permissions.authorization_source.trim()}
        >
          保存标准许可
        </button>
      </fieldset>
    </form>
  );
}

export function LibraryStandardsUpdate({ owner }: { owner: string }) {
  const [file, setFile] = useState<File | null>(null);
  const [digest, setDigest] = useState("");
  const [candidate, setCandidate] = useState("");
  const [documentId, setDocumentId] = useState("");
  const [diff, setDiff] = useState<StandardsCorpusDiff | null>(null);
  const [requiresAcceptance, setRequiresAcceptance] = useState(false);
  const [rollback, setRollback] = useState("");
  const [pending, setPending] = useState("");
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const uploadInput = useRef<HTMLInputElement>(null);
  const controller = useRef<AbortController | null>(null);
  const running = useRef(false);
  const retry = useRef<{ identity: string; key: string } | null>(null);

  useEffect(() => {
    const lifetime = new AbortController();
    controller.current = lifetime;
    return () => lifetime.abort();
  }, []);

  const versions = useQuery({
    queryKey: ["ndt-standards-corpus-versions", owner, "public"],
    queryFn: ({ signal }) =>
      libraryApi<StandardsCorpusVersions>(
        "public",
        `${standardsCorpusPath}/versions`,
        undefined,
        undefined,
        signal,
      ),
    retry: false,
  });
  const state = versions.isError ? undefined : versions.data;
  const candidates =
    state?.staged.filter(
      (item) =>
        item !== state.active_digest &&
        !state.versions.some(
          (version) => version.digest === item && version.activated_at,
        ),
    ) ?? [];
  const selected = candidates.includes(candidate) ? candidate : "";
  const catalogPath = `${standardsCorpusPath}?sha256=${selected}`;
  const catalog = useQuery({
    queryKey: ["ndt-standards-corpus-catalog", owner, selected],
    queryFn: ({ signal }) =>
      libraryApi<StandardsCorpusCatalog>(
        "public",
        catalogPath,
        undefined,
        undefined,
        signal,
      ),
    enabled: Boolean(selected),
    retry: false,
    refetchOnWindowFocus: false,
  });
  const policyCatalog = catalog.isError ? undefined : catalog.data;
  const document = policyCatalog?.documents.find(
    (item) => item.document_id === documentId,
  );
  const accepted = state?.versions.find(
    (version) => version.digest === selected && version.accepted_at,
  );
  const comparable =
    diff?.candidate_digest === selected &&
    diff.base_digest === state?.active_digest;
  const canActivate =
    comparable &&
    !requiresAcceptance &&
    accepted?.preview_sha256 === diff.preview_id &&
    accepted.base_digest === state?.active_digest;
  const historical =
    state?.versions.filter(
      (version) =>
        version.activated_at && version.digest !== state.active_digest,
    ) ?? [];
  const rollbackDigest = rollback === emptyRollback ? null : rollback;
  const canRollback =
    rollback === emptyRollback
      ? Boolean(state?.can_rollback_to_empty)
      : historical.some((version) => version.digest === rollback);
  const expectedDigest = digest.trim().toLowerCase();

  function chooseCandidate(value: string) {
    setCandidate(value);
    setDiff(null);
    setRequiresAcceptance(false);
    setDocumentId("");
    retry.current = null;
  }

  async function run(
    label: string,
    action: (signal: AbortSignal) => Promise<void>,
  ) {
    const signal = controller.current?.signal;
    if (running.current || !signal || signal.aborted) return;
    running.current = true;
    setPending(label);
    setError("");
    setMessage("");
    try {
      await action(signal);
    } catch (failure) {
      if (!signal.aborted)
        setError(
          failure instanceof Error ? failure.message : "操作失败，请重试",
        );
    } finally {
      running.current = false;
      if (!signal.aborted) setPending("");
    }
  }

  async function write<T>(
    path: string,
    body: unknown,
    signal: AbortSignal,
    method = "POST",
  ) {
    const identity = method + path + JSON.stringify(body);
    const key =
      retry.current?.identity === identity ? retry.current.key : createId();
    retry.current = { identity, key };
    const result = await libraryApi<T>(
      "public",
      `${standardsCorpusPath}${path}`,
      body,
      key,
      signal,
      method,
    );
    if (signal.aborted)
      throw new DOMException("已离开标准库更新", "AbortError");
    retry.current = null;
    return result;
  }

  function savePublishedLicense(
    document: StandardsCorpusDocument,
    permissions: Permissions,
    deleted: boolean,
    revision: number,
  ) {
    void run("正在保存已发布许可…", async (signal) => {
      await write(
        `/${encodeURIComponent(document.document_id)}/policy`,
        { permissions, deleted, expected_version: revision },
        signal,
        "PATCH",
      );
      setRequiresAcceptance(true);
      setMessage(deleted ? "已撤销许可，变更已生效。" : "已发布许可已保存。");
      await versions.refetch();
      if (selected && !signal.aborted) await catalog.refetch();
    });
  }

  function upload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!file || !/^[a-f0-9]{64}$/.test(expectedDigest)) return;
    void run("正在上传并校验迁移包…", async (signal) => {
      const receipt = await uploadStandardsCorpus(file, expectedDigest, signal);
      if (signal.aborted) return;
      chooseCandidate(receipt.database_sha256);
      setFile(null);
      setDigest("");
      if (uploadInput.current) uploadInput.current.value = "";
      setMessage("迁移包已校验并暂存。");
      await versions.refetch();
    });
  }

  function switchVersion(action: "activate" | "rollback") {
    if (!state) return;
    const target = action === "activate" ? selected : rollbackDigest;
    if (action === "activate" ? !canActivate : !canRollback) return;
    const label = action === "activate" ? "启用" : "回退";
    const destination = target
      ? `版本 ${versionLabel(target)}`
      : "首次启用前的空库";
    if (!window.confirm(`确认将公共标准库${label}至${destination}？`)) return;
    void run(`正在${label}…`, async (signal) => {
      const receipt = await write<{ active_digest: string | null }>(
        `/${action}`,
        { candidate_digest: target, expected_version: state.revision },
        signal,
      );
      chooseCandidate("");
      setRollback("");
      setMessage(
        `公共标准库已${label} · ${versionLabel(receipt.active_digest)}`,
      );
      await versions.refetch();
    });
  }

  return (
    <section className={styles.panel} aria-busy={Boolean(pending)}>
      {versions.isPending && <p role="status">正在读取标准库版本…</p>}
      {state && (
        <p title={state.active_digest ?? undefined}>
          公共迁入标准库 · 当前版本 {versionLabel(state.active_digest)}
        </p>
      )}
      {versions.isError && (
        <p role="alert">无法读取版本 · {versions.error.message}</p>
      )}
      {error && <p role="alert">{error}</p>}
      {pending && <p role="status">{pending}</p>}
      {message && <p role="status">{message}</p>}
      <button
        type="button"
        className={styles.button}
        disabled={Boolean(pending) || versions.isFetching}
        onClick={() => void versions.refetch()}
      >
        刷新版本
      </button>

      {state?.active_digest && (
        <>
          <StandardsPublishedSearch
            key={`${state.active_digest}:${state.revision}`}
            owner={owner}
            digest={state.active_digest}
            revision={state.revision}
            busy={Boolean(pending)}
          />
          <CorpusLicenseEditor
            key={state.active_digest}
            owner={owner}
            revision={state.revision}
            activeDigest={state.active_digest}
            busy={Boolean(pending)}
            onSave={savePublishedLicense}
          />
        </>
      )}

      <form onSubmit={upload}>
        <h3>上传迁移包</h3>
        <fieldset
          disabled={Boolean(pending)}
          className={styles.parameterFields}
        >
          <label className={styles.field}>
            <span>标准库迁移 ZIP</span>
            <input
              ref={uploadInput}
              type="file"
              accept=".zip,application/zip"
              required
              onChange={(event) => setFile(event.target.files?.[0] ?? null)}
            />
          </label>
          <label className={styles.field}>
            <span>导出方提供的数据库 SHA-256</span>
            <input
              value={digest}
              required
              spellCheck={false}
              autoComplete="off"
              maxLength={64}
              onChange={(event) => setDigest(event.target.value)}
            />
          </label>
          <button
            type="submit"
            className={styles.primary}
            disabled={!file?.size || !/^[a-f0-9]{64}$/.test(expectedDigest)}
          >
            上传并暂存
          </button>
        </fieldset>
      </form>

      <h3>候选版本</h3>
      <label className={styles.field}>
        <span>已暂存版本</span>
        <select
          disabled={Boolean(pending) || !candidates.length}
          value={selected}
          onChange={(event) => chooseCandidate(event.target.value)}
        >
          <option value="">选择候选版本</option>
          {candidates.map((item) => (
            <option key={item} value={item}>
              {item}
            </option>
          ))}
        </select>
      </label>
      {selected && (
        <>
          <button
            type="button"
            className={styles.button}
            disabled={Boolean(pending)}
            onClick={() =>
              void run("正在比较标准库版本…", async (signal) => {
                const result = await libraryApi<StandardsCorpusDiff>(
                  "public",
                  `${standardsCorpusPath}/diff`,
                  { candidate_digest: selected },
                  undefined,
                  signal,
                );
                if (!signal.aborted) setDiff(result);
              })
            }
          >
            查看差异
          </button>
          {comparable && (
            <div>
              <p>
                比较版本 {versionLabel(diff.base_digest)} →{" "}
                {versionLabel(diff.candidate_digest)}
              </p>
              <CorpusDifference title="已发布内容" section={diff.published} />
              <CorpusDifference
                title="上游候选内容"
                section={diff.upstream_candidates}
              />
              <CorpusDifference title="包元数据" section={diff.metadata} />
            </div>
          )}
          {diff && !comparable && (
            <p role="status">活动版本已变化，请重新查看差异。</p>
          )}
          <details>
            <summary>候选版许可草稿</summary>
            {catalog.isPending && <p role="status">正在读取候选目录…</p>}
            {catalog.isError && (
              <>
                <p role="alert">{catalog.error.message}</p>
                <button
                  type="button"
                  className={styles.button}
                  disabled={Boolean(pending)}
                  onClick={() => void catalog.refetch()}
                >
                  重新读取许可
                </button>
              </>
            )}
            {policyCatalog && (
              <label className={styles.field}>
                <span>候选标准</span>
                <select
                  disabled={Boolean(pending)}
                  value={documentId}
                  onChange={(event) => setDocumentId(event.target.value)}
                >
                  <option value="">选择标准登记许可</option>
                  {policyCatalog.documents.map((item) => (
                    <option key={item.document_id} value={item.document_id}>
                      {item.standard_id} · {item.title}
                      {item.policy ? "" : " · 未登记许可"}
                    </option>
                  ))}
                </select>
              </label>
            )}
            {policyCatalog && document && (
              <CorpusPermissionForm
                key={`${document.document_id}:${policyCatalog.revision}`}
                document={document}
                busy={Boolean(pending)}
                onSave={(permissions) =>
                  void run("正在保存许可…", async (signal) => {
                    await write(
                      `/${document.document_id}/policy?sha256=${selected}`,
                      {
                        permissions,
                        deleted: document.policy?.deleted ?? false,
                        expected_version: policyCatalog.revision,
                      },
                      signal,
                      "PATCH",
                    );
                    setRequiresAcceptance(true);
                    setMessage("标准许可已保存。");
                    await Promise.all([catalog.refetch(), versions.refetch()]);
                  })
                }
              />
            )}
          </details>
          <div className={styles.toolbar}>
            <button
              type="button"
              className={styles.button}
              disabled={Boolean(pending) || !comparable}
              onClick={() =>
                void run("正在构建候选索引…", async (signal) => {
                  const result = await write<{ vectors: number }>(
                    "/index",
                    { candidate_digest: selected },
                    signal,
                  );
                  setRequiresAcceptance(true);
                  setMessage(`候选索引已构建 · ${result.vectors} 条向量`);
                })
              }
            >
              构建索引
            </button>
            <button
              type="button"
              className={styles.button}
              disabled={Boolean(pending) || !state || !comparable}
              onClick={() => {
                if (!state || !comparable) return;
                void run("正在验收候选版本…", async (signal) => {
                  await write(
                    "/accept",
                    {
                      candidate_digest: selected,
                      preview_sha256: diff.preview_id,
                      expected_version: state.revision,
                    },
                    signal,
                  );
                  setRequiresAcceptance(false);
                  setMessage("候选版本已验收，等待启用确认。");
                  await versions.refetch();
                });
              }}
            >
              验收候选
            </button>
            <button
              type="button"
              className={styles.primary}
              disabled={Boolean(pending) || !canActivate}
              onClick={() => switchVersion("activate")}
            >
              确认启用
            </button>
          </div>
        </>
      )}

      <h3>回退</h3>
      <label className={styles.field}>
        <span>回退目标</span>
        <select
          disabled={
            Boolean(pending) ||
            (!historical.length && !state?.can_rollback_to_empty)
          }
          value={canRollback ? rollback : ""}
          onChange={(event) => setRollback(event.target.value)}
        >
          <option value="">选择曾启用的版本</option>
          {historical.map((version) => (
            <option key={version.digest} value={version.digest}>
              {version.digest}
            </option>
          ))}
          {state?.can_rollback_to_empty && (
            <option value={emptyRollback}>首次启用前的空库</option>
          )}
        </select>
      </label>
      <button
        type="button"
        className={styles.button}
        disabled={Boolean(pending) || !canRollback}
        onClick={() => switchVersion("rollback")}
      >
        确认回退
      </button>
    </section>
  );
}
