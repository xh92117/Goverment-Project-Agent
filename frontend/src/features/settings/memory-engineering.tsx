"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { RefreshCwIcon } from "lucide-react";
import { useState } from "react";

import { AUTH_STATE_QUERY_KEY } from "@/features/auth/auth-gate";
import { probeAuthState } from "@/features/auth/route-policy";
import { apiJson, jsonBody } from "@/shared/api/client";

type Flags = Record<
  | "archive_enabled"
  | "recall_enabled"
  | "lifecycle_enabled"
  | "extraction_enabled"
  | "distillation_enabled"
  | "shadow_recall",
  boolean
>;
type Config = {
  enabled: boolean;
  injection_enabled: boolean;
  engineering: Flags;
};
type Candidate = {
  memory_id?: string | null;
  expected_revision: number;
  type: string;
  content: string;
  batch_id: string;
  message_id: string;
  quote: string;
};
type Job = {
  job_id: string;
  kind: string;
  state: string;
  reason?: string;
  generation: number;
  attempts: number;
  manifest: { batches: { batch_id: string; content_hash: string }[] };
  candidate?: { candidates: Candidate[] };
  usage: { tokens: unknown; status: string }[];
};
type Status = {
  active: number;
  dormant: number;
  archived_batches: number;
  successful_batches: number;
  tasks: {
    logical_task_id: string;
    thread_id: string;
    memory_mode: string;
    archive_status: string;
    recovery_available: boolean;
  }[];
  jobs: Job[];
  changes: {
    change_id: string;
    memory_id: string;
    revision: number;
    current_revision: number | null;
    content: string;
    confirmation: string;
  }[];
};

const labels: Record<string, string> = {
  pending: "等待整理",
  running: "整理中",
  retry_wait: "等待重试",
  waiting_budget: "等待可用额度",
  needs_review: "需要复核",
  dead_letter: "重试已耗尽",
  succeeded: "整理完成",
  cancelled: "已终止",
  saved: "原文已保存",
  delayed: "原文尚未归档",
  disabled: "未新增记忆",
  input_limit: "输入过长，已暂停",
  ready: "正常",
  archive_delayed: "归档延迟",
  read_only: "本轮只读",
  blocked: "已暂停",
};
const reasons: Record<string, string> = {
  source_forged: "候选引用未通过原文校验",
  VERSION_CONFLICT: "记忆版本已变化",
  invalid_confirmation: "候选试图改写确认事实",
  invalid_candidate: "候选格式未通过校验",
  safety_termination: "模型安全终止",
  background_input_too_large: "整理材料超过输入额度",
  attempts_exhausted: "自动重试已耗尽",
  temporary_failure: "模型服务暂不可用",
  invalid_json: "模型未返回有效候选",
  human_rejected: "已人工拒绝",
  source_deleted: "来源已删除",
  daily_budget_exhausted: "今日整理额度已用完",
};

export function MemoryEngineering() {
  const client = useQueryClient();
  const auth = useQuery({
    queryKey: AUTH_STATE_QUERY_KEY,
    queryFn: probeAuthState,
  });
  const owner = auth.data?.kind === "authenticated" ? auth.data.user.id : "";
  const base = "/api/memory/engineering";
  const config = useQuery({
    queryKey: ["memory-engineering", owner, "config"],
    queryFn: ({ signal }) => apiJson<Config>(`${base}/config`, { signal }),
    enabled: Boolean(owner),
    retry: false,
  });
  const scopes = useQuery({
    queryKey: ["memory-engineering", owner, "scopes"],
    queryFn: ({ signal }) =>
      apiJson<{
        items: { scope_id: string; thread_id: string; label: string }[];
      }>(`${base}/scopes`, { signal }),
    enabled: Boolean(owner),
    retry: false,
  });
  const [selected, setSelected] = useState("");
  const selectedScope =
    scopes.data?.items.find((item) => item.scope_id === selected) ??
    scopes.data?.items[0];
  const patch = useMutation({
    mutationFn: (
      changes: Partial<Flags> & {
        enabled?: boolean;
        injection_enabled?: boolean;
      },
    ) =>
      apiJson<Config>(`${base}/config`, {
        method: "PATCH",
        body: jsonBody(changes),
      }),
    onSuccess: async () => {
      await client.invalidateQueries({
        queryKey: ["memory-engineering", owner],
      });
      await client.invalidateQueries({ queryKey: ["memory-config"] });
    },
  });
  const controls: { key: keyof Flags; label: string }[] = [
    { key: "archive_enabled", label: "可靠原文归档" },
    { key: "recall_enabled", label: "按需召回" },
    { key: "lifecycle_enabled", label: "低频记忆休眠" },
    { key: "extraction_enabled", label: "后台记忆抽取" },
    { key: "distillation_enabled", label: "增量梦境整理" },
    { key: "shadow_recall", label: "仅记录召回结果" },
  ];
  return (
    <section aria-labelledby="memory-engineering-title">
      <h3 className="sc-title small" id="memory-engineering-title">
        上下文与项目记忆
      </h3>
      {config.isPending && <p role="status">正在读取记忆设置…</p>}
      {(config.error ?? scopes.error ?? patch.error) && (
        <p role="alert">
          {(config.error ?? scopes.error ?? patch.error)?.message}{" "}
          <button
            type="button"
            className="ghost-btn"
            onClick={() => {
              void config.refetch();
              void scopes.refetch();
            }}
          >
            重新读取
          </button>
        </p>
      )}
      {config.data && (
        <div className="provider-list">
          <label className="provider-row">
            <span>新增记忆</span>
            <input
              type="checkbox"
              checked={config.data.enabled}
              disabled={patch.isPending}
              onChange={(event) =>
                patch.mutate({ enabled: event.target.checked })
              }
            />
          </label>
          <label className="provider-row">
            <span>读取已有记忆</span>
            <input
              type="checkbox"
              checked={config.data.injection_enabled}
              disabled={patch.isPending}
              onChange={(event) =>
                patch.mutate({ injection_enabled: event.target.checked })
              }
            />
          </label>
          {!config.data.enabled && config.data.injection_enabled && (
            <p role="status">仅召回已有记忆，本轮不会新增记忆。</p>
          )}
          {controls.map(({ key, label }) => (
            <label className="provider-row" key={key}>
              <span>{label}</span>
              <input
                type="checkbox"
                checked={config.data.engineering[key]}
                disabled={patch.isPending}
                onChange={(event) => {
                  const enabled = event.target.checked;
                  patch.mutate(
                    key === "archive_enabled" && !enabled
                      ? {
                          archive_enabled: false,
                          recall_enabled: false,
                          lifecycle_enabled: false,
                          extraction_enabled: false,
                          distillation_enabled: false,
                        }
                      : {
                          [key]: enabled,
                          ...(key !== "archive_enabled" &&
                          key !== "shadow_recall" &&
                          enabled
                            ? { archive_enabled: true }
                            : {}),
                        },
                  );
                }}
              />
            </label>
          ))}
        </div>
      )}
      {scopes.data && !scopes.data.items.length && (
        <p>开始一次启用归档的对话后，可在这里查看保存和整理状态。</p>
      )}
      {selectedScope && (
        <>
          <label>
            查看记忆范围
            <select
              value={selectedScope.scope_id}
              onChange={(event) => setSelected(event.target.value)}
            >
              {scopes.data?.items.map((item) => (
                <option value={item.scope_id} key={item.scope_id}>
                  {item.label}
                </option>
              ))}
            </select>
          </label>
          <ScopeStatus
            key={`${owner}:${selectedScope.thread_id}`}
            owner={owner}
            thread={selectedScope.thread_id}
            dreamEnabled={Boolean(
              config.data?.enabled &&
              config.data?.engineering.distillation_enabled,
            )}
          />
        </>
      )}
    </section>
  );
}

function ScopeStatus({
  owner,
  thread,
  dreamEnabled,
}: {
  owner: string;
  thread: string;
  dreamEnabled: boolean;
}) {
  const client = useQueryClient();
  const base = `/api/memory/engineering/threads/${encodeURIComponent(thread)}`;
  const key = ["memory-engineering", owner, "status", thread];
  const status = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => apiJson<Status>(`${base}/status`, { signal }),
    retry: false,
  });
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [notice, setNotice] = useState("");
  const operation = useMutation({
    mutationFn: ({ path, body }: { path: string; body?: unknown }) =>
      apiJson<unknown>(path, { method: "POST", body: jsonBody(body ?? {}) }),
    onSuccess: async () => {
      setNotice("操作已提交，状态已刷新。");
      await client.invalidateQueries({ queryKey: key });
    },
  });
  return (
    <div>
      <div className="provider-row">
        <strong>保存与整理状态</strong>
        <button
          type="button"
          className="ghost-btn"
          disabled={status.isFetching}
          onClick={() => void status.refetch()}
        >
          <RefreshCwIcon size={14} />
          刷新
        </button>
      </div>
      {status.isPending && <p role="status">正在读取状态…</p>}
      {(status.error ?? operation.error) && (
        <p role="alert">{(status.error ?? operation.error)?.message}</p>
      )}
      {notice && <p role="status">{notice}</p>}
      {status.data && (
        <>
          <p>
            原文 {status.data.archived_batches} 批 · 已整理{" "}
            {status.data.successful_batches} 批 · 活跃 {status.data.active} 条 ·
            休眠 {status.data.dormant} 条
          </p>
          {status.data.tasks
            .filter((task) =>
              ["delayed", "input_limit"].includes(task.archive_status),
            )
            .map((task) => (
              <div className="provider-row" key={task.logical_task_id}>
                <span>{labels[task.archive_status]}；历史材料保留</span>
                {task.recovery_available && (
                  <button
                    type="button"
                    className="ghost-btn"
                    disabled={operation.isPending}
                    onClick={() =>
                      operation.mutate({
                        path: `/api/memory/engineering/threads/${encodeURIComponent(task.thread_id)}/tasks/${encodeURIComponent(task.logical_task_id)}/retry-archive`,
                      })
                    }
                  >
                    重试归档
                  </button>
                )}
              </div>
            ))}
          <button
            type="button"
            className="ghost-btn"
            disabled={!dreamEnabled || operation.isPending}
            onClick={() => operation.mutate({ path: `${base}/dream` })}
          >
            开始增量整理
          </button>
          {!status.data.jobs.length && (
            <p>原文保存后，后台整理任务会显示在这里。</p>
          )}
          {status.data.jobs.map((job, index) => (
            <details key={job.job_id}>
              <summary>
                {job.kind === "dream" ? "增量整理" : "记忆抽取"} {index + 1} ·{" "}
                {labels[job.state] ?? "等待处理"}
              </summary>
              {job.reason && (
                <p>{reasons[job.reason] ?? "需要重新核验来源或处理条件"}</p>
              )}
              <p>
                已尝试 {job.attempts} 次；
                {job.usage.some((usage) => usage.tokens === null)
                  ? "部分模型用量未知"
                  : "模型用量已记录"}
              </p>
              {job.candidate?.candidates.map((candidate, candidateIndex) => (
                <div key={candidateIndex}>
                  <label className="form-row">
                    <span className="form-label">候选记忆</span>
                    <textarea
                      className="form-textarea"
                      rows={3}
                      value={
                        drafts[`${job.job_id}:${candidateIndex}`] ??
                        candidate.content
                      }
                      onChange={(event) =>
                        setDrafts({
                          ...drafts,
                          [`${job.job_id}:${candidateIndex}`]:
                            event.target.value,
                        })
                      }
                    />
                  </label>
                  <p>候选引用（待核验）：{candidate.quote}</p>
                  <CandidateSource
                    key={`${job.job_id}:${candidateIndex}`}
                    base={base}
                    candidate={candidate}
                    contentHash={
                      job.manifest.batches.find(
                        (batch) => batch.batch_id === candidate.batch_id,
                      )?.content_hash
                    }
                  />
                </div>
              ))}
              {[
                "needs_review",
                "dead_letter",
                "retry_wait",
                "waiting_budget",
              ].includes(job.state) && (
                <div className="provider-row">
                  <button
                    type="button"
                    className="ghost-btn"
                    disabled={operation.isPending}
                    onClick={() =>
                      operation.mutate({
                        path: `${base}/jobs/${encodeURIComponent(job.job_id)}/decision`,
                        body: { reject: false },
                      })
                    }
                  >
                    重试整理
                  </button>
                  <button
                    type="button"
                    className="ghost-btn"
                    disabled={operation.isPending}
                    onClick={() =>
                      operation.mutate({
                        path: `${base}/jobs/${encodeURIComponent(job.job_id)}/decision`,
                        body: { reject: true },
                      })
                    }
                  >
                    拒绝候选
                  </button>
                  {job.candidate &&
                    ["needs_review", "dead_letter"].includes(job.state) && (
                      <button
                        type="button"
                        className="ghost-btn"
                        disabled={operation.isPending}
                        onClick={() =>
                          operation.mutate({
                            path: `${base}/jobs/${encodeURIComponent(job.job_id)}/decision`,
                            body: {
                              expected_generation: job.generation,
                              candidates: {
                                candidates: job.candidate!.candidates.map(
                                  (candidate, candidateIndex) => ({
                                    ...candidate,
                                    content:
                                      drafts[
                                        `${job.job_id}:${candidateIndex}`
                                      ] ?? candidate.content,
                                    expected_revision: candidate.memory_id
                                      ? (status.data.changes.find(
                                          (change) =>
                                            change.memory_id ===
                                            candidate.memory_id,
                                        )?.current_revision ??
                                        candidate.expected_revision)
                                      : 0,
                                  }),
                                ),
                              },
                            },
                          })
                        }
                      >
                        提交修订候选
                      </button>
                    )}
                </div>
              )}
            </details>
          ))}
          <details>
            <summary>记忆版本与恢复</summary>
            {status.data.changes.map((change) => (
              <div key={change.change_id}>
                <p>{change.content}</p>
                <div className="provider-row">
                  <span>
                    版本 {change.revision} ·{" "}
                    {change.confirmation === "confirmed"
                      ? "已确认背景"
                      : "待核验"}
                  </span>
                  <button
                    type="button"
                    className="ghost-btn"
                    disabled={operation.isPending || !change.current_revision}
                    onClick={() =>
                      operation.mutate({
                        path: `${base}/rollback`,
                        body: {
                          change_id: change.change_id,
                          expected_revision: change.current_revision,
                        },
                      })
                    }
                  >
                    恢复变更前内容
                  </button>
                </div>
              </div>
            ))}
          </details>
        </>
      )}
    </div>
  );
}

function CandidateSource({
  base,
  candidate,
  contentHash,
}: {
  base: string;
  candidate: Candidate;
  contentHash?: string;
}) {
  const original = useMutation({
    mutationFn: async () => {
      if (!contentHash) throw new Error("来源批次不在本次整理范围内。");
      let offset = 0;
      for (;;) {
        const response = await apiJson<{
          ok: boolean;
          error?: { message: string };
          data?: {
            messages: { message_id: string; content: unknown }[];
            has_more: boolean;
            next_message_offset: number | null;
          };
        }>(`${base}/get`, {
          method: "POST",
          body: jsonBody({
            api_version: "memory.v1",
            target_type: "archive_batch",
            batch_id: candidate.batch_id,
            expected_content_hash: contentHash,
            message_offset: offset,
            message_limit: 20,
            max_output_tokens: 4096,
          }),
        });
        if (!response.ok || !response.data)
          throw new Error(response.error?.message ?? "来源暂不可读取。");
        const message = response.data.messages.find(
          (item) => item.message_id === candidate.message_id,
        );
        if (message)
          return typeof message.content === "string"
            ? message.content
            : JSON.stringify(message.content);
        const next = response.data.next_message_offset;
        if (!response.data.has_more || next === null || next <= offset)
          throw new Error("原文中找不到候选引用的消息。");
        offset = next;
      }
    },
  });
  return (
    <div>
      <button
        type="button"
        className="ghost-btn"
        disabled={original.isPending || !contentHash}
        onClick={() => original.mutate()}
      >
        {original.isPending ? "正在读取原文…" : "核对原文"}
      </button>
      {original.error && <p role="alert">{original.error.message}</p>}
      {original.data && (
        <p className="break-words whitespace-pre-wrap">{original.data}</p>
      )}
    </div>
  );
}
