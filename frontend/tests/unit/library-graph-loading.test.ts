import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { Document } from "@/features/knowledge/library-api";
import { LibraryGraph } from "@/features/knowledge/library-graph";

describe("graph cold start", () => {
  it("renders the show action without mounting any query or graph engine", () => {
    // No QueryClientProvider or browser APIs: loading either child prematurely
    // throws, in addition to exposing the canvas or a loading state in markup.
    const html = renderToStaticMarkup(
      createElement(LibraryGraph, {
        owner: "test",
        scope: "private",
        documents: [
          {
            document_id: "graph",
            generation: "generation",
            method: "graph",
            title: "资料",
          } as Document,
        ],
        active: "generation",
        revision: 0,
        busy: false,
        onUpload: () => undefined,
        onRead: () => undefined,
      }),
    );
    expect(html).toContain("显示图谱");
    expect(html).toContain('aria-expanded="false"');
    expect(html).not.toContain("react-flow");
    expect(html).not.toContain("正在读取");
    expect(html).not.toContain("正在加载");
  });
});
