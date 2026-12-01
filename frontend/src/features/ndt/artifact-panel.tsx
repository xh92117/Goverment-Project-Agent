"use client";

import { Maximize2, Minimize2, X } from "lucide-react";
import { useId, useState, type ReactNode } from "react";

import styles from "./artifact-panel.module.css";

export function ArtifactPanel({ title, children, onClose, actions, className = "", expandable = true, closeLabel = "关闭画布", closeDisabled = false }: {
  title: string;
  children: ReactNode;
  onClose: () => void;
  actions?: ReactNode;
  className?: string;
  expandable?: boolean;
  closeLabel?: string;
  closeDisabled?: boolean;
}) {
  const heading = useId();
  const [expanded, setExpanded] = useState(false);
  const label = expanded ? "退出全屏画布" : "全屏查看画布";
  return (
    <aside aria-labelledby={heading} className={`${styles.panel} ${className}`} data-expanded={expanded}
      onKeyDown={(event) => {
        if (!expanded || event.key !== "Escape" || event.defaultPrevented ||
          (event.target instanceof Element && event.target.closest("dialog[open], input, textarea, select, [contenteditable=true]"))) return;
        event.preventDefault();
        event.stopPropagation();
        setExpanded(false);
      }}>
      <header className={styles.header}>
        <h2 id={heading}>{title}</h2>
        <div className={styles.actions}>
          {actions}
          {expandable && <button type="button" aria-label={label} title={label} onClick={() => setExpanded(!expanded)}>
            {expanded ? <Minimize2 size={16} /> : <Maximize2 size={16} />}
          </button>}
          <button type="button" aria-label={closeLabel} title={closeLabel} disabled={closeDisabled} onClick={onClose}><X size={18} /></button>
        </div>
      </header>
      <div className={styles.body}>{children}</div>
    </aside>
  );
}
