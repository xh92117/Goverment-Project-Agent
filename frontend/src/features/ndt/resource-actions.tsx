"use client";
import { useQueryClient } from "@tanstack/react-query";
import { MoreHorizontal, X } from "lucide-react";
import { useRef, useState } from "react";

import { apiJson, jsonBody } from "@/shared/api/client";
import { createId } from "@/shared/lib/ids";

import styles from "./agentic.module.css";

export function ResourceActions({
  title,
  path,
  kind,
  version,
  owner,
  onDeleted,
  onEdited,
}: {
  title: string;
  path: string;
  kind: "project" | "thread" | "deliverable";
  version?: number;
  owner: string;
  onDeleted?: () => void;
  onEdited?: () => void;
}) {
  const client = useQueryClient();
  const dialog = useRef<HTMLDialogElement>(null);
  const menu = useRef<HTMLDetailsElement>(null);
  const [action, setAction] = useState<"rename" | "delete">("rename");
  const [name, setName] = useState(title);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const requestKey = useRef<{ signature: string; key: string } | null>(null);
  function open(next: "rename" | "delete") {
    setAction(next);
    setName(title);
    setError("");
    menu.current?.removeAttribute("open");
    dialog.current?.showModal();
  }
  async function submit() {
    if (busy) return;
    const signature = JSON.stringify([path, action, name, version]);
    if (requestKey.current?.signature !== signature)
      requestKey.current = { signature, key: createId() };
    setBusy(true);
    setError("");
    try {
      if (action === "delete")
        await apiJson(
          `${path}${version === undefined ? "" : `?expected_version=${version}`}`,
          { method: "DELETE" },
        );
      else
        await apiJson(path, {
          method: "PATCH",
          headers: { "Idempotency-Key": requestKey.current.key },
          body: jsonBody(
            kind === "thread"
              ? { metadata: { title: name.trim() } }
              : { name: name.trim(), expected_version: version },
          ),
        });
      requestKey.current = null;
      dialog.current?.close();
      await client.invalidateQueries({ queryKey: ["ndt", owner] });
      if (action === "delete") onDeleted?.();
      else if (kind === "thread")
        window.dispatchEvent(
          new CustomEvent("ndt-thread-renamed", {
            detail: { id: path.split("/").at(-1), title: name.trim() },
          }),
        );
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <details ref={menu} className={styles.resourceMenu}>
        <summary aria-label={`${title}的操作`} title="更多操作">
          <MoreHorizontal size={17} />
        </summary>
        <div className={styles.resourceMenuItems}>
          {kind === "deliverable" ? (
            <button
              onClick={() => {
                menu.current?.removeAttribute("open");
                onEdited?.();
              }}
            >
              编辑
            </button>
          ) : (
            <button onClick={() => open("rename")}>重命名</button>
          )}
          <button onClick={() => open("delete")}>删除</button>
        </div>
      </details>
      <dialog
        ref={dialog}
        className={styles.dialog}
        onCancel={(e) => {
          if (busy) e.preventDefault();
        }}
      >
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void submit();
          }}
        >
          <header>
            <h2>
              {action === "delete" ? "删除" : "重命名"}
              {kind === "project"
                ? "项目"
                : kind === "thread"
                  ? "对话"
                  : "成果"}
            </h2>
            <button
              type="button"
              disabled={busy}
              aria-label="关闭操作"
              onClick={() => dialog.current?.close()}
            >
              <X size={18} />
            </button>
          </header>
          {action === "rename" ? (
            <label>
              名称
              <input
                required
                maxLength={kind === "project" ? 120 : 200}
                value={name}
                disabled={busy}
                onChange={(e) => setName(e.target.value)}
              />
            </label>
          ) : (
            <p>
              确认删除“{title}”？
              {kind === "project"
                ? "该项目及其对话、数据和成果将不再显示。"
                : ""}
            </p>
          )}
          {error && <p role="alert">{error}</p>}
          <button
            className={styles.primaryButton}
            disabled={busy || (action === "rename" && !name.trim())}
          >
            {busy ? "处理中…" : action === "delete" ? "确认删除" : "保存名称"}
          </button>
        </form>
      </dialog>
    </>
  );
}
