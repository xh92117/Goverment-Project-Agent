/** Display state only. These events are never model input or approval decisions. */
export interface ExecutionEntry {
  id: string;
  order: number;
  kind: "model" | "tool" | "task" | "answer";
  actor_id: string;
  actor_label: string;
  parent_id?: string | null;
  tool_call_id?: string | null;
  title: string;
  status: "queued" | "preparing" | "running" | "waiting" | "completed" | "no_results" | "error" | "cancelled" | "unconfirmed";
  started_at: number;
  ended_at?: number;
  text?: string;
  reasoning?: string;
  detail?: string;
  truncated?: boolean;
  wait_reason?: "parameters" | "approval";
  written_version?: { deliverable_id: string; version_id: string; version: number; content_hash: string };
}

export function unfinishedAtRunEnd(entry: ExecutionEntry) {
  if (entry.status === "waiting" && (entry.wait_reason === "parameters" || entry.title === "ndt:wait_parameters")) return false;
  return ["queued", "preparing", "running", "waiting"].includes(entry.status);
}

export interface ExecutionTrace {
  type: "execution_trace";
  version: 1;
  run_id: string;
  revision: number;
  reset: boolean;
  truncated?: boolean;
  entries: ExecutionEntry[];
}

export function parseExecutionTrace(value: unknown): ExecutionTrace | null {
  if (!value || typeof value !== "object") return null;
  const record = value as ExecutionTrace;
  if (record.type !== "execution_trace" || record.version !== 1 || typeof record.run_id !== "string"
    || !Number.isSafeInteger(record.revision) || record.revision < 1 || typeof record.reset !== "boolean"
    || !Array.isArray(record.entries)) return null;
  if (!record.entries.every((entry) => entry && typeof entry.id === "string" && Number.isSafeInteger(entry.order)
    && ["model", "tool", "task", "answer"].includes(entry.kind) && typeof entry.actor_id === "string"
    && typeof entry.actor_label === "string" && typeof entry.title === "string"
    && ["queued", "preparing", "running", "waiting", "completed", "no_results", "error", "cancelled", "unconfirmed"].includes(entry.status)
    && typeof entry.started_at === "number" && Number.isFinite(entry.started_at)
    && (entry.ended_at === undefined || (typeof entry.ended_at === "number" && Number.isFinite(entry.ended_at)))
    && (entry.parent_id == null || typeof entry.parent_id === "string")
    && (entry.tool_call_id == null || typeof entry.tool_call_id === "string")
    && [entry.text, entry.reasoning, entry.detail].every((text) => text === undefined || typeof text === "string"))) return null;
  // Older saved timelines used the same version and carried raw expert drafts.
  return { ...record, entries: record.entries.map(({ text, reasoning: _reasoning, detail, truncated, written_version, ...entry }) => {
    const write = entry.kind === "tool" && entry.status === "completed" && ["ndt:draft_create", "ndt:draft_update"].includes(entry.title)
      && written_version && Number.isSafeInteger(written_version.version) && written_version.version > 0
      && [written_version.deliverable_id, written_version.version_id, written_version.content_hash].every((v) => typeof v === "string" && v);
    return { ...entry, ...(entry.actor_id === "lead" && entry.kind === "answer" ? { text, truncated } : {}),
      ...(entry.actor_id === "lead" && entry.kind === "tool" ? { detail } : {}),
      ...(write ? { written_version: { deliverable_id: written_version.deliverable_id, version_id: written_version.version_id,
        version: written_version.version, content_hash: written_version.content_hash } } : {}) };
  }) };
}

export function mergeExecutionTrace(current: ExecutionTrace | undefined, incoming: ExecutionTrace): ExecutionTrace {
  const same = current?.run_id === incoming.run_id;
  if (same && current.revision >= incoming.revision) return current;
  const entries = new Map((same && !incoming.reset ? current.entries : []).map((entry) => [entry.id, entry]));
  incoming.entries.forEach((entry) => entries.set(entry.id, entry));
  return { ...incoming, entries: [...entries.values()].sort((a, b) => a.order - b.order) };
}

export function executionText(trace: ExecutionTrace) {
  return trace.entries.filter((entry) => entry.kind === "answer" && entry.actor_id === "lead").map((entry) => entry.text ?? "").join("\n\n");
}

export function hasCompleteExecutionAnswer(trace: ExecutionTrace | undefined) {
  const answers = trace?.entries.filter((entry) => entry.kind === "answer" && entry.actor_id === "lead") ?? [];
  return answers.length > 0 && answers.every((entry) =>
    entry.status === "completed" && !entry.truncated && Boolean(entry.text?.trim()));
}

export function groupExecutionEntries(entries: ExecutionEntry[]) {
  const tasks = new Map<string, ExecutionEntry>();
  const leadTools = new Map<string, ExecutionEntry>();
  const totals = new Map<string, number>();
  for (const entry of entries) {
    if (entry.kind === "task") {
      tasks.set(entry.actor_id, entry);
      totals.set(entry.actor_label, (totals.get(entry.actor_label) ?? 0) + 1);
    } else if (entry.kind === "tool" && entry.actor_id === "lead") {
      leadTools.set(entry.id, entry);
      if (entry.tool_call_id) leadTools.set(entry.tool_call_id, entry);
    }
  }

  const roots: ExecutionEntry[] = [];
  const children = new Map<string, ExecutionEntry[]>();
  const occurrences = new Map<string, number>();
  const taskNumbers = new Map<string, number>();
  for (const entry of entries) {
    let parent: ExecutionEntry | undefined;
    if (entry.kind === "task") {
      parent = entry.parent_id ? leadTools.get(entry.parent_id) : undefined;
      const occurrence = (occurrences.get(entry.actor_label) ?? 0) + 1;
      occurrences.set(entry.actor_label, occurrence);
      if ((totals.get(entry.actor_label) ?? 0) > 1) taskNumbers.set(entry.id, occurrence);
    } else if (entry.actor_id !== "lead" && entry.kind !== "answer") {
      const task = tasks.get(entry.actor_id);
      if (task && (!entry.parent_id || entry.parent_id === task.id || entry.parent_id === task.parent_id)) parent = task;
    }
    if (parent) {
      const siblings = children.get(parent.id) ?? [];
      siblings.push(entry);
      children.set(parent.id, siblings);
    } else roots.push(entry);
  }
  return { roots, children, taskNumbers };
}
