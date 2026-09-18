"use client";

import { useQuery } from "@tanstack/react-query";
import { useRef, useState } from "react";

import { apiUrl } from "@/shared/api/client";
import { createId } from "@/shared/lib/ids";

import {
  datasetPath,
  getDataset,
  getPreview,
  importDataset,
  listDatasets,
  readOac,
  validateDataset,
  type Dataset,
  type WaveformKind,
} from "./datasets-api";
import { useNdtScope } from "./hooks";
import { ndtKey } from "./workbench-api";

import styles from "./workbench.module.css";

const statusLabel = {
  valid: "文件校验通过",
  invalid: "文件校验失败",
  needs_parameters: "待补充格式或参数",
};

export function Datasets({
  owner,
  project,
}: {
  owner: string;
  project: string;
}) {
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState("");
  const [upload, setUpload] = useState<{ file: File; key: string } | null>(
    null,
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const fileInput = useRef<HTMLInputElement>(null);
  const signal = useNdtScope(owner, `${project}:datasets`);
  const items = useQuery({
    queryKey: [...ndtKey(owner, project), "datasets", offset],
    queryFn: ({ signal }) => listDatasets(project, offset, signal),
    gcTime: 0,
    retry: false,
  });
  async function send() {
    if (!upload || busy) return;
    const current = signal();
    setBusy(true);
    setError("");
    try {
      // Retain this file's key after an uncertain response so retry cannot duplicate intake.
      const result = await importDataset(
        project,
        upload.file,
        upload.key,
        current,
      );
      if (current.aborted) return;
      setSelected(result.dataset_id);
      setUpload(null);
      setOffset(0);
      if (fileInput.current) fileInput.current.value = "";
      await items.refetch();
    } catch (caught) {
      if (!current.aborted)
        setError(
          `上传未确认：${String(caught)}。可重试上传，或刷新数据集核对。`,
        );
    } finally {
      if (!current.aborted) setBusy(false);
    }
  }
  return (
    <section className={styles.datasets} aria-label="检测数据">
      <h3>检测数据</h3>
      {process.env.NEXT_PUBLIC_NDT_DATASET_IMPORT_ENABLED !== "false" && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void send();
          }}
        >
          <label>
            原始数据文件
            <input
              ref={fileInput}
              type="file"
              disabled={busy}
              onChange={(event) => {
                const file = event.target.files?.[0];
                setUpload(file ? { file, key: createId() } : null);
                setError("");
              }}
            />
          </label>
          <button disabled={busy || !upload}>
            {busy ? "正在上传…" : "上传原件"}
          </button>
        </form>
      )}
      {error && <p role="alert">{error}</p>}
      <button disabled={items.isFetching} onClick={() => void items.refetch()}>
        刷新数据集
      </button>
      {items.isPending && <p role="status">正在读取数据集…</p>}
      {items.error && <p role="alert">{String(items.error)}</p>}
      {items.data?.length === 0 && <p>此页没有检测数据。</p>}
      <div className={styles.tableWrap}>
        <table className={styles.table}>
          <thead>
            <tr>
              <th>数据文件</th>
              <th>校验状态</th>
            </tr>
          </thead>
          <tbody>
            {items.data?.map((item) => (
              <tr key={item.dataset_id}>
                <td>
                  <button
                    aria-pressed={selected === item.dataset_id}
                    onClick={() => setSelected(item.dataset_id)}
                  >
                    {item.filename} · v{item.version}
                  </button>
                </td>
                <td>{statusLabel[item.validation_status]}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <button
        disabled={offset === 0 || items.isFetching}
        onClick={() => setOffset(Math.max(0, offset - 50))}
      >
        上一页数据集
      </button>
      <button
        disabled={items.data?.length !== 50 || items.isFetching}
        onClick={() => setOffset(offset + 50)}
      >
        下一页数据集
      </button>
      {selected && (
        <DatasetDetail
          key={selected}
          owner={owner}
          project={project}
          dataset={selected}
          onValidated={() => {
            void items.refetch();
          }}
        />
      )}
    </section>
  );
}

function DatasetDetail({
  owner,
  project,
  dataset,
  onValidated,
}: {
  owner: string;
  project: string;
  dataset: string;
  onValidated: () => void;
}) {
  const [version, setVersion] = useState<number | null>(null);
  const [requestedVersion, setRequestedVersion] = useState("1");
  const snapshot = useQuery({
    queryKey: [...ndtKey(owner, project), "dataset", dataset, version],
    queryFn: ({ signal }) => getDataset(project, dataset, version, signal),
    gcTime: 0,
    retry: false,
  });
  return (
    <div>
      <form
        className={styles.datasetControls}
        onSubmit={(event) => {
          event.preventDefault();
          setVersion(Number(requestedVersion));
        }}
      >
        <label>
          历史数据版本
          <input
            type="number"
            min="1"
            step="1"
            required
            value={requestedVersion}
            onChange={(event) => setRequestedVersion(event.target.value)}
          />
        </label>
        <button>读取历史版本</button>
        <button
          type="button"
          onClick={() => {
            setVersion(null);
            void snapshot.refetch();
          }}
        >
          读取最新版本
        </button>
      </form>
      {snapshot.isPending && <p role="status">正在读取数据版本…</p>}
      {snapshot.error && (
        <p role="alert">读取版本失败：{String(snapshot.error)}</p>
      )}
      {snapshot.data && !snapshot.error && (
        <DatasetSnapshot
          key={`${snapshot.data.version}:${version === null}`}
          owner={owner}
          project={project}
          item={snapshot.data}
          historical={version !== null}
          onValidated={() => {
            void snapshot.refetch();
            onValidated();
          }}
        />
      )}
    </div>
  );
}

function DatasetSnapshot({
  owner,
  project,
  item,
  historical,
  onValidated,
}: {
  owner: string;
  project: string;
  item: Dataset;
  historical: boolean;
  onValidated: () => void;
}) {
  const [kind, setKind] = useState<WaveformKind | "">(
    item.waveform_format?.kind ?? "",
  );
  const [oac, setOac] = useState(item.waveform_format?.oac_text ?? "");
  const [busy, setBusy] = useState(false);
  const [reading, setReading] = useState(false);
  const [error, setError] = useState("");
  const oacRead = useRef(0);
  const retry = useRef<{ payload: string; key: string } | null>(null);
  const signal = useNdtScope(
    owner,
    `${project}:dataset:${item.dataset_id}:${item.version}`,
  );
  async function validate() {
    if (!kind || busy) return;
    const current = signal();
    const format = {
      kind,
      oac_text: kind === "bin-oac-f32le-v1" ? oac || null : null,
    };
    const payload = JSON.stringify(format);
    if (retry.current?.payload !== payload)
      retry.current = { payload, key: createId() };
    setBusy(true);
    setError("");
    try {
      await validateDataset(project, item, format, retry.current.key, current);
      if (!current.aborted) onValidated();
    } catch (caught) {
      if (!current.aborted)
        setError(
          `校验未确认：${String(caught)}。版本冲突时请读取最新版本后核对；网络中断可原样重试。`,
        );
    } finally {
      if (!current.aborted) setBusy(false);
    }
  }
  return (
    <section aria-label="数据版本详情">
      <h3>
        {item.filename} · 数据版本 {item.version}
      </h3>
      <p role="status">{statusLabel[item.validation_status]}</p>
      {item.errors.length > 0 && (
        <ul aria-label="校验问题">
          {item.errors.map((error, index) => (
            <li key={index}>{error}</li>
          ))}
        </ul>
      )}
      <details>
        <summary>原件、版本与参数来源</summary>
        <p>
          数据集：{item.dataset_id} · 原件：{item.raw_artifact_id}
        </p>
        <p>SHA256：{item.raw_sha256}</p>
        {item.companion && <>
          <p>配对原件：{item.companion.filename} · SHA256：{item.companion.sha256}</p>
          <p>成对输入摘要：{item.input_manifest_sha256}</p>
        </>}
        <p>
          {item.size_bytes} 字节 · 校验器 {item.validator_version}
        </p>
        {item.waveform && (
          <p>
            {item.waveform.records} 条记录 · 每条{" "}
            {item.waveform.points_per_record} 点 · {item.waveform.channels} 通道
            · 采样间隔 {item.waveform.sample_interval_us} μs ·{" "}
            {item.waveform.amplitude_unit}。来源：{item.waveform.source}
          </p>
        )}
        {Object.entries(item.parameters).map(([name, parameter]) => (
          <p key={name}>
            {name}：{parameter.value} {parameter.unit} · 来源：
            {parameter.source}
          </p>
        ))}
      </details>
      <div className={styles.datasetControls}>
        <a href={apiUrl(`${datasetPath(project, item.dataset_id)}/raw`)}>
          下载原件
        </a>
        {item.companion && <a href={apiUrl(`${datasetPath(project, item.dataset_id)}/companion?version=${item.version}`)}>下载 OAC3 原件</a>}
        {item.validation_status === "valid" &&
          item.source_format === "bin-oac-f32le-v1" && (
            <a
              href={apiUrl(
                `${datasetPath(project, item.dataset_id)}/exchange?version=${item.version}`,
              )}
            >
              下载逐点 CSV
            </a>
          )}
      </div>
      {!historical && !item.companion && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void validate();
          }}
        >
          <fieldset disabled={busy || reading}>
            <legend>格式校验</legend>
            <label>
              输入格式
              <select
                required
                value={kind}
                onChange={(event) =>
                  setKind(event.target.value as WaveformKind | "")
                }
              >
                <option value="">请选择文件格式</option>
                <option value="bin-oac-f32le-v1">
                  BIN + OAC（已确认方言）
                </option>
                <option value="waveform-csv-v1">逐点波形 CSV</option>
              </select>
            </label>
            {kind === "bin-oac-f32le-v1" && (
              <>
                <label>
                  OAC 元数据文件
                  <input
                    type="file"
                    accept=".oac,.OAC,.json"
                    onChange={(event) => {
                      const file = event.target.files?.[0];
                      if (!file) return;
                      const current = signal();
                      const readId = ++oacRead.current;
                      setReading(true);
                      setOac("");
                      setError("");
                      void readOac(file)
                        .then((text) => {
                          if (!current.aborted && readId === oacRead.current)
                            setOac(text);
                        })
                        .catch((caught: unknown) => {
                          if (!current.aborted) setError(String(caught));
                        })
                        .finally(() => {
                          if (!current.aborted) setReading(false);
                        });
                    }}
                  />
                </label>
                <label>
                  OAC 完整 JSON
                  <textarea
                    value={oac}
                    maxLength={16384}
                    rows={5}
                    onChange={(event) => setOac(event.target.value)}
                  />
                </label>
                <p>OAC 用于确认记录数、采样间隔和数据布局。</p>
              </>
            )}
            <button disabled={!kind}>
              {busy ? "正在校验…" : "校验并保存新版本"}
            </button>
          </fieldset>
        </form>
      )}
      {reading && <p role="status">正在读取 OAC…</p>}
      {error && <p role="alert">{error}</p>}
      {item.validation_status === "valid" && item.waveform && (
        <WaveformPreview owner={owner} project={project} item={item} />
      )}
      <p>
        文件校验通过仅确认输入格式。软件分析参数与正式结果仍待检测软件联调。
      </p>
    </section>
  );
}

function WaveformPreview({
  owner,
  project,
  item,
}: {
  owner: string;
  project: string;
  item: Dataset;
}) {
  const [record, setRecord] = useState(0);
  const [channel, setChannel] = useState(0);
  const preview = useQuery({
    queryKey: [
      ...ndtKey(owner, project),
      "preview",
      item.dataset_id,
      item.version,
      record,
      channel,
    ],
    queryFn: ({ signal }) =>
      getPreview(
        project,
        item.dataset_id,
        item.version,
        record,
        channel,
        signal,
      ),
    gcTime: 0,
    retry: false,
  });
  const data = preview.data;
  const points =
    !preview.error &&
    data?.status === "ready" &&
    data.dataset_id === item.dataset_id &&
    data.version === item.version &&
    data.record === record &&
    data.channel === channel
      ? data.points
      : [];
  const low = Math.min(...points.map((point) => point.voltage));
  const high = Math.max(...points.map((point) => point.voltage));
  const first = points[0]?.time_us ?? 0;
  const last = points.at(-1)?.time_us ?? 0;
  // Coordinate scaling only; values and decimation come from the version-bound server preview.
  const line = points
    .map(
      (point) =>
        `${40 + ((point.time_us - first) / (last - first || 1)) * 620},${high === low ? 120 : 210 - ((point.voltage - low) / (high - low)) * 180}`,
    )
    .join(" ");
  return (
    <section aria-label="原始波形预览">
      <h3>原始波形预览</h3>
      <div className={styles.datasetControls}>
        <label>
          记录序号（从 0 开始）
          <input
            type="number"
            min="0"
            max={(item.waveform?.records ?? 1) - 1}
            step="1"
            value={record}
            onChange={(event) => {
              const value = event.target.valueAsNumber;
              if (
                Number.isInteger(value) &&
                value >= 0 &&
                value < (item.waveform?.records ?? 0)
              )
                setRecord(value);
            }}
          />
        </label>
        <label>
          传感器
          <select
            value={channel}
            onChange={(event) => setChannel(Number(event.target.value))}
          >
            <option value="0">传感器 1</option>
            <option value="1">传感器 2</option>
          </select>
        </label>
      </div>
      {preview.isPending && <p role="status">正在读取波形…</p>}
      {preview.error && (
        <p role="alert">预览读取失败：{String(preview.error)}</p>
      )}
      <button
        disabled={preview.isFetching}
        onClick={() => void preview.refetch()}
      >
        刷新波形
      </button>
      {points.length > 0 ? (
        <figure>
          <svg
            className={styles.waveform}
            viewBox="0 0 700 260"
            role="img"
            aria-label={`原始电压波形，数据版本 ${item.version}，记录 ${record}，传感器 ${channel + 1}`}
          >
            <path d="M40 25V220H665" fill="none" stroke="currentColor" />
            <polyline
              points={line}
              fill="none"
              stroke="var(--c-accent)"
              strokeWidth="1.5"
            />
            <text x="40" y="18">
              {high.toPrecision(5)} V
            </text>
            <text x="40" y="245">
              {first} μs
            </text>
            <text x="660" y="245" textAnchor="end">
              {last} μs
            </text>
          </svg>
          <figcaption>
            预览 · v{item.version} · {points.length} 个原始抽样点 · 电压范围{" "}
            {low.toPrecision(5)} 至 {high.toPrecision(5)}{" "}
            V。时间零点为记录起点；均匀抽样不保证峰值保真，不能作为软件分析结果。
          </figcaption>
        </figure>
      ) : (
        !preview.isPending && !preview.error && <p>此版本暂无可用波形。</p>
      )}
    </section>
  );
}
