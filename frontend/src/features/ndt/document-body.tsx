"use client";

import { useId, useLayoutEffect, useRef, useState } from "react";

import { MarkdownRenderer } from "@/features/chat/markdown-renderer";
import { writeClipboardText } from "@/shared/lib/clipboard";

import styles from "./document-body.module.css";

interface DocumentBodyProps {
  content: string;
  onChange?: (content: string) => void;
  disabled?: boolean;
  label?: string;
  initialView?: "edit" | "preview";
}

interface DocumentHeading {
  label: string;
  level: string;
  element: HTMLElement;
}

export function DocumentBody({
  content,
  onChange,
  disabled = false,
  label = "草稿正文",
  initialView = "preview",
}: DocumentBodyProps) {
  const id = useId();
  const [view, setView] = useState(initialView);
  const [headings, setHeadings] = useState<DocumentHeading[]>([]);
  const [copyStatus, setCopyStatus] = useState<"idle" | "copying" | "copied" | "failed">("idle");
  const copyRequest = useRef(0);
  const reader = useRef<HTMLDivElement>(null);
  const preview = !onChange || view === "preview";

  useLayoutEffect(() => {
    copyRequest.current += 1;
    setCopyStatus("idle");
    return () => { copyRequest.current += 1; };
  }, [content]);

  useLayoutEffect(() => {
    // Read the rendered headings: fenced code, tables and duplicate titles need
    // no second Markdown parser or edits to the original document.
    setHeadings(Array.from(reader.current?.querySelectorAll<HTMLElement>("h1, h2, h3, h4, h5, h6") ?? [])
      .map((element) => ({ label: element.textContent?.trim() ?? "", level: element.tagName.slice(1), element }))
      .filter((heading) => heading.label));
  }, [content, preview]);

  function goToHeading(heading: DocumentHeading) {
    const container = reader.current;
    if (!container?.contains(heading.element)) return;
    container.scrollTo({
      top: container.scrollTop + heading.element.getBoundingClientRect().top - container.getBoundingClientRect().top - 24,
      behavior: "auto",
    });
    heading.element.tabIndex = -1;
    heading.element.focus({ preventScroll: true });
  }

  async function copyBody() {
    const request = ++copyRequest.current;
    setCopyStatus("copying");
    try {
      await writeClipboardText(content);
      if (request === copyRequest.current) setCopyStatus("copied");
    } catch {
      if (request === copyRequest.current) setCopyStatus("failed");
    }
  }

  return (
    <section className={styles.document} aria-label={label}>
      <div className={styles.toolbar}>
        {onChange && (
          <div className={styles.viewControls} role="group" aria-label="正文显示方式">
            <button type="button" aria-pressed={!preview} aria-controls={`${id}-source`} onClick={() => setView("edit")}>
              编辑正文
            </button>
            <button type="button" aria-pressed={preview} aria-controls={`${id}-preview`} onClick={() => setView("preview")}>
              阅读预览
            </button>
          </div>
        )}
        <button className={styles.copyAction} type="button" disabled={!content.trim() || copyStatus === "copying"} onClick={() => void copyBody()}>
          {copyStatus === "copying" ? "正在复制…" : "复制正文"}
        </button>
        {copyStatus === "copied" && <span className={styles.copyStatus} role="status">正文已复制。</span>}
        {copyStatus === "failed" && <span className={styles.copyStatus} role="alert">复制失败，请选择正文后手动复制。</span>}
      </div>
      {onChange && (
        <div id={`${id}-source`} hidden={preview} className={styles.source}>
          <label htmlFor={`${id}-input`}>{label}（Markdown）</label>
          <textarea
            id={`${id}-input`}
            value={content}
            onChange={(event) => onChange(event.target.value)}
            disabled={disabled}
            rows={18}
            spellCheck={false}
          />
        </div>
      )}
      <div id={`${id}-preview`} hidden={!preview}>
        {headings.length > 1 && (
          <details className={styles.outline}>
            <summary>文档目录 · {headings.length} 节</summary>
            <nav aria-label="文档章节">
              {headings.map((heading, index) => (
                <button type="button" key={index} data-level={heading.level} onClick={() => goToHeading(heading)}>
                  {heading.label}
                </button>
              ))}
            </nav>
          </details>
        )}
        {preview && <div ref={reader} className={styles.reader} role="region" tabIndex={0} aria-label={`${label}阅读区`}>
          {content.trim() ? <MarkdownRenderer content={content} showControls={false} completeDocument /> : <p className={styles.empty}>正文尚未填写。</p>}
        </div>}
      </div>
    </section>
  );
}
