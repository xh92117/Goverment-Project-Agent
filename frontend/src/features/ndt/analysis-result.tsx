"use client";

import { useQuery } from "@tanstack/react-query";
import Image from "next/image";
import { useState } from "react";

import { AnalysisExportMenu } from "./analysis-export-menu";
import { IaeContourRuler } from "./iae-contour-ruler";
import { analysisImageUrl, analysisResultUrl, getAnalysisResult, ndtKey, type AnalysisResult } from "./workbench-api";

import styles from "./software-workbench.module.css";

export const TELEGRAPHPOLE_RECIPE_ID = "telegraphpole.analyze-original";

const errors: Record<string, string> = {
  license_invalid: "厂商授权无效或已过期。更新授权文件后重试。",
  runtime_unavailable: "SDK 安装文件或版本不匹配。核对软件安装后重试。",
  plugin_unavailable: "插件执行器未部署或与登记摘要不一致。",
  plugin_version_unavailable: "任务提交时的插件版本不可用。",
  plugin_version_changed: "插件执行器与任务提交时固定的版本不一致。",
  sdk_version_changed: "厂商 SDK 与任务提交时固定的版本不一致。",
  invalid_plugin_reply: "插件返回的回执不符合协议。",
  plugin_process_failed: "插件进程运行失败，请核对安装和运行环境。",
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
  result_image_invalid: "原始 BMP 无法读取，或尺寸与任务参数不一致。",
  worker_interrupted: "后台执行被中断，请核查后重新运行。",
  stop_unconfirmed: "未能确认执行进程全部停止，需要管理员核查。",
  process_control_unavailable: "系统进程管理不可用，未继续执行 SDK。",
};

export function analysisErrorMessage(code: string): string {
  return errors[code] ?? "执行未成功，请核对运行记录。";
}

const iaeParameterValues: Record<string, string> = {
  sdk_default: "SDK 默认",
  fft: "FFT",
  fftms: "FFTms",
  mem: "MEM",
};

const coordinate = new Intl.NumberFormat("zh-CN", { maximumSignificantDigits: 7, useGrouping: false });

export function AnalysisImageResult({
  project,
  result,
  previous = false,
  exportContainer,
}: {
  project: string;
  result: AnalysisResult;
  previous?: boolean;
  exportContainer?: HTMLElement | null;
}) {
  const [failedPreview, setFailedPreview] = useState("");
  if (!result.images) return null;
  const { width, height } = result.images.preview;
  const preview = analysisImageUrl(project, result.analysis_id, "preview");
  const method = result.provenance.parameter_resolution?.effective_parameters.analysis_method?.value;
  const data = result.iae_result;
  const isIae = Boolean(data) || result.provenance.software_id === "iae";
  const imageLabel = isIae ? "冲击回波频谱等值线图" : "厂商分析图像";
  const original = (
    <a className={styles.actionLink} href={analysisImageUrl(project, result.analysis_id, "original")} download>
      下载原始 BMP
    </a>
  );

  return (
    <figure className={styles.analysisImage}>
      <figcaption>
        <strong>{previous ? `上一次完成的${imageLabel}` : imageLabel}</strong>
        <span>{method && `${iaeParameterValues[String(method)] ?? method} · `}{width} × {height} 像素 · 任务 <code>{result.analysis_id}</code></span>
      </figcaption>
      {data ? (
        <IaeContourRuler
          key={preview}
          axes={data.axes}
          previewUrl={preview}
          imageWidth={width}
          filename={"iae-contour-" + result.analysis_id + ".png"}
          exportContainer={exportContainer}
        >
          {original}
          <a className={styles.actionLink} href={analysisResultUrl(project, result.analysis_id)} download>
            下载结果 JSON
          </a>
        </IaeContourRuler>
      ) : (
        <>
          {failedPreview === preview ? <p role="alert">图像预览暂不可读取。</p> : (
            <Image
              src={preview}
              alt={imageLabel}
              width={width}
              height={height}
              unoptimized
              onError={() => setFailedPreview(preview)}
            />
          )}
          <AnalysisExportMenu container={exportContainer}>{original}</AnalysisExportMenu>
        </>
      )}
      {data && (
        <p>
          {data.mileage.last_point_m !== null && (
            <>测点里程 {coordinate.format(data.evaluation.mileage_start_m)}–{coordinate.format(data.mileage.last_point_m)} m · </>
          )}
          图像纵轴 {coordinate.format(data.axes.y_start)}–{coordinate.format(data.axes.y_end)} m
          {data.axes.x_quantity === "depth" && (
            <> · 图像深度 {coordinate.format(data.axes.x_start)}–{coordinate.format(data.axes.x_end)} m</>
          )}
          {data.mileage.filename_range_m && (
            <> · 文件名 {data.mileage.filename_range_m.map((value) => coordinate.format(value)).join("–")} m
              {data.mileage.filename_matches_points === false && "（与测点里程不一致）"}
            </>
          )}
        </p>
      )}
      {!data && result.warnings[0] && <p className={styles.muted}>{result.warnings[0]}</p>}
    </figure>
  );
}

export function RecordResultsTable({
  records,
  total,
}: {
  records: AnalysisResult["record_results"];
  total: number;
}) {
  const byIndex = new Map<number, Record<string, unknown>>();
  const otherRecords: Array<Record<string, unknown>> = [];
  const declaredTotal = Number.isFinite(total) ? Math.max(0, Math.floor(total)) : 0;
  let count = declaredTotal;
  for (const record of records ?? []) {
    const { record_index, measurements } = record;
    if (typeof record_index === "number" && Number.isInteger(record_index) && record_index >= 0 &&
      measurements && typeof measurements === "object" && !Array.isArray(measurements)) {
      byIndex.set(record_index, measurements as Record<string, unknown>);
      count = Math.max(count, record_index + 1);
    } else otherRecords.push(record);
  }
  const columns = Array.from(new Set(Array.from(byIndex.values()).flatMap((item) => Object.keys(item))));
  const indices = declaredTotal > 0
    ? Array.from({ length: Math.min(count, 800) }, (_, index) => index)
    : [...byIndex.keys()].sort((left, right) => left - right).slice(0, 800);
  if (!indices.length && !otherRecords.length) return null;
  return (
    <div className={styles.recordResults}>
      <h4>逐条记录结果</h4>
      {indices.length > 0 && <div className={styles.tableScroll}>
        <table className={styles.metrics}>
          <thead>
            <tr>
              <th scope="col">记录</th>
              {columns.length > 0 ? columns.map((key) => <th key={key} scope="col">{key}</th>) : <th scope="col">分析值</th>}
            </tr>
          </thead>
          <tbody>
            {indices.map((index) => {
              const item = byIndex.get(index);
              return (
                <tr key={index}>
                  <th scope="row">{index + 1}</th>
                  {columns.length > 0
                    ? columns.map((key) => <td key={key}>{item?.[key] == null ? "—" : formatVendorValue(item[key])}</td>)
                    : <td className={styles.muted}>SDK 未返回逐条分析值</td>}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>}
      {otherRecords.length > 0 && <details>
        <summary>厂商记录原始字段</summary>
        <pre className={styles.json}>{JSON.stringify(otherRecords, null, 2)}</pre>
      </details>}
    </div>
  );
}

export function formatVendorValue(value: unknown) {
  return typeof value === "object" && value !== null ? JSON.stringify(value) : String(value);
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
  recipe,
}: {
  owner: string;
  project: string;
  analysis: string;
  recipe: string;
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
  if (result.analysis_id !== analysis) return <p role="alert">执行记录与所选任务不一致。</p>;

  const isPoleResult = recipe === TELEGRAPHPOLE_RECIPE_ID;
  const resultFields: ReadonlyArray<readonly [string, string, string]> = isPoleResult
    ? fields
    : Object.keys(result.vendor_result ?? {}).map((key) => [key, key, "—"]);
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
      {result.images && <AnalysisImageResult project={project} result={result} />}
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
                {resultFields
                  .filter(([key]) => result.vendor_result?.[key] !== undefined)
                  .map(([key, label, unit]) => (
                    <tr key={key}>
                      <th scope="row">{label}</th>
                      <td>{formatVendorValue(result.vendor_result![key])}</td>
                      <td>{unit}</td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
          <RecordResultsTable records={result.record_results} total={isPoleResult ? Number(result.vendor_result.roundCount ?? 0) : 0} />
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
