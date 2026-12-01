import { useState } from "react";

import type {
  Scope,
  StandardRecall,
  StandardRecallHit,
  StandardRecallRead,
  StandardReference,
  StandardStatus,
} from "./library-api";
import { ReaderDialog } from "./library-document-dialog";

import styles from "./library-workspace.module.css";

const statusLabels: Record<StandardStatus, string> = {
  current: "现行",
  unknown: "待核验",
  superseded: "已替代",
  withdrawn: "已废止",
};
const sourceLabels: Record<StandardRecallHit["source"], string> = {
  library: "文档库中的标准",
  corpus: "公共迁入标准库",
  legacy: "历史标准库",
};

export function LibraryStandardsRecall({
  scope,
  busy,
  run,
  request,
}: {
  scope: Scope;
  busy: boolean;
  run: (action: () => Promise<void>) => Promise<void>;
  request: <T>(path: string, body: unknown) => Promise<T>;
}) {
  const [query, setQuery] = useState("");
  const [number, setNumber] = useState("");
  const [method, setMethod] = useState("");
  const [clause, setClause] = useState("");
  const [edition, setEdition] = useState("");
  const [validOn, setValidOn] = useState("");
  const [status, setStatus] = useState("");
  const [strategy, setStrategy] = useState("auto");
  const [result, setResult] = useState<StandardRecall | null>(null);
  const [opened, setOpened] = useState<{
    hit: StandardRecallHit;
    read: StandardRecallRead;
  } | null>(null);

  async function read(hit: StandardRecallHit, reference: StandardReference) {
    const read = await request<StandardRecallRead>(
      "/standards-recall/evidence",
      reference,
    );
    setOpened({ hit, read });
  }

  const scopeLabel = scope === "public" ? "公共范围" : "个人范围";
  return (
    <div className={styles.grid}>
      <section>
        <h2>{scopeLabel} · 已启用标准</h2>
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void run(async () => {
              setOpened(null);
              setResult(null);
              setResult(
                await request<StandardRecall>("/standards-recall", {
                  query: query.trim(),
                  strategy,
                  ...(number.trim() ? { standard_number: number.trim() } : {}),
                  ...(method.trim() ? { method: method.trim() } : {}),
                  ...(clause.trim() ? { clause_number: clause.trim() } : {}),
                  ...(edition.trim() ? { edition: edition.trim() } : {}),
                  ...(validOn ? { valid_on: validOn } : {}),
                  ...(status ? { statuses: [status] } : {}),
                }),
              );
            });
          }}
        >
          <fieldset className={styles.parameterFields} disabled={busy}>
            <label className={styles.field}>
              <span>问题</span>
              <textarea
                value={query}
                maxLength={2000}
                onChange={(event) => setQuery(event.target.value)}
              />
            </label>
            <label className={styles.field}>
              <span>标准编号</span>
              <input
                value={number}
                required={Boolean(clause.trim())}
                maxLength={120}
                onChange={(event) => setNumber(event.target.value)}
              />
            </label>
            <label className={styles.field}>
              <span>试验方法</span>
              <input
                value={method}
                maxLength={160}
                onChange={(event) => setMethod(event.target.value)}
              />
            </label>
            <details>
              <summary>检索策略与筛选</summary>
              <label className={styles.field}>
                <span>条款编号（需同时填写标准编号）</span>
                <input
                  value={clause}
                  maxLength={120}
                  onChange={(event) => setClause(event.target.value)}
                />
              </label>
              <label className={styles.field}>
                <span>版本</span>
                <input
                  value={edition}
                  maxLength={120}
                  onChange={(event) => setEdition(event.target.value)}
                />
              </label>
              <label className={styles.field}>
                <span>有效日期</span>
                <input
                  type="date"
                  value={validOn}
                  onChange={(event) => setValidOn(event.target.value)}
                />
              </label>
              <label className={styles.field}>
                <span>效力状态</span>
                <select
                  value={status}
                  onChange={(event) => setStatus(event.target.value)}
                >
                  <option value="">按业务检索规则</option>
                  {Object.entries(statusLabels).map(([value, label]) => (
                    <option key={value} value={value}>
                      {label}
                    </option>
                  ))}
                </select>
              </label>
              <label className={styles.field}>
                <span>检索策略</span>
                <select
                  value={strategy}
                  onChange={(event) => setStrategy(event.target.value)}
                >
                  <option value="auto">自动</option>
                  <option value="keyword">关键词</option>
                  <option value="hybrid">混合检索</option>
                </select>
              </label>
            </details>
            <button
              type="submit"
              className={styles.primary}
              disabled={
                !(query.trim() || number.trim() || method.trim()) ||
                Boolean(clause.trim() && !number.trim())
              }
            >
              检索已启用标准
            </button>
          </fieldset>
        </form>
      </section>
      <section>
        <h2>标准检索结果</h2>
        {result && (
          <>
            <p className={styles.muted}>
              {result.count} 条正文命中 · {result.elapsed_ms} ms
              {result.statuses?.length
                ? ` · 效力筛选 ${result.statuses.map((value) => statusLabels[value]).join("、")}`
                : ""}
            </p>
            <p className={styles.muted}>
              {[
                [sourceLabels.library, result.generation],
                ...(scope === "public"
                  ? [[sourceLabels.corpus, result.corpus_generation]]
                  : []),
                [sourceLabels.legacy, result.legacy_generation],
              ]
                .filter(([, version]) => version)
                .map(([source, version]) => `${source} · ${version!.slice(-8)}`)
                .join(" / ") || "本次无可用来源版本"}
            </p>
            {result.warnings.includes("standards_corpus_unavailable") && (
              <p className={styles.notice}>公共迁入标准库暂不可用。</p>
            )}
            {!!result.corpus_retrieval?.catalog_matches?.length && (
              <section>
                <h3>公共迁入标准目录</h3>
                {result.corpus_retrieval.catalog_matches.map((match) => (
                  <p key={match.standard_id} className={styles.step}>
                    {match.standard_id} · {match.title} ·{" "}
                    {statusLabels[match.status]} ·{" "}
                    {match.availability === "published_body"
                      ? "有发布正文"
                      : "仅目录"}
                  </p>
                ))}
              </section>
            )}
            {!result.results.length && (
              <p className={styles.empty}>
                未找到符合本次筛选和许可的标准正文。
              </p>
            )}
            {result.results.map((hit) => (
              <article
                className={styles.hit}
                key={JSON.stringify(hit.reference)}
              >
                <h3>{hit.title}</h3>
                <p className={styles.muted}>
                  {[
                    hit.standard_number,
                    hit.edition,
                    hit.locator,
                    hit.page && `第 ${hit.page} 页`,
                    sourceLabels[hit.source],
                    statusLabels[hit.status],
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </p>
                <button
                  type="button"
                  className={styles.button}
                  disabled={busy}
                  onClick={() => void run(() => read(hit, hit.reference))}
                >
                  核对标准原文
                </button>
              </article>
            ))}
          </>
        )}
      </section>
      {opened && (
        <ReaderDialog
          title={`标准原文 · ${opened.hit.title}`}
          onClose={() => setOpened(null)}
        >
          <div className={styles.readerBody}>
            <p className={styles.muted}>
              {statusLabels[opened.read.status]}
              {opened.read.pagination?.truncated ? " · 条款片段" : ""}
            </p>
            <pre className={styles.preview}>{opened.read.content}</pre>
            <div className={styles.toolbar}>
              {(
                [
                  ["上一片段", opened.read.pagination?.previous_reference],
                  ["下一片段", opened.read.pagination?.next_reference],
                ] as const
              ).map(
                ([label, reference]) =>
                  reference && (
                    <button
                      key={label}
                      type="button"
                      className={styles.button}
                      disabled={busy}
                      onClick={() =>
                        void run(() => read(opened.hit, reference))
                      }
                    >
                      {label}
                    </button>
                  ),
              )}
            </div>
          </div>
        </ReaderDialog>
      )}
    </div>
  );
}
