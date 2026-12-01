import { ChevronDown } from "lucide-react";
import type { ReactNode } from "react";
import { createPortal } from "react-dom";

import styles from "./software-workbench.module.css";

export function AnalysisExportMenu({ children, container }: { children: ReactNode; container?: HTMLElement | null }) {
  const menu = (
    <details className={styles.exportMenu} onKeyDown={(event) => {
      if (event.key === "Escape" && event.currentTarget.open) {
        event.currentTarget.open = false;
        event.currentTarget.querySelector("summary")?.focus();
      }
    }}>
      <summary>导出结果 <ChevronDown size={14} aria-hidden="true" /></summary>
      <div onClick={(event) => {
        if (event.target instanceof Element && event.target.closest("a,button")) {
          const details = event.currentTarget.parentElement as HTMLDetailsElement;
          details.open = false;
          details.querySelector("summary")?.focus();
        }
      }}>{children}</div>
    </details>
  );
  return container ? createPortal(menu, container) : menu;
}
