"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { libraryApi } from "./library-api";
import type { Hit, Recall, Scope, StandardStatus } from "./library-api";

import styles from "./library-workspace.module.css";

const standardStatuses: Record<StandardStatus, string> = {
  current: "现行",
  unknown: "状态待核验",
  superseded: "已替代",
  withdrawn: "已废止",
};

export function LibraryContentSearch({
  owner,
  scope,
  active,
  revision,
  busy,
  onOpen,
}: {
  owner: string;
  scope: Scope;
  active: string | null;
  revision: number;
  busy: boolean;
  onOpen: (hit: Hit) => void;
}) {
  const [input, setInput] = useState("");
  const [submittedQuery, setSubmittedQuery] = useState("");
  const search = useQuery({
    queryKey: [
      "ndt-library-content-search",
      owner,
      scope,
      active,
      revision,
      submittedQuery,
    ],
    enabled: Boolean(active && submittedQuery),
    queryFn: ({ signal }) =>
      libraryApi<Recall>(
        scope,
        "/recall",
        {
          search: {
            query: submittedQuery,
            strategy: "keyword",
            limit: 10,
            candidate_limit: 30,
            rerank: false,
            max_model_calls: 0,
            statuses: Object.keys(standardStatuses),
          },
        },
        undefined,
        signal,
      ),
    retry: false,
    refetchOnWindowFocus: false,
  });

  if (!active) return <p className={styles.empty}>启用资料后即可查找内容。</p>;

  return (
    <section aria-label="查找内容">
      <form
        className={styles.contentSearchForm}
        onSubmit={(event) => {
          event.preventDefault();
          const query = input.trim();
          if (!query) return;
          if (query === submittedQuery) void search.refetch();
          else setSubmittedQuery(query);
        }}
      >
        <input
          type="search"
          aria-label="搜索资料正文"
          placeholder="输入关键词或条款号"
          value={input}
          maxLength={2000}
          onChange={(event) => setInput(event.target.value)}
        />
        <button
          type="submit"
          className={styles.primary}
          disabled={!input.trim()}
        >
          搜索
        </button>
      </form>

      {submittedQuery && (
        <>
          {search.isFetching && (
            <p role="status" className={styles.muted}>
              正在搜索…
            </p>
          )}
          {!search.isFetching && search.isError && (
            <p role="alert" className={styles.error}>
              搜索失败，请点击「搜索」重试。
            </p>
          )}
          {!search.isFetching && !search.isError && search.data && (
            <>
              <h2>搜索结果</h2>
              <p className={styles.muted} role="status">
                “{submittedQuery}” · {search.data.results.length} 条结果
              </p>
              {search.data.results.length === 0 ? (
                <p className={styles.empty}>
                  没有找到相关内容，试试更短的关键词。
                </p>
              ) : (
                <ul className={styles.contentSearchResults}>
                  {search.data.results.map((hit) => {
                    const { location, reference } = hit;
                    const standard = hit.metadata.standard;
                    const details = [
                      standard?.standard_number,
                      hit.edition !== "未标注" ? hit.edition : null,
                      location.title !== hit.title ? location.title : null,
                      location.page ? `第 ${location.page} 页` : null,
                      standard ? standardStatuses[standard.status] : null,
                      hit.wiki ? "模型整理" : null,
                      location.edited ? "人工调整" : null,
                    ].filter(Boolean);
                    let action = "核对原文";
                    if (hit.wiki) action = "查看整理页";
                    else if (location.edited) action = "查看调整内容";
                    return (
                      <li
                        key={`${reference.document_id}:${reference.revision}:${reference.anchor}`}
                      >
                        <h3>{hit.title}</h3>
                        {details.length > 0 && (
                          <p className={styles.muted}>{details.join(" · ")}</p>
                        )}
                        {hit.content && (
                          <p className={styles.contentSearchExcerpt}>
                            {hit.content}
                          </p>
                        )}
                        <button
                          type="button"
                          className={styles.button}
                          disabled={busy}
                          onClick={() => onOpen(hit)}
                        >
                          {action}
                        </button>
                      </li>
                    );
                  })}
                </ul>
              )}
            </>
          )}
        </>
      )}
    </section>
  );
}
