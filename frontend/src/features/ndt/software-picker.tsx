"use client";

import { Check, ChevronDown, Search, X } from "lucide-react";
import { useRef, useState } from "react";

import type { SoftwarePackage } from "./software-api";

import styles from "./software-workbench.module.css";

function methodLabel(method: string) {
  if (method === "elastic_wave") return "弹性波";
  if (method === "impact_echo") return "冲击回波";
  if (method === "unspecified") return "未分类";
  return method;
}

export function SoftwarePicker({ catalog, selected, onSelect }: {
  catalog: SoftwarePackage[];
  selected?: SoftwarePackage;
  onSelect: (softwareId: string) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const searchField = useRef<HTMLInputElement>(null);
  const [query, setQuery] = useState("");
  const [method, setMethod] = useState("");
  const methods = [...new Set(catalog.map((item) => item.method_family))];
  const search = query.trim().toLowerCase();
  const visible = catalog.filter((item) => (
    (!method || method === item.method_family) &&
    [item.name, item.software_id, item.method_family, methodLabel(item.method_family),
      ...item.input_extensions, ...item.operations.map((operation) => operation.name)]
      .some((value) => value.toLowerCase().includes(search))
  ));

  return (
    <>
      <button type="button" className={styles.softwareTrigger} aria-label={`分析软件：${selected?.name ?? "请选择分析软件"}`} aria-haspopup="dialog" onClick={() => {
        setQuery("");
        setMethod("");
        dialog.current?.showModal();
        searchField.current?.focus();
      }}>
        {selected && <span className={styles.softwareDot} data-ready={selected.runtime.can_execute} />}
        {selected?.name ?? "选择分析软件"}
        <ChevronDown size={14} aria-hidden="true" />
      </button>
      <dialog ref={dialog} className={`${styles.parameterDialog} ${styles.softwareDialog}`} aria-labelledby="software-picker-title">
        <div className={styles.dialogHeader}>
          <h3 id="software-picker-title">选择分析软件</h3>
          <button type="button" onClick={() => dialog.current?.close()} aria-label="关闭软件选择"><X size={16} aria-hidden="true" /></button>
        </div>
        <div className={styles.softwareFilters}>
          <label>
            <Search size={16} aria-hidden="true" />
            <input ref={searchField} type="search" aria-label="搜索分析软件" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索软件、检测方法或文件格式" />
          </label>
          {methods.length > 1 && <select aria-label="按检测方法筛选" value={method} onChange={(event) => setMethod(event.target.value)}>
            <option value="">全部检测方法</option>
            {methods.map((item) => <option key={item} value={item}>{methodLabel(item)}</option>)}
          </select>}
        </div>
        <div className={styles.softwareOptions}>
          {visible.map((item) => (
            <button key={item.software_id} type="button" aria-pressed={item.software_id === selected?.software_id} onClick={() => {
              dialog.current?.close();
              if (item.software_id !== selected?.software_id) onSelect(item.software_id);
            }}>
              <span>
                <strong>{item.name}</strong>
                <small>{methodLabel(item.method_family)} · {item.input_extensions.join(" / ")}</small>
              </span>
              <small>{item.version}{!item.runtime.can_execute && " · 暂不可运行"}</small>
              {item.software_id === selected?.software_id && <Check size={16} aria-hidden="true" />}
            </button>
          ))}
          {!visible.length && <p role="status">没有匹配的分析软件。</p>}
        </div>
      </dialog>
    </>
  );
}
