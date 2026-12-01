"use client";

import { ShieldCheck } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";

import { toolLabel, type ExecutionApproval } from "@/features/chat/api";
import { ApiError } from "@/shared/api/client";
import { createId } from "@/shared/lib/ids";

import { useApprovalNotification } from "./approval-notifications";

import shell from "./agentic.module.css";
import styles from "./approval-card.module.css";

const approvalTitles = { stage: "确认任务续行", budget: "确认追加工具额度", operation: "确认执行操作" };

export function ApprovalDialog({
  approval: first,
  pending = [],
  count,
  onDecision,
  disabled = false,
}: {
  approval: ExecutionApproval;
  pending?: ExecutionApproval[];
  count: number;
  disabled?: boolean;
  onDecision: (
    option: string,
    instruction: string,
    key: string,
    approval?: ExecutionApproval,
  ) => Promise<void>;
}) {
  const [selected, setSelected] = useState("");
  const approval = pending.find((item) => item.approval_id === selected) ?? first;
  const budget = approval.budget;
  const requested = Object.entries(budget?.requested_calls ?? {});
  const stage = approval.kind === "stage";
  const limit = stage ? budget?.next_phase_tool_calls ?? budget?.phase_tool_calls : budget?.remaining_tool_calls;
  const queued = approval.queued_calls ?? [];
  const card = useRef<HTMLElement>(null);
  const heading = useId();
  const [expanded, setExpanded] = useState(true);
  const currentRevision = `${approval.approval_id}:${approval.revision}`;
  const [choice, setChoice] = useState<{ revision: string; option: string } | null>(null);
  const option = choice?.revision === currentRevision ? choice.option : "";
  const [instruction, setInstruction] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const sending = useRef(false);
  const retry = useRef(new Map<string, string>());
  const active = useRef(currentRevision);
  active.current = currentRevision;
  useApprovalNotification(approval, () => {
    setExpanded(true);
    card.current?.focus({ preventScroll: true });
    card.current?.scrollIntoView({ block: "nearest" });
  });
  useEffect(() => {
    setChoice(null);
    setInstruction("");
    setError("");
    setExpanded(true);
  }, [approval.approval_id, approval.revision]);

  function toggleExpanded(next: boolean) {
    setExpanded(next);
    card.current?.focus({ preventScroll: true });
  }

  async function confirm() {
    if (disabled || sending.current || !option || (option === "adjust" && !instruction.trim()))
      return;
    const value = option === "adjust" ? instruction.trim() : "";
    const input = JSON.stringify([
      approval.approval_id,
      approval.revision,
      option,
      value,
    ]);
    sending.current = true;
    setSubmitting(true);
    setError("");
    try {
      const key = retry.current.get(input) ?? createId();
      retry.current.set(input, key);
      await onDecision(option, value, key, approval);
    } catch (caught) {
      if (active.current !== currentRevision) return;
      setError(caught instanceof ApiError && caught.status === 409
        ? "这项申请已更新，请核对最新范围后重新选择。"
        : `${String(caught)}。提交结果尚未确认，可用原选项重试。`);
    } finally {
      sending.current = false;
      setSubmitting(false);
    }
  }

  return (
    <section ref={card} tabIndex={-1} className={styles.card} aria-labelledby={heading}>
      <header className={styles.heading}>
        <ShieldCheck size={18} aria-hidden="true" />
        <h2 id={heading}>{approvalTitles[approval.kind ?? "operation"]}{count > 1 ? `（${count} 项待处理）` : ""}</h2>
        <span role="status">等待授权</span>
      </header>
      {!expanded ? (
        <button type="button" onClick={() => toggleExpanded(true)}>查看并选择</button>
      ) : (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void confirm();
          }}
        >
          {pending.length > 1 && <label>待处理申请
            <select value={approval.approval_id} disabled={submitting || disabled} onChange={(event) => setSelected(event.target.value)}>
              {pending.map((item, index) => <option key={item.approval_id} value={item.approval_id}>
                {index + 1}. {item.operation} · {item.resources.join("、")}
              </option>)}
            </select>
          </label>}
          <div className={styles.reason}>
            <p>{approval.reason}</p>
            {approval.summary && approval.summary !== approval.reason && (
              <p className={styles.summary}>{approval.summary}</p>
            )}
          </div>
          <div className={styles.metadata}>
            <div>
              <strong>{queued.length > 1 ? "本轮提出的操作" : "待执行操作"}</strong>
              {queued.length ? <ul>{queued.map((call, index) => <li key={index}>
                {[toolLabel(call.operation), ...call.targets].join(" · ")}
              </li>)}</ul> : <p>{approval.operation}</p>}
            </div>
            {!!approval.resources.length && <div>
              <strong>资源范围</strong>
              <ul>{approval.resources.map((resource, index) => <li key={index}>{resource}</li>)}</ul>
            </div>}
          </div>
          {stage && !!approval.tools?.length && <p><strong>可用工具</strong>　{approval.tools.map(toolLabel).join("、")}</p>}
          {budget?.used_tool_calls != null && budget.phase_tool_calls != null && <p>本阶段已用 {budget.used_tool_calls} / {budget.phase_tool_calls} 次工具调用</p>}
          {budget?.boundary === "model_calls" && <p>本阶段已用 {budget.used_model_calls} / {budget.phase_model_calls} 次模型调用</p>}
          {requested.length > 0 && <p><strong>本次追加</strong>　{requested.map(([name, amount]) => `${toolLabel(name)} ${amount} 次`).join("、")}</p>}
          {approval.preview && (
            <details>
              <summary>查看操作内容</summary>
              <pre className={styles.preview}>{approval.preview}</pre>
            </details>
          )}
          <fieldset className={styles.options} disabled={submitting || disabled}>
            <legend>选择执行方式</legend>
            {approval.options.map((item) => (
              <label key={item.id}>
                <input
                  type="radio"
                  name={heading}
                  value={item.id}
                  checked={option === item.id}
                  onChange={() => setChoice({ revision: currentRevision, option: item.id })}
                />
                <span>
                  <strong>{item.label}</strong>
                  <small>{item.id === "phase" && limit != null
                    ? `在上述范围内最多${stage ? "再执行" : "执行"} ${limit} 次工具操作。${stage && budget?.phase_model_calls ? `模型调用上限为 ${budget.phase_model_calls} 次。` : ""}`
                    : item.description}</small>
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
                disabled={submitting || disabled}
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
              onClick={() => toggleExpanded(false)}
            >
              暂不处理
            </button>
            <button
              className={shell.primaryButton}
              disabled={
                submitting ||
                disabled ||
                !option ||
                (option === "adjust" && !instruction.trim())
              }
            >
              {submitting ? "正在提交…" : "确认选择"}
            </button>
          </footer>
        </form>
      )}
    </section>
  );
}
