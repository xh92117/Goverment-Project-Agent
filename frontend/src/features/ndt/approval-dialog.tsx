"use client";

import { X } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import type { ExecutionApproval } from "@/features/chat/api";
import { createId } from "@/shared/lib/ids";

import { useApprovalNotification } from "./approval-notifications";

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
  useApprovalNotification(approval, () => {
    if (dialog.current && !dialog.current.open) dialog.current.showModal();
  });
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
            <details>
              <summary>查看任务进展</summary>
              <p>{approval.summary}</p>
            </details>
          )}
          <div>
            <strong>待执行操作</strong>
            <p>{approval.operation}</p>
          </div>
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
