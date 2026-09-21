"use client";

import { useQuery } from "@tanstack/react-query";

import { analysisResultUrl, getAnalysisResult, ndtKey, type AnalysisResult } from "./workbench-api";

import styles from "./software-workbench.module.css";

const errors: Record<string, string> = {
  license_invalid: "厂商授权无效或已过期。更新授权文件后重试。",
  runtime_unavailable: "SDK 安装文件或版本不匹配。核对软件安装后重试。",
  application_control_blocked: "Windows 应用控制阻止了分析程序，请由供应商提供可信签名程序。",
  parameter_runtime_unverified: "参数程序尚未通过可信签名与调用验证，本次未执行分析。",
  invalid_parameters: "分析参数不完整或取值不正确，请重新检查参数。",
  runtime_changed: "运行库在准备过程中发生变化，请检查安装文件。",
  cancelled: "执行已停止，没有接纳本次结果。",
  timeout: "运行超过时限，执行进程已停止。可核对数据后重试。",
  output_limit: "厂商输出超过上限，执行已停止。",
  vendor_open_failed: "厂商程序未能正常打开文件，请核对成对原件。",
  vendor_process_failed: "厂商程序运行失败，请核对 SDK 运行环境与输入。",
  invalid_vendor_result: "厂商返回结果不符合已接入的格式，未接纳为分析结果。",
  input_modified_by_vendor: "厂商程序改变了工作副本，本次输出未被接纳。",
  input_changed: "输入副本与原件摘要不一致，未执行分析。",
  input_or_environment_changed: "输入、软件版本或项目状态已改变，请重新检查。",
  input_unavailable: "无法读取指定版本的输入。",
  result_storage_failed: "结果保存失败，未记录为成功任务。",
  worker_interrupted: "后台执行被中断，请核查后重新运行。",
  stop_unconfirmed: "未能确认执行进程全部停止，需要管理员核查。",
  process_control_unavailable: "系统进程管理不可用，未继续执行 SDK。",
};

export function analysisErrorMessage(code: string): string {
  return errors[code] ?? "执行未成功，请核对运行记录。";
}

export function RecordResultsTable({
  records,
  total,
}: {
  records: AnalysisResult["record_results"];
  total: number;
}) {
  const byIndex = new Map(records?.map((item) => [item.record_index, item]) ?? []);
  const columns = Array.from(new Set(records?.flatMap((item) => Object.keys(item.measurements)) ?? []));
  const count = Math.min(
    Math.max(total, ...Array.from(byIndex.keys(), (index) => index + 1), 0),
    800,
  );
  if (count === 0) return null;
  return (
    <div className={styles.recordResults}>
      <h4>逐条记录结果</h4>
      <div className={styles.tableScroll}>
        <table className={styles.metrics}>
          <thead>
            <tr>
              <th scope="col">记录</th>
              {columns.length > 0 ? columns.map((key) => <th key={key} scope="col">{key}</th>) : <th scope="col">分析值</th>}
            </tr>
          </thead>
          <tbody>
            {Array.from({ length: count }, (_, index) => {
              const item = byIndex.get(index);
              return (
                <tr key={index}>
                  <th scope="row">{index + 1}</th>
                  {columns.length > 0
                    ? columns.map((key) => <td key={key}>{item?.measurements[key] ?? "—"}</td>)
                    : <td className={styles.muted}>SDK 未返回逐条分析值</td>}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}

const fields = [
  ["roundCount", "记录数", "组"],
  ["channelCount", "通道数", "通道"],
  ["scanPoints", "采样点数", "点"],
  ["Fcu", "Fcu", "待确认"],
  ["fB", "fB", "待确认"],
  ["fL", "fL", "待确认"],
  ["finclination", "finclination", "待确认"],
] as const;

export function AnalysisResultPanel({
  owner,
  project,
  analysis,
}: {
  owner: string;
  project: string;
  analysis: string;
}) {
  const query = useQuery({
    queryKey: [...ndtKey(owner, project), "analysis-result", analysis],
    queryFn: ({ signal }) => getAnalysisResult(project, analysis, signal),
    gcTime: 0,
    retry: false,
  });
  if (query.isPending) return <p role="status">正在读取执行结果…</p>;
  if (query.error)
    return (
      <p role="alert">
        执行记录暂不可读取：{String(query.error)}{" "}
        <button onClick={() => void query.refetch()}>重新读取</button>
      </p>
    );
  const result = query.data;
  return (
    <section className={styles.execution} aria-label="SDK 运行结果">
      {result.error_code && (
        <p role="alert">
          {analysisErrorMessage(result.error_code)}
        </p>
      )}
      {result.elapsed_seconds !== null && (
        <p>本次运行用时 {result.elapsed_seconds} 秒</p>
      )}
      {result.vendor_result && (
        <>
          <h3>厂商原始结果</h3>
          <p>{result.warnings[0]}</p>
          <div className={styles.tableScroll}>
            <table className={styles.metrics}>
              <caption className={styles.muted}>
                字段原值 · 未作工程判定
              </caption>
              <thead>
                <tr>
                  <th scope="col">字段</th>
                  <th scope="col">返回值</th>
                  <th scope="col">单位</th>
                </tr>
              </thead>
              <tbody>
                {fields
                  .filter(([key]) => result.vendor_result?.[key] !== undefined)
                  .map(([key, label, unit]) => (
                    <tr key={key}>
                      <th scope="row">{label}</th>
                      <td>{String(result.vendor_result![key])}</td>
                      <td>{unit}</td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
          <RecordResultsTable records={result.record_results} total={Number(result.vendor_result.roundCount ?? 0)} />
          <a
            className={styles.actionLink}
            href={analysisResultUrl(project, analysis)}
            download
          >
            下载厂商 JSON
          </a>
          <details>
            <summary>完整 JSON</summary>
            <pre className={styles.json}>{result.vendor_json}</pre>
          </details>
        </>
      )}
      <details>
        <summary>结果来源与版本</summary>
        {result.result_id && <p>结果 ID {result.result_id}</p>}
        <p>执行器 {result.adapter_version}</p>
        <p>结果摘要 {result.output_sha256}</p>
        <pre className={styles.json}>
          {JSON.stringify(result.provenance, null, 2)}
        </pre>
        {result.warnings.slice(1).map((warning) => (
          <p key={warning}>{warning}</p>
        ))}
      </details>
    </section>
  );
}
