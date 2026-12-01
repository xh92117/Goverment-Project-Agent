"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";

import { MarkdownRenderer } from "@/features/chat/markdown-renderer";
import { ArtifactPanel } from "@/features/ndt/artifact-panel";

import type {
  ChunkAdjustment,
  ChunkDraft,
  ChunkPreview,
  Document,
  Hit,
  Reference,
} from "./library-api";

import styles from "./library-workspace.module.css";

export function ReaderDialog({
  title,
  onClose,
  children,
  className,
  closeLabel = "关闭预览",
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
  className?: string;
  closeLabel?: string;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    ref.current?.showModal();
  }, []);
  return (
    <dialog
      ref={ref}
      className={`${styles.readerDialog} ${className ?? ""}`}
      aria-label={title}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
    >
      <header className={styles.readerHeader}>
        <h2>{title}</h2>
        <button
          className={styles.button}
          onClick={onClose}
          aria-label={closeLabel}
        >
          关闭
        </button>
      </header>
      {children}
    </dialog>
  );
}

export function splitDraft(chunk: ChunkDraft, position: number): ChunkDraft[] {
  const left = chunk.text.slice(0, position).trim();
  const right = chunk.text.slice(position).trim();
  if (!left || !right) throw new Error("请将光标放在正文中间再拆分");
  return [
    { ...chunk, text: left },
    { ...chunk, text: right, title: chunk.title + "（续）" },
  ];
}
export function mergeDrafts(left: ChunkDraft, right: ChunkDraft): ChunkDraft {
  if (left.enabled !== right.enabled)
    throw new Error("请先将两个分块设为相同启用状态");
  return {
    ...left,
    text: left.text + "\n\n" + right.text,
    source_anchors: [
      ...new Set([...left.source_anchors, ...right.source_anchors]),
    ],
  };
}

export function LibraryWikiNavigation({
  hit,
  onNavigate,
  disabled = false,
}: {
  hit: Hit;
  onNavigate: (reference: Reference) => void;
  disabled?: boolean;
}) {
  if (!hit.wiki) return null;
  return (
    <>
      <p className={styles.notice}>模型整理内容，请核对原文。</p>
      <h3>原文出处</h3>
      <div className={styles.documentActions}>
        {hit.wiki.sources.map((source, index) => (
          <button
            key={index}
            className={styles.button}
            disabled={disabled}
            onClick={() => onNavigate(source.reference)}
          >
            出处 {index + 1}
            {source.title.length <= 40 && ` · ${source.title}`}
          </button>
        ))}
      </div>
      {hit.wiki.links.length > 0 && <h3>关联页面</h3>}
      <div className={styles.documentActions}>
        {hit.wiki.links.map((link, index) => (
          <button
            key={index}
            className={styles.button}
            disabled={disabled}
            onClick={() => onNavigate(link.reference)}
          >
            {link.title}
          </button>
        ))}
      </div>
    </>
  );
}

export function LibraryDocumentDialog({
  document,
  hits,
  loading,
  error,
  version,
  active,
  initialAdvanced = false,
  onClose,
  onOpenSettings,
  onPreview,
  onBuild,
  onEvidence,
  onNavigate,
  children,
}: {
  document: Document;
  hits: Hit[];
  loading: boolean;
  error: string;
  version: number;
  active: boolean;
  initialAdvanced?: boolean;
  onClose: () => void;
  onOpenSettings?: () => void;
  onPreview: (body: ChunkAdjustment) => Promise<ChunkPreview>;
  onBuild: (preview: ChunkPreview) => Promise<void>;
  onEvidence: (hit: Hit) => void;
  onNavigate?: (reference: Reference) => void;
  children?: ReactNode;
}) {
  const wiki = document.method === "llm_wiki";
  const readOnly = wiki || document.method === "graph";
  const visibleHits = wiki
    ? hits.filter((hit) => hit.kind === "llm_wiki_summary")
    : hits;
  const initial = visibleHits.map(
    (hit): ChunkDraft => ({
      anchor: hit.reference.anchor,
      source_anchors: [hit.reference.anchor],
      title: hit.location.title,
      text: hit.content,
      enabled: hit.location.enabled !== false,
    }),
  );
  const [drafts, setDrafts] = useState<ChunkDraft[] | null>(null);
  const [selected, setSelected] = useState(0);
  const [advancedVisited, setAdvancedVisited] = useState(initialAdvanced);
  const [adjusting, setAdjusting] = useState(false);
  const [editing, setEditing] = useState(false);
  const [filter, setFilter] = useState("");
  const [localError, setLocalError] = useState("");
  const [pending, setPending] = useState(false);
  const [preview, setPreview] = useState<ChunkPreview | null>(null);
  const [rechunk, setRechunk] = useState(false);
  const parentChild = document.parameters?.chunk_strategy === "parent_child";
  const minTarget = parentChild
    ? Math.max(400, (document.parameters?.target_tokens ?? 400) + 1)
    : 100;
  const maxTarget = parentChild ? 8000 : 2000;
  const initialTarget = parentChild
    ? (document.parameters?.parent_target_tokens ?? 1200)
    : (document.parameters?.target_tokens ?? 400);
  const [target, setTarget] = useState(initialTarget);
  const [confirmed, setConfirmed] = useState(false);
  const [discard, setDiscard] = useState<"close" | "read" | null>(null);
  const mounted = useRef(true);
  const editor = useRef<HTMLTextAreaElement>(null);
  const bodyPane = useRef<HTMLElement>(null);
  useEffect(() => {
    bodyPane.current?.scrollTo({ top: 0 });
  }, [selected, preview]);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const items = drafts ?? initial;
  const shown =
    preview?.files[0]?.blocks?.map(
      (block): ChunkDraft => ({
        anchor: block.anchor,
        source_anchors: [],
        title: block.title,
        text: block.text,
        enabled: block.enabled !== false,
      }),
    ) ?? items;
  const current = shown[selected];
  const dirty = drafts !== null || rechunk;
  const currentHit = !drafts && !preview ? visibleHits[selected] : undefined;
  function replace(next: ChunkDraft[]) {
    setDrafts(next);
    setPreview(null);
    setLocalError("");
    setConfirmed(false);
  }
  function change(patch: Partial<ChunkDraft>) {
    replace(
      items.map((item, index) =>
        index === selected ? { ...item, ...patch } : item,
      ),
    );
  }
  function close() {
    if (pending) return;
    if (dirty) setDiscard("close");
    else onClose();
  }
  function finishAdjusting() {
    setDiscard(null);
    setDrafts(null);
    setRechunk(false);
    setTarget(initialTarget);
    setPreview(null);
    setConfirmed(false);
    setLocalError("");
    setAdjusting(false);
    setEditing(false);
    if (selected >= initial.length) setSelected(0);
  }
  async function perform(action: () => Promise<void>) {
    setPending(true);
    setLocalError("");
    try {
      await action();
    } catch (failure) {
      if (mounted.current)
        setLocalError(failure instanceof Error ? failure.message : "操作失败");
    } finally {
      if (mounted.current) setPending(false);
    }
  }
  const body = (
    <>
      <div className={styles.readerMeta}>
        <span>
          {document.deleted ? "已停用" : active ? "已启用" : "未启用版本"}
        </span>
        {document.edition && document.edition !== "未标注" && (
          <span>版次 {document.edition}</span>
        )}
        {wiki && <span>模型整理页面</span>}
        {adjusting && (
          <span>
            内容调整 · {shown.length} 个分块 ·{" "}
            {shown.filter((item) => item.enabled).length} 个启用
          </span>
        )}
      </div>
      {(error || localError) && (
        <p role="alert" className={styles.readerAlert}>
          {localError || error}
        </p>
      )}
      {discard && (
        <div className={styles.readerAlert} role="alert">
          放弃未保存的调整？{" "}
          <button className={styles.button} onClick={() => setDiscard(null)}>
            继续编辑
          </button>{" "}
          <button
            className={styles.button}
            onClick={discard === "close" ? onClose : finishAdjusting}
          >
            {discard === "close" ? "放弃并关闭" : "放弃并返回阅读"}
          </button>
        </div>
      )}
      <div className={styles.readerLayout}>
        <aside className={styles.chapterPane}>
          <label className={styles.chapterSearch}>
            章节目录
            <input
              aria-label="搜索章节"
              placeholder="搜索章节或正文"
              value={filter}
              onChange={(event) => setFilter(event.target.value)}
            />
          </label>
          <nav aria-label="章节目录">
            {shown.map(
              (item, index) =>
                (!filter || (item.title + item.text).includes(filter)) && (
                  <button
                    key={index}
                    className={styles.chapterItem}
                    aria-current={selected === index ? "true" : undefined}
                    onClick={() => setSelected(index)}
                  >
                    {(adjusting || !item.enabled) && (
                      <span className={styles.chunkNumber}>
                        {adjusting && `C-${String(index + 1).padStart(3, "0")}`}
                        {!item.enabled && (adjusting ? " · 已停用" : "已停用")}
                      </span>
                    )}
                    <span>{item.title}</span>
                  </button>
                ),
            )}
            {!loading &&
              shown.length > 0 &&
              !shown.some((item) =>
                (item.title + item.text).includes(filter),
              ) && <p className={styles.muted}>没有找到相关章节</p>}
          </nav>
        </aside>
        <section
          ref={bodyPane}
          className={styles.readerBody}
          aria-label="资料正文"
        >
          {loading && !visibleHits.length && (
            <p role="status">{wiki ? "正在读取知识页面…" : "正在读取正文…"}</p>
          )}
          {!loading && !shown.length && !error && <p>暂无可阅读内容。</p>}
          {current && (
            <>
              <div className={styles.chunkHeading}>
                <h3>{current.title}</h3>
                {currentHit?.location.page != null &&
                  currentHit.location.page > 0 && (
                    <span className={styles.muted}>
                      第 {currentHit.location.page} 页
                    </span>
                  )}
              </div>
              {currentHit?.location.edited && (
                <p className={styles.muted}>人工调整内容</p>
              )}
              {adjusting && (
                <div className={styles.toolbar}>
                  <button
                    className={styles.button}
                    disabled={pending || !!preview}
                    onClick={() => setEditing(!editing)}
                  >
                    {editing ? "查看正文" : "编辑分块"}
                  </button>
                  <label>
                    <input
                      type="checkbox"
                      checked={current.enabled}
                      disabled={pending || !!preview}
                      onChange={(event) =>
                        change({ enabled: event.target.checked })
                      }
                    />{" "}
                    启用
                  </label>
                </div>
              )}
              {adjusting && editing && !preview ? (
                <div className={styles.chunkEditor}>
                  <label>
                    分块标题
                    <input
                      aria-label="分块标题"
                      value={current.title}
                      maxLength={1000}
                      disabled={pending}
                      onChange={(event) =>
                        change({ title: event.target.value })
                      }
                    />
                  </label>
                  <label>
                    分块正文
                    <textarea
                      ref={editor}
                      aria-label="分块正文"
                      value={current.text}
                      maxLength={200000}
                      disabled={pending}
                      onChange={(event) => change({ text: event.target.value })}
                    />
                  </label>
                  <div className={styles.toolbar}>
                    <button
                      className={styles.button}
                      disabled={pending}
                      onClick={() => {
                        try {
                          const parts = splitDraft(
                            current,
                            editor.current?.selectionStart ?? 0,
                          );
                          replace([
                            ...items.slice(0, selected),
                            ...parts,
                            ...items.slice(selected + 1),
                          ]);
                        } catch (failure) {
                          setLocalError((failure as Error).message);
                        }
                      }}
                    >
                      在光标处拆分
                    </button>
                    <button
                      className={styles.button}
                      disabled={pending || selected >= items.length - 1}
                      onClick={() => {
                        try {
                          replace([
                            ...items.slice(0, selected),
                            mergeDrafts(current, items[selected + 1]!),
                            ...items.slice(selected + 2),
                          ]);
                        } catch (failure) {
                          setLocalError((failure as Error).message);
                        }
                      }}
                    >
                      合并下一块
                    </button>
                  </div>
                </div>
              ) : (
                <>
                  <MarkdownRenderer content={current.text} />
                  {currentHit && (
                    <>
                      {onNavigate && (
                        <LibraryWikiNavigation
                          hit={currentHit}
                          onNavigate={onNavigate}
                          disabled={loading || pending}
                        />
                      )}
                      <div className={styles.toolbar}>
                        <button
                          className={styles.button}
                          disabled={loading || pending}
                          onClick={() => onEvidence(currentHit)}
                        >
                          {wiki
                            ? "打开知识页面"
                            : document.contract
                              ? "查看来源与模板"
                              : currentHit.location.edited
                                ? "核对调整内容"
                                : "核对原文"}
                        </button>
                      </div>
                    </>
                  )}
                  {adjusting &&
                    parentChild &&
                    !dirty &&
                    Boolean(currentHit?.retrieval_children?.length) && (
                      <details className={styles.advanced}>
                        <summary>
                          检索子块（{currentHit?.retrieval_children?.length}）
                        </summary>
                        {currentHit?.retrieval_children?.map((child, index) => (
                          <section key={child.anchor} className={styles.panel}>
                            <strong>
                              子块 {index + 1} · 约 {child.token_estimate} token
                            </strong>
                            <MarkdownRenderer content={child.text} />
                          </section>
                        ))}
                      </details>
                    )}
                </>
              )}
            </>
          )}
        </section>
      </div>
      {!onOpenSettings && (!readOnly || children) && (
        <footer className={styles.readerFooter} hidden={adjusting}>
          <details
            open={initialAdvanced}
            onToggle={(event) => {
              if (event.currentTarget.open) setAdvancedVisited(true);
            }}
          >
            <summary>高级设置</summary>
            {advancedVisited && (
              <>
                {!readOnly && (
                  <div className={styles.toolbar}>
                    <button
                      className={styles.button}
                      disabled={loading || Boolean(error)}
                      onClick={() => setAdjusting(true)}
                    >
                      内容调整
                    </button>
                  </div>
                )}
                {children}
              </>
            )}
          </details>
        </footer>
      )}
      {adjusting && (
        <footer className={styles.readerFooter}>
          <div className={styles.toolbar}>
            <button
              className={styles.button}
              disabled={pending}
              onClick={() => (dirty ? setDiscard("read") : finishAdjusting())}
            >
              返回阅读
            </button>
            <button
              className={styles.button}
              disabled={loading || pending || !!preview}
              onClick={() => {
                replace([
                  ...items,
                  {
                    anchor: null,
                    source_anchors: [],
                    title: "新增分块",
                    text: "",
                    enabled: true,
                  },
                ]);
                setSelected(items.length);
                setEditing(true);
                setFilter("");
              }}
            >
              添加分块
            </button>
            <label>
              <input
                type="checkbox"
                checked={rechunk}
                disabled={pending || !!preview}
                onChange={(event) => {
                  setRechunk(event.target.checked);
                  setPreview(null);
                }}
              />{" "}
              重新分块
            </label>
            {rechunk && (
              <label>
                {parentChild ? "父块目标长度" : "目标块长"}{" "}
                <input
                  className={styles.chunkTarget}
                  aria-label="目标块长"
                  type="number"
                  min={minTarget}
                  max={maxTarget}
                  value={target}
                  disabled={pending || !!preview}
                  onChange={(event) => setTarget(Number(event.target.value))}
                />{" "}
                token
              </label>
            )}
            {document.contract && dirty && (
              <label>
                <input
                  type="checkbox"
                  checked={confirmed}
                  disabled={pending || !!preview}
                  onChange={(event) => setConfirmed(event.target.checked)}
                />{" "}
                确认模板字段及来源
              </label>
            )}
            <span className={styles.footerSpacer} />
            {preview ? (
              <>
                <button
                  className={styles.button}
                  disabled={pending}
                  onClick={() => {
                    setPreview(null);
                    setSelected(0);
                  }}
                >
                  返回编辑
                </button>
                <button
                  className={styles.primary}
                  disabled={pending}
                  onClick={() => void perform(() => onBuild(preview))}
                >
                  {pending ? "保存中…" : "保存为候选"}
                </button>
              </>
            ) : (
              <button
                className={styles.primary}
                disabled={
                  loading ||
                  pending ||
                  !dirty ||
                  (!!document.contract && !confirmed)
                }
                onClick={() =>
                  void perform(async () => {
                    if (
                      items.some(
                        (item) => !item.title.trim() || !item.text.trim(),
                      )
                    )
                      throw new Error("请填写每个分块的标题和正文");
                    if (
                      !Number.isInteger(target) ||
                      target < minTarget ||
                      target > maxTarget
                    )
                      throw new Error(
                        `目标块长须为 ${minTarget}–${maxTarget} 的整数`,
                      );
                    const result = await onPreview({
                      generation: document.generation,
                      revision: document.revision,
                      expected_version: version,
                      chunks: items,
                      rechunk,
                      target_tokens: target,
                      confirm_template: confirmed,
                    });
                    if (mounted.current) {
                      setPreview(result);
                      setSelected(0);
                    }
                  })
                }
              >
                {pending ? "预览中…" : "预览调整"}
              </button>
            )}
          </div>
          {dirty && (
            <p className={styles.muted}>
              {preview ? "调整预览" : "未保存的调整"}
            </p>
          )}
        </footer>
      )}
    </>
  );
  return onOpenSettings ? (
    <ArtifactPanel title={document.title} onClose={close} closeLabel="关闭阅读" actions={
      <button type="button" disabled={loading} onClick={onOpenSettings}>资料设置</button>
    }>
      <div className={styles.documentPanel}>{body}</div>
    </ArtifactPanel>
  ) : (
    <ReaderDialog title={document.title} onClose={close} closeLabel="关闭阅读">{body}</ReaderDialog>
  );
}
