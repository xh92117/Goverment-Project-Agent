import type { ReactElement, ReactNode } from "react";
import type * as ReactModule from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { DocumentPreview } from "@/features/ndt/api";
import { DocumentBody } from "@/features/ndt/document-body";
import { DocumentDraftDialog } from "@/features/ndt/document-draft-dialog";

const mocks = vi.hoisted(() => ({ useState: vi.fn(), useRef: vi.fn(), useEffect: vi.fn(), apiJson: vi.fn(), close: vi.fn() }));
vi.mock("react", async (original) => ({ ...await original<typeof ReactModule>(),
  useState: mocks.useState, useRef: mocks.useRef, useEffect: mocks.useEffect,
  useCallback: (callback: () => void) => callback, useImperativeHandle: vi.fn(),
}));
vi.mock("@/features/ndt/hooks", () => ({ useNdtScope: () => () => new AbortController().signal }));
vi.mock("@/features/ndt/document-body", () => ({ DocumentBody: () => null }));
vi.mock("@/shared/api/client", () => ({ apiJson: mocks.apiJson, jsonBody: JSON.stringify }));

type Props = Parameters<typeof DocumentDraftDialog>[0];
class DialogDriver {
  slots: unknown[] = [];
  effects: (() => void)[] = [];
  index = 0;
  tree: ReactNode;
  constructor(public props: Props) {}
  render() {
    this.index = 0;
    this.effects = [];
    mocks.useEffect.mockImplementation((effect: () => void) => this.effects.push(effect));
    mocks.useState.mockImplementation((initial: unknown) => {
      const index = this.index++;
      if (!(index in this.slots)) this.slots[index] = initial;
      return [this.slots[index], (next: unknown) => {
        this.slots[index] = typeof next === "function" ? next(this.slots[index]) : next;
      }];
    });
    mocks.useRef.mockImplementation((initial: unknown) => {
      const index = this.index++;
      if (!(index in this.slots)) this.slots[index] = { current: initial === null ? { close: mocks.close, showModal: vi.fn() } : initial };
      return this.slots[index];
    });
    this.tree = DocumentDraftDialog(this.props);
  }
  find(match: (element: ReactElement<Record<string, unknown>>) => boolean) {
    let found: ReactElement<Record<string, unknown>> | undefined;
    function visit(node: ReactNode) {
      if (Array.isArray(node)) { node.forEach(visit); return; }
      if (!node || typeof node !== "object" || !("props" in node)) return;
      const element = node as ReactElement<Record<string, unknown>>;
      if (match(element)) found = element;
      visit(element.props.children as ReactNode);
    }
    visit(this.tree);
    if (!found) throw new Error("Expected dialog element was not rendered");
    return found.props;
  }
  async submit() {
    (this.find((element) => element.type === "form").onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: vi.fn() });
    await vi.waitFor(() => expect(this.slots[4]).toBe(false)); this.render();
  }
  async open() {
    this.render();
    this.effects.forEach((effect) => effect());
    await Promise.resolve();
    this.render();
  }
}

const body = "# 检测报告\n\n| 编号 | 长度 |\n| --- | --- |\n| A1 | 1.20 m |\n";
let props: Props;
beforeEach(() => {
  vi.clearAllMocks();
  props = {
    message: { id: "answer", role: "assistant", content: `进展说明\n:::ndt-document{kind="report"}\n${body}:::\n请确认日期。` },
    owner: "owner", project: "project", thread: "thread", defaultKind: "report",
    requestKeys: new Map(), onClose: vi.fn(), onSaved: vi.fn(),
  };
});

describe("saving a verified report preview", () => {
  const previewId = "a".repeat(32);
  const base = { deliverable_id: "original", version_id: "v1", version: 1, title: "原报告", content_hash: "sha" };
  const preview: DocumentPreview = { preview_id: previewId, content_hash: "sha", base_report: base, base_report_current: true, saved: null };

  function verifiedDriver() {
    return new DialogDriver({ ...props, message: { ...props.message,
      content: ':::ndt-document{kind="report" preview="' + previewId + '"}\n' + body + ":::\n",
    } });
  }

  it("recovers a committed preview by its own scoped receipt and links the saved artifact", async () => {
    const saved = { ...base, deliverable_id: "copy", version_id: "saved" };
    mocks.apiJson.mockResolvedValueOnce(preview).mockRejectedValueOnce(new Error("response lost"))
      .mockResolvedValueOnce({ ...preview, base_report_current: false, saved });
    const driver = verifiedDriver(); await driver.open(); await driver.submit();
    const path = "/api/ndt/projects/project/document-previews/" + previewId;
    expect(mocks.apiJson.mock.calls.map(([requested]) => requested)).toEqual([
      path + "?thread_id=thread", path + "/save", path + "?thread_id=thread",
    ]);
    expect(props.onSaved).toHaveBeenCalledWith(saved, 0, previewId, true);
    expect(driver.find((element) => element.props.href === "/workspace/ndt/deliverables?project=project&draft=copy").children)
      .toBe("查看版本、编辑与导出");
    expect(props.onClose).not.toHaveBeenCalled();
  });

  it("switches to an explicitly confirmed copy after the original version changes", async () => {
    mocks.apiJson.mockResolvedValueOnce(preview).mockRejectedValueOnce(new Error("version conflict"))
      .mockResolvedValueOnce({ ...preview, base_report_current: false });
    const driver = verifiedDriver(); await driver.open();
    const saveMode = () => driver.find((element) => element.type === "select" && element.props.value === driver.slots[7]);
    (saveMode().onChange as (event: { target: { value: string } }) => void)({ target: { value: "update" } });
    driver.render(); await driver.submit();
    expect(saveMode().value).toBe("create");
    expect(saveMode().disabled).toBe(true);
    expect(props.onSaved).not.toHaveBeenCalled();
    expect(mocks.close).not.toHaveBeenCalled();
    expect(driver.find((element) => element.props.role === "alert").children).toContain("原报告版本已变化");
    expect(JSON.parse(mocks.apiJson.mock.calls[1]![1].body).operation).toBe("update");
    expect(mocks.apiJson.mock.calls).toHaveLength(3);

    mocks.apiJson.mockResolvedValueOnce({ ...base, deliverable_id: "copied", version_id: "copy-v1" });
    await driver.submit();
    expect(JSON.parse(mocks.apiJson.mock.calls[3]![1].body).operation).toBe("create");
    expect(props.onSaved).toHaveBeenCalledOnce();
  });
});
afterEach(() => { vi.restoreAllMocks(); });

describe("saving a separate document draft", () => {
  it("saves exactly the business body without chat or display markers", async () => {
    mocks.apiJson.mockResolvedValue({});
    const driver = new DialogDriver(props); driver.render(); await driver.submit();
    const [path, request] = mocks.apiJson.mock.calls[0]!;
    expect(path).toBe("/api/ndt/projects/project/deliverables");
    expect(JSON.parse(request.body)).toEqual({ kind: "report", title: "检测报告", content: body });
    expect(props.onSaved).toHaveBeenCalledOnce();
  });
  it("reuses the same uncertain write key after closing and reopening the dialog", async () => {
    mocks.apiJson.mockRejectedValueOnce(new Error("response lost")).mockResolvedValueOnce({});
    const first = new DialogDriver(props); first.render(); await first.submit();
    expect(props.onSaved).not.toHaveBeenCalled();
    const reopened = new DialogDriver(props); reopened.render(); await reopened.submit();
    expect(mocks.apiJson.mock.calls[0]![1].headers).toEqual(mocks.apiJson.mock.calls[1]![1].headers);
    expect(props.requestKeys.size).toBe(0);
  });
  it("does not save incomplete drafts or silently copy legacy conversation into a document", async () => {
    const incomplete = new DialogDriver({ ...props, message: { ...props.message, content: ':::ndt-document{kind="report"}\n未结束' } });
    incomplete.render(); await incomplete.submit();
    const legacy = new DialogDriver({ ...props, message: { ...props.message, content: "说明和正文混排的旧回答" } });
    legacy.render(); await legacy.submit();
    expect(legacy.find((element) => element.type === DocumentBody).content).toBe("");
    expect(mocks.apiJson).not.toHaveBeenCalled();
  });
  it("saves explicit user edits while retaining the original message", async () => {
    mocks.apiJson.mockResolvedValue({});
    const driver = new DialogDriver(props); driver.render();
    (driver.find((element) => element.type === DocumentBody).onChange as (value: string) => void)(body + "\n已核对日期。");
    driver.render(); await driver.submit();
    expect(JSON.parse(mocks.apiJson.mock.calls[0]![1].body).content).toBe(body + "\n已核对日期。");
    expect(props.message.content).toContain("进展说明");
  });
});
