"use client";

import { skipToken, useQuery } from "@tanstack/react-query";
import { useRef, useState, type FormEvent } from "react";

import {
  readPublishedClause,
  searchPublishedStandards,
  type StandardsHit,
  type StandardsSearchInput,
} from "./standards-update-api";

import styles from "./standards-update.module.css";

type Reference = StandardsHit["reference"];

const standardStatusNames = {
  current: "现行",
  unknown: "效力待核验",
  superseded: "已被替代",
  withdrawn: "已废止",
};

function clauseLocation(
  clause: string | null,
  first: number | null,
  last?: number | null,
) {
  const page =
    first == null
      ? "来源页未记录"
      : `来源第 ${first}${last && last > first ? `–${last}` : ""} 页`;
  return clause ? `条款 ${clause} · ${page}` : page;
}

export function StandardsPublishedSearch({
  owner,
  digest,
  revision,
  busy,
}: {
  owner: string;
  digest: string;
  revision: number;
  busy: boolean;
}) {
  const [input, setInput] = useState<StandardsSearchInput | null>(null);
  const [validation, setValidation] = useState("");
  const [hit, setHit] = useState<StandardsHit | null>(null);
  const [reference, setReference] = useState<Reference | null>(null);
  const reader = useRef<HTMLDialogElement>(null);
  const results = useQuery({
    queryKey: [
      "ndt-standards-published-search",
      owner,
      digest,
      revision,
      input,
    ],
    queryFn: input
      ? ({ signal }) => searchPublishedStandards(input, signal)
      : skipToken,
    gcTime: 0,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const modelAccessUnavailable =
    results.data?.model_readiness?.model_access_unavailable ?? 0;
  const clause = useQuery({
    queryKey: [
      "ndt-standards-published-clause",
      owner,
      digest,
      revision,
      reference,
    ],
    queryFn: reference
      ? ({ signal }) => readPublishedClause(reference, signal)
      : skipToken,
    gcTime: 0,
    retry: false,
    refetchOnWindowFocus: false,
  });

  function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const field = (name: string) => {
      const value = data.get(name);
      return typeof value === "string" ? value.trim() : "";
    };
    const query = field("query");
    const standardNumber = field("standard");
    const clauseNumber = field("clause");
    if (clauseNumber && !standardNumber) {
      setValidation("按条款号搜索时，请同时填写标准编号。");
      return;
    }
    if (!query && !standardNumber) {
      setValidation("请输入关键词或标准编号。");
      return;
    }
    setValidation("");
    const next = {
      query,
      standard_number: standardNumber || undefined,
      clause_number: clauseNumber || undefined,
    };
    setInput(next);
    if (
      input?.query === next.query &&
      input.standard_number === next.standard_number &&
      input.clause_number === next.clause_number
    ) {
      void results.refetch();
    }
  }

  function openClause(result: StandardsHit) {
    setHit(result);
    setReference(result.reference);
    reader.current?.showModal();
  }

  return (
    <section className={styles.group}>
      <h2>查已发布标准</h2>
      <form onSubmit={search} className={styles.search}>
        <label className={styles.field}>
          <span>关键词</span>
          <input name="query" maxLength={2000} placeholder="例如 超声检测" />
        </label>
        <label className={styles.field}>
          <span>标准编号</span>
          <input
            name="standard"
            maxLength={120}
            placeholder="例如 GB/T 11345"
          />
        </label>
        <label className={styles.field}>
          <span>条款号（与标准编号一起填）</span>
          <input name="clause" maxLength={120} placeholder="例如 5.2.1" />
        </label>
        <button
          className={styles.primary}
          type="submit"
          disabled={busy || results.isFetching}
        >
          搜索
        </button>
      </form>
      {validation && <p role="alert">{validation}</p>}
      {results.isFetching && <p role="status">正在检索已发布标准…</p>}
      {results.isError && <p role="alert">{results.error.message}</p>}
      {results.isSuccess && results.data.results.length === 0 && (
        <p role="status">没有找到可查看的条款。</p>
      )}
      {results.isSuccess && modelAccessUnavailable > 0 && (
        <p role="status">
          本次命中中有 {modelAccessUnavailable} 份标准的许可不含模型读取。
        </p>
      )}
      {results.isSuccess && results.data.results.length > 0 && (
        <ul className={styles.results}>
          {results.data.results.map((result) => (
            <li
              key={`${result.reference.document_id}:${result.reference.anchor}`}
            >
              <strong>
                {result.standard_number} {result.edition} · {result.title}
              </strong>
              <p className={styles.muted}>
                {clauseLocation(result.locator, result.page)} ·{" "}
                {standardStatusNames[result.status]}
              </p>
              <p>{result.snippet}</p>
              <button
                type="button"
                className={styles.button}
                disabled={busy}
                onClick={() => openClause(result)}
              >
                阅读条款
              </button>
            </li>
          ))}
        </ul>
      )}
      <dialog
        className={styles.reader}
        aria-labelledby="published-standard-reader"
        ref={reader}
        onClose={() => {
          setHit(null);
          setReference(null);
        }}
      >
        <header>
          <h2 id="published-standard-reader">条款原文</h2>
          <button
            type="button"
            className={styles.button}
            onClick={() => reader.current?.close()}
          >
            关闭
          </button>
        </header>
        {hit && (
          <p>
            {hit.standard_number} {hit.edition} · {hit.title}
          </p>
        )}
        {reference && clause.isPending && <p role="status">正在读取条款…</p>}
        {clause.isError && (
          <>
            <p role="alert">{clause.error.message}</p>
            <button
              type="button"
              className={styles.button}
              onClick={() => void clause.refetch()}
            >
              重试
            </button>
          </>
        )}
        {clause.isSuccess && (
          <>
            <p className={styles.muted}>
              {clauseLocation(
                clause.data.location.clause_number,
                clause.data.location.source_page,
                clause.data.location.source_page_end,
              )}
              {clause.data.location.printed_page_label &&
                ` · 文内页码 ${clause.data.location.printed_page_label}`}
            </p>
            <pre>{clause.data.content}</pre>
            {clause.data.pagination.truncated && (
              <div className={styles.toolbar}>
                <button
                  type="button"
                  className={styles.button}
                  disabled={!clause.data.pagination.previous_reference}
                  onClick={() =>
                    setReference(clause.data.pagination.previous_reference)
                  }
                >
                  上一段
                </button>
                <button
                  type="button"
                  className={styles.button}
                  disabled={!clause.data.pagination.next_reference}
                  onClick={() =>
                    setReference(clause.data.pagination.next_reference)
                  }
                >
                  下一段
                </button>
              </div>
            )}
          </>
        )}
      </dialog>
    </section>
  );
}
