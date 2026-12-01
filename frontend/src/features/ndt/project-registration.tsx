import type {
  NdtProjectMetadata,
  NdtProjectMethod,
  NdtProjectRegistration,
} from "./api";

export function projectRegistration(
  method: NdtProjectMethod | "",
  specimens: string,
): NdtProjectRegistration {
  const ids = specimens
    .split(/\r?\n/)
    .map((value) => value.trim())
    .filter(Boolean);
  return {
    schema_version: "1.1.0",
    method: method || null,
    specimen_ids: ids.length ? ids : null,
  };
}

export function ProjectRegistrationFields({
  method,
  specimens,
  onMethodChange,
  onSpecimensChange,
  disabled,
  previous,
}: {
  method: NdtProjectMethod | "";
  specimens: string;
  onMethodChange: (method: NdtProjectMethod | "") => void;
  onSpecimensChange: (specimens: string) => void;
  disabled: boolean;
  previous?: NdtProjectMetadata;
}) {
  return (
    <>
      <label>
        检测方法
        <select
          value={method}
          disabled={disabled}
          onChange={(event) =>
            onMethodChange(event.target.value as NdtProjectMethod | "")
          }
        >
          <option value="">待确认</option>
          <option value="impact_echo">冲击回波法</option>
          <option value="low_strain">低应变法</option>
        </select>
      </label>
      {previous?.schema_version === "1.0.0" && (
        <p>历史登记方法为冲击回波法，确认后可重新选定。</p>
      )}
      <label>
        试件编号（选填，每行一个）
        <textarea
          value={specimens}
          disabled={disabled}
          maxLength={24200}
          rows={3}
          onChange={(event) => onSpecimensChange(event.target.value)}
        />
      </label>
    </>
  );
}
