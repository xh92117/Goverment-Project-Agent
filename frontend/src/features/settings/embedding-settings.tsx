"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";

import { AUTH_STATE_QUERY_KEY } from "@/features/auth/auth-gate";
import { probeAuthState } from "@/features/auth/route-policy";
import { apiJson, jsonBody } from "@/shared/api/client";

export interface EmbeddingConnection {
  id: string | null;
  model: string;
  base_url: string;
  dimensions: number | null;
  batch_size: number;
  key_configured: boolean;
  enabled: boolean;
}
interface EmbeddingSettingsData {
  revision: number;
  default: EmbeddingConnection;
  pending: EmbeddingConnection | null;
}

export function EmbeddingSettings() {
  const auth = useQuery({
    queryKey: AUTH_STATE_QUERY_KEY,
    queryFn: probeAuthState,
    retry: false,
  });
  if (auth.isPending) return <p role="status">正在读取账号…</p>;
  if (
    auth.data?.kind !== "authenticated" ||
    auth.data.user.system_role !== "admin"
  )
    return <p>向量模型连接由管理员配置。</p>;
  return (
    <ManagedEmbeddingSettings
      key={auth.data.user.id}
      owner={auth.data.user.id}
    />
  );
}

function ManagedEmbeddingSettings({ owner }: { owner: string }) {
  const query = useQuery({
    queryKey: ["embedding-settings", owner],
    queryFn: () => apiJson<EmbeddingSettingsData>("/api/settings/embedding"),
    retry: false,
  });
  if (query.isPending) return <p role="status">正在读取向量模型配置…</p>;
  if (query.error) return <p role="alert">{query.error.message}</p>;
  return (
    <EmbeddingForm key={query.data.revision} data={query.data} owner={owner} />
  );
}

function EmbeddingForm({
  data,
  owner,
}: {
  data: EmbeddingSettingsData;
  owner: string;
}) {
  const client = useQueryClient();
  const connection = data.pending ?? data.default;
  const [model, setModel] = useState(connection.model);
  const [url, setUrl] = useState(connection.base_url);
  const [dimensions, setDimensions] = useState(connection.dimensions ?? 1024);
  const [batch, setBatch] = useState(connection.batch_size);
  const [key, setKey] = useState("");
  const [edited, setEdited] = useState(false);
  const [testMessage, setTestMessage] = useState("");
  const requestId = useRef<string | null>(null);
  const save = useMutation({
    mutationFn: () =>
      apiJson<EmbeddingSettingsData>("/api/settings/embedding", {
        method: "PUT",
        body: jsonBody({
          expected_revision: data.revision,
          model: model.trim(),
          base_url: url.trim(),
          dimensions,
          batch_size: batch,
          ...(key.trim() ? { api_key: key.trim() } : {}),
        }),
      }),
    onSuccess: (result) => {
      client.setQueryData(["embedding-settings", owner], result);
      void client.invalidateQueries({ queryKey: ["embedding-options"] });
    },
  });
  const test = useMutation({
    mutationFn: () => {
      requestId.current ??= crypto.randomUUID();
      return apiJson<{ state: string; message: string }>(
        "/api/settings/embedding/test",
        {
          method: "POST",
          body: jsonBody({
            profile: data.pending?.id,
            request_id: requestId.current,
          }),
        },
      );
    },
    onSuccess: (result) => setTestMessage(result.message),
  });
  const busy = save.isPending || test.isPending;
  return (
    <section aria-label="向量模型配置">
      <p>配置在知识库候选版本启用后生效。</p>
      <p>默认连接：{data.default.enabled ? data.default.model : "未配置"}</p>
      {data.pending && <p role="status">待验证配置：{data.pending.model}</p>}
      <form
        onSubmit={(event) => {
          event.preventDefault();
          save.mutate();
        }}
        onChange={() => setEdited(true)}
      >
        <fieldset disabled={busy} className="embedding-fields">
          <label className="form-row">
            <span>模型名称</span>
            <input
              className="form-input"
              required
              value={model}
              onChange={(e) => setModel(e.target.value)}
            />
          </label>
          <label className="form-row">
            <span>API 地址</span>
            <input
              className="form-input"
              type="url"
              required
              value={url}
              onChange={(e) => setUrl(e.target.value)}
            />
          </label>
          <label className="form-row">
            <span>
              API Key{connection.key_configured ? "（已配置，留空保留）" : ""}
            </span>
            <input
              className="form-input"
              type="password"
              autoComplete="new-password"
              required={!connection.key_configured}
              value={key}
              onChange={(e) => setKey(e.target.value)}
            />
          </label>
          <label className="form-row">
            <span>向量维度</span>
            <input
              className="form-input"
              type="number"
              required
              min={1}
              max={16384}
              value={dimensions}
              onChange={(e) => setDimensions(Number(e.target.value))}
            />
          </label>
          <label className="form-row">
            <span>每批分段数</span>
            <input
              className="form-input"
              type="number"
              required
              min={1}
              max={256}
              value={batch}
              onChange={(e) => setBatch(Number(e.target.value))}
            />
          </label>
          <div className="embedding-actions">
            <button type="submit" className="primary-btn">
              {save.isPending ? "正在保存…" : "保存待验证配置"}
            </button>
            <button
              type="button"
              className="ghost-btn"
              disabled={!data.pending || edited}
              onClick={() => test.mutate()}
            >
              {test.isPending
                ? "正在测试…"
                : test.isError
                  ? "核对上次测试"
                  : "测试连接"}
            </button>
            {test.data?.state === "failed_or_unknown" && (
              <button
                type="button"
                className="ghost-btn"
                onClick={() => {
                  requestId.current = null;
                  test.mutate();
                }}
              >
                重新测试（新请求）
              </button>
            )}
          </div>
        </fieldset>
      </form>
      {(save.error ?? test.error) && (
        <p role="alert">{(save.error ?? test.error)?.message}</p>
      )}
      {testMessage && <p role="status">{testMessage}</p>}
    </section>
  );
}
