export const librarySections = [
  { id: "documents", label: "知识库管理" },
  { id: "search", label: "查找内容" },
  { id: "overview", label: "概览" },
  { id: "graph", label: "知识图谱" },
  { id: "recall", label: "召回测试" },
  { id: "maintenance", label: "更新与历史" },
] as const;

export function librarySection(value: string | null) {
  if (value === "build" || value === "standards-update") value = "documents";
  return (
    librarySections.find((section) => section.id === value) ??
    librarySections[0]
  );
}
