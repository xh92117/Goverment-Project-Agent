import { describe, expect, it } from "vitest";

import {
  graphClusters,
  graphColors,
  graphColorText,
  graphGeometry,
  graphLayout,
  type GraphTriple,
} from "@/features/knowledge/library-graph-layout";
import { createGraphSimulation } from "@/features/knowledge/library-graph-physics";

const triples = [
  { id: 1, subject: "超声法", predicate: "检测", object: "缺陷" },
  { id: 2, subject: "超声法", predicate: "评估", object: "缺陷" },
  { id: 3, subject: "冲击法", predicate: "检测", object: "裂纹" },
] as GraphTriple[];

describe("knowledge graph clusters", () => {
  it("starts collapsed and expands every real relationship without inventing links", () => {
    const clusters = graphClusters(triples);
    expect(clusters).toHaveLength(2);
    const overview = graphLayout(clusters, new Set());
    expect(overview.nodes).toHaveLength(2);
    expect(overview.nodes.every((node) => node.type === "cluster")).toBe(true);
    expect(overview.edges).toEqual([]);
    const expanded = clusters.map((cluster) =>
      graphLayout(clusters, new Set([cluster.id])),
    );
    expect(
      expanded
        .flatMap((layout) => layout.edges.map((edge) => Number(edge.id)))
        .sort(),
    ).toEqual([1, 2, 3]);
    for (const layout of expanded) {
      const ids = new Set(layout.nodes.map((node) => node.id));
      expect(
        layout.edges.every(
          (edge) => ids.has(edge.source) && ids.has(edge.target),
        ),
      ).toBe(true);
      expect(
        layout.nodes.every(
          (node) =>
            Number.isFinite(node.position.x) &&
            Number.isFinite(node.position.y),
        ),
      ).toBe(true);
    }
    expect(graphLayout([], new Set()).nodes).toEqual([]);
  });
  it("joins bridged components, keeps cycles and self links, and gives stable cluster identities", () => {
    const connected = [
      ...triples,
      { id: 4, subject: "缺陷", predicate: "包含", object: "裂纹" },
      { id: 5, subject: "裂纹", predicate: "关联", object: "裂纹" },
    ] as GraphTriple[];
    const cluster = graphClusters(connected)[0]!;
    expect(graphClusters(connected)).toHaveLength(1);
    expect(cluster.entities).toHaveLength(4);
    expect(cluster.triples).toHaveLength(5);
    expect(graphClusters([...connected].reverse())[0]!.id).toBe(cluster.id);
    const saved = { [cluster.id]: "#ffffff" };
    expect(graphLayout([cluster], new Set(), saved).nodes[0]!.data.color).toBe(
      "#ffffff",
    );
    expect(
      graphLayout([cluster], new Set([cluster.id]), saved).edges.every(
        (edge) => edge.style?.stroke === "#ffffff",
      ),
    ).toBe(true);
  });
  it("recovers invalid saved colors and keeps readable text on custom colors", () => {
    expect(graphColors("bad json")).toEqual({});
    expect(graphColors('["#ffffff"]')).toEqual({});
    expect(
      graphColors(
        '{"cluster:a":"#1d4ed8","cluster:b":"url(x)","other":"#123456"}',
      ),
    ).toEqual({ "cluster:a": "#1d4ed8" });
    expect(graphColorText("#ffffff")).toBe("#000000");
    expect(graphColorText("#000000")).toBe("#ffffff");
  });
  it("keeps circular nodes apart in a twenty-entity cluster", () => {
    const star = Array.from({ length: 19 }, (_, index) => ({
      id: index,
      subject: "中心实体",
      predicate: "关联",
      object: `实体${index}`,
    })) as GraphTriple[];
    const clusters = graphClusters(star);
    const { nodes } = graphLayout(clusters, new Set([clusters[0]!.id]));
    for (let i = 0; i < nodes.length; i++) {
      for (let j = i + 1; j < nodes.length; j++) {
        const a = nodes[i]!.position;
        const b = nodes[j]!.position;
        expect(Math.hypot(a.x - b.x, a.y - b.y)).toBeGreaterThan(44);
      }
    }
  });
  it("keeps all clusters on one canvas and toggles independently without moving other nodes", () => {
    const many = Array.from({ length: 76 }, (_, id) => ({
      id,
      subject: `中心${id}`,
      object: `关联${id}`,
      predicate: "关联",
    })) as GraphTriple[];
    const clusters = graphClusters(many);
    const geometry = graphGeometry(clusters);
    const allClosed = graphLayout(clusters, new Set(), {}, geometry);
    const first = clusters[0]!.id;
    const second = clusters[1]!.id;
    const bothOpen = graphLayout(
      clusters,
      new Set([first, second]),
      {},
      geometry,
    );
    const firstClosed = graphLayout(clusters, new Set([second]), {}, geometry);
    expect(allClosed.nodes).toHaveLength(76);
    expect(bothOpen.nodes).toHaveLength(78);
    expect(bothOpen.edges).toHaveLength(2);
    expect(
      bothOpen.nodes.every(
        (node) =>
          (node.zIndex ?? 0) >
          Math.max(...bothOpen.edges.map((edge) => edge.zIndex ?? 0)),
      ),
    ).toBe(true);
    expect(firstClosed.edges).toHaveLength(1);
    const secondNodes = bothOpen.nodes.filter(
      (node) => node.data.clusterId === second,
    );
    expect(
      firstClosed.nodes.filter((node) => node.data.clusterId === second),
    ).toEqual(secondNodes);
    for (const node of allClosed.nodes) {
      expect(
        bothOpen.nodes.find((item) => item.id === node.id)?.position,
      ).toEqual(node.position);
    }
    expect(new Set(bothOpen.nodes.map((node) => node.id)).size).toBe(78);
    const child = secondNodes.find((node) => node.type === "entity")!;
    expect(child.parentId).toBeUndefined();
    expect(child.position.x).toBe(
      geometry.centers[second]!.x + geometry.entities[child.id]!.x,
    );
    expect(graphGeometry(clusters)).toEqual(geometry);
  });
  it("separates labels, follows a dragged neighbor, and never mutates other clusters", () => {
    const star = Array.from({ length: 19 }, (_, index) => ({
      id: index + 10,
      subject: "中心实体",
      predicate: "关联",
      object: `较长的实体标签${index}`,
    })) as GraphTriple[];
    const clusters = graphClusters([...star, ...triples]);
    const scene = graphLayout(
      clusters,
      new Set(clusters.map((item) => item.id)),
    );
    const original = structuredClone(scene);
    const id = clusters[0]!.id;
    const members = scene.nodes.filter((node) => node.data.clusterId === id);
    const sim = createGraphSimulation(members, scene.edges, {}, 0.5);
    sim.tick(180);
    const points = sim.nodes();
    expect(sim.alpha()).toBeLessThan(sim.alphaMin());
    for (let i = 0; i < points.length; i++)
      for (let j = i + 1; j < points.length; j++) {
        const a = points[i]!;
        const b = points[j]!;
        expect(Math.hypot(a.x - b.x, a.y - b.y)).toBeGreaterThan(
          (a.radius + b.radius) * 0.98,
        );
      }
    const before = points.map(({ x, y }) => ({ x, y }));
    const dragged = points[1]!;
    dragged.fx = dragged.x + 320;
    dragged.fy = dragged.y + 90;
    sim.alpha(0.6).tick(30);
    expect(dragged.x).toBe(dragged.fx);
    expect(
      Math.hypot(points[0]!.x - before[0]!.x, points[0]!.y - before[0]!.y),
    ).toBeGreaterThan(10);
    expect(scene).toEqual(original);
    sim.stop();
  });
});
