"use client";

import { X } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import type { ExecutionApproval } from "@/features/chat/api";
import { createId } from "@/shared/lib/ids";

import styles from "./agentic.module.css";

export function ApprovalDialog({
  approval,
  count,
  onDecision,
}: {
  approval: ExecutionApproval;
  count: number;
  onDecision: (
    option: string,
    instruction: string,
    key: string,
  ) => Promise<void>;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [option, setOption] = useState("");
  const [instruction, setInstruction] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const retry = useRef<{ input: string; key: string } | null>(null);
  const active = useRef(approval.approval_id);
  active.current = approval.approval_id;
  useEffect(() => {
    setOption("");
    setInstruction("");
    setError("");
    retry.current = null;
    const node = dialog.current;
    node?.showModal();
    return () => node?.close();
  }, [approval.approval_id, approval.revision]);

  async function confirm() {
    if (submitting || !option || (option === "adjust" && !instruction.trim()))
      return;
    const value = option === "adjust" ? instruction.trim() : "";
    const input = JSON.stringify([
      approval.approval_id,
      approval.revision,
      option,
      value,
    ]);
    setSubmitting(true);
    setError("");
    try {
      if (retry.current?.input !== input)
        retry.current = { input, key: createId() };
      await onDecision(option, value, retry.current.key);
      if (active.current === approval.approval_id) dialog.current?.close();
    } catch (caught) {
      setError(`${String(caught)}。提交结果尚未确认，可用原选项重试。`);
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <>
      <div className={styles.approvalCard} role="status">
        <strong>等待你的授权{count > 1 ? `（还有 ${count} 项）` : ""}</strong>
        <span>{approval.reason}</span>
        <button type="button" onClick={() => dialog.current?.showModal()}>
          查看并选择
        </button>
      </div>
      <dialog
        ref={dialog}
        className={styles.dialog}
        aria-labelledby="approval-title"
        onCancel={(event) => {
          if (submitting) event.preventDefault();
        }}
      >
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void confirm();
          }}
        >
          <header>
            <h2 id="approval-title">确认下一阶段</h2>
            <button
              type="button"
              disabled={submitting}
              aria-label="关闭授权窗口"
              onClick={() => dialog.current?.close()}
            >
              <X size={18} />
            </button>
          </header>
          <p>{approval.reason}</p>
          {approval.summary && (
            <div>
              <strong>已有结果</strong>
              <p>{approval.summary}</p>
            </div>
          )}
          <div>
            <strong>待执行操作</strong>
            <p>{approval.operation}</p>
          </div>
          {!!approval.tools?.length && (
            <p>
              工具范围：
              {approval.tools
                .map(
                  (name) =>
                    ({
                      web_search: "公开搜索",
                      web_fetch: "网页读取",
                      ndt_action: "项目与专家工具",
                      research_review: "证据复核",
                      ask_clarification: "澄清问题",
                    })[name] ?? name,
                )
                .join("、")}
            </p>
          )}
          {!!approval.resources.length && (
            <div>
              <strong>资源范围</strong>
              <ul>
                {approval.resources.map((resource, index) => (
                  <li key={index}>{resource}</li>
                ))}
              </ul>
            </div>
          )}
          {approval.preview && (
            <details>
              <summary>查看操作内容</summary>
              <pre className={styles.approvalPreview}>{approval.preview}</pre>
            </details>
          )}
          {approval.budget && (
            <p>
              本阶段最多 {approval.budget.phase_tool_calls ?? 0} 次工具调用
              {approval.budget.phase_model_calls !== undefined &&
                `、${approval.budget.phase_model_calls} 次模型调用`}
              。
              {approval.budget.seconds_remaining !== undefined &&
                `请求剩余执行时间 ${approval.budget.seconds_remaining} 秒。`}
            </p>
          )}
          <fieldset className={styles.approvalOptions} disabled={submitting}>
            <legend>选择执行方式</legend>
            {approval.options.map((item) => (
              <label key={item.id}>
                <input
                  type="radio"
                  name="approval-option"
                  value={item.id}
                  checked={option === item.id}
                  onChange={() => setOption(item.id)}
                />
                <span>
                  <strong>{item.label}</strong>
                  <small>{item.description}</small>
                </span>
              </label>
            ))}
          </fieldset>
          {option === "adjust" && (
            <label>
              调整要求
              <textarea
                value={instruction}
                maxLength={4000}
                disabled={submitting}
                required
                onChange={(event) => setInstruction(event.target.value)}
              />
            </label>
          )}
          {error && <p role="alert">{error}</p>}
          <footer>
            <button
              type="button"
              disabled={submitting}
              onClick={() => dialog.current?.close()}
            >
              暂不处理
            </button>
            <button
              className={styles.primaryButton}
              disabled={
                submitting ||
                !option ||
                (option === "adjust" && !instruction.trim())
              }
            >
              {submitting ? "正在提交…" : "确认选择"}
            </button>
          </footer>
        </form>
      </dialog>
    </>
  );
}
