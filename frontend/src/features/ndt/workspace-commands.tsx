"use client";

import { Command } from "cmdk";
import { Search, type LucideIcon } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";

import styles from "./agentic.module.css";

type WorkspaceCommand = {
  label: string;
  icon: LucideIcon;
  run: () => void;
};

export function WorkspaceCommands({ commands }: { commands: WorkspaceCommand[] }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const [search, setSearch] = useState("");

  const open = useCallback(() => {
    setSearch("");
    dialog.current?.showModal();
    input.current?.focus();
  }, []);

  useEffect(() => {
    function handleShortcut(event: KeyboardEvent) {
      if (event.defaultPrevented || event.isComposing || event.repeat || event.altKey ||
          !(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== "k") return;
      if (dialog.current?.open) {
        event.preventDefault();
        dialog.current.close();
        return;
      }
      if (document.querySelector('dialog[open], [role="dialog"][data-state="open"]')) return;
      event.preventDefault();
      open();
    }
    window.addEventListener("keydown", handleShortcut);
    return () => window.removeEventListener("keydown", handleShortcut);
  }, [open]);

  return (
    <>
      <button
        type="button"
        className={styles.commandTrigger}
        onClick={open}
        aria-label="打开命令面板"
        aria-haspopup="dialog"
        aria-keyshortcuts="Control+k Meta+k"
        title="命令面板 (Ctrl+K / ⌘K)"
      >
        <Search size={16} aria-hidden="true" />
        <span>命令面板</span>
      </button>
      <dialog ref={dialog} className={styles.commandDialog} aria-label="命令面板">
        <Command label="搜索工作台操作" vimBindings={false}>
          <div className={styles.commandSearch}>
            <Search size={17} aria-hidden="true" />
            <Command.Input
              ref={input}
              placeholder="搜索页面或操作…"
              value={search}
              onValueChange={setSearch}
            />
            <kbd className={styles.commandEscape} aria-hidden="true">Esc</kbd>
          </div>
          <Command.List className={styles.commandList}>
            <Command.Empty>没有匹配的操作</Command.Empty>
            {commands.map(({ label, icon: Icon, run }) => (
              <Command.Item
                key={label}
                value={label}
                onSelect={() => {
                  dialog.current?.close();
                  run();
                }}
              >
                <Icon size={16} aria-hidden="true" />
                {label}
              </Command.Item>
            ))}
          </Command.List>
        </Command>
      </dialog>
    </>
  );
}
