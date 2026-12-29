"use client";

import Link from "next/link";

import type { Reference } from "@/features/knowledge/library-api";

import type { NdtDeliverableKind } from "./api";
import { useDeliverableTemplates } from "./hooks";

import styles from "./conversation-layout.module.css";

export type ConversationTemplateRefs = Partial<Record<NdtDeliverableKind, Reference>>;

export function ConversationTemplatePicker({ id, owner, project, selection, onSelect, disabled }: {
  id: string;
  owner: string;
  project: string;
  selection: ConversationTemplateRefs;
  onSelect: (kind: NdtDeliverableKind, reference: Reference | undefined) => void;
  disabled: boolean;
}) {
  return (
    <fieldset id={id} className={styles.templatePicker} disabled={disabled}>
      <legend>本轮业务模板</legend>
      <TemplateChoice kind="plan" label="检测方案" owner={owner} project={project} reference={selection.plan} onSelect={onSelect} />
      <TemplateChoice kind="report" label="检测报告" owner={owner} project={project} reference={selection.report} onSelect={onSelect} />
      <Link href="/workspace/knowledge">在知识库上传模板</Link>
    </fieldset>
  );
}

function TemplateChoice({ kind, label, owner, project, reference, onSelect }: {
  kind: NdtDeliverableKind;
  label: string;
  owner: string;
  project: string;
  reference?: Reference;
  onSelect: (kind: NdtDeliverableKind, reference: Reference | undefined) => void;
}) {
  const templates = useDeliverableTemplates(owner, project, kind, "external_model");
  const options = templates.data?.items ?? [];
  const value = reference ? JSON.stringify(reference) : "";
  const missing = !!value && !options.some((item) => JSON.stringify(item.reference) === value);
  return (
    <div>
      <label>
        {label}
        <select
          value={value}
          aria-busy={templates.isPending}
          onChange={(event) => onSelect(kind, options.find((item) => JSON.stringify(item.reference) === event.target.value)?.reference)}
        >
          <option value="">自动选择</option>
          {missing && <option value={value} disabled>{templates.isFetching ? "正在核对已选版本…" : "已选版本不在当前列表"}</option>}
          {options.map((item) => <option key={JSON.stringify(item.reference)} value={JSON.stringify(item.reference)}>{item.title} · {item.scope === "private" ? "个人" : "公共"}</option>)}
        </select>
      </label>
      {templates.isPending && <small role="status">正在读取模板…</small>}
      {templates.isError && <button type="button" className={styles.templateRetry} onClick={() => void templates.refetch()}>模板读取失败，重试</button>}
    </div>
  );
}
