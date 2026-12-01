import {
  MarkerType,
  type Edge,
  type Node,
  type XYPosition,
} from "@xyflow/react";

import type { Reference } from "./library-api";

export interface GraphTriple {
  id: number;
  subject: string;
  predicate: string;
  object: string;
  quote: string;
  reference: Reference;
}

export interface GraphCluster {
  id: string;
  title: string;
  entities: string[];
  triples: GraphTriple[];
  color: string;
}

export type GraphNodeData = {
  label: string;
  clusterId: string;
  color: string;
  count?: number;
  relations?: number;
  expanded?: boolean;
  size: number;
  onActivate?: (id: string) => void;
};
export type GraphNode = Node<GraphNodeData>;

const palette = [
  "#047857",
  "#1d4ed8",
  "#b45309",
  "#7e22ce",
  "#be123c",
  "#0e7490",
];

export function graphEntities(triples: GraphTriple[]) {
  const counts = new Map<string, number>();
  for (const triple of triples) {
    for (const name of new Set([triple.subject, triple.object]))
      counts.set(name, (counts.get(name) ?? 0) + 1);
  }
  return [...counts].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
}

export function graphClusters(triples: GraphTriple[]): GraphCluster[] {
  const neighbors = new Map<string, Set<string>>();
  for (const { subject, object } of triples) {
    if (!neighbors.has(subject)) neighbors.set(subject, new Set());
    if (!neighbors.has(object)) neighbors.set(object, new Set());
    neighbors.get(subject)!.add(object);
    neighbors.get(object)!.add(subject);
  }
  const membership = new Map<string, number>();
  const components: GraphTriple[][] = [];
  // ponytail: connected components use real links without inventing topics or
  // another model call. A source-defined taxonomy can replace this if supplied.
  for (const name of [...neighbors.keys()].sort()) {
    if (membership.has(name)) continue;
    const index = components.length;
    components.push([]);
    const pending = [name];
    membership.set(name, index);
    while (pending.length) {
      for (const next of neighbors.get(pending.pop()!)!) {
        if (membership.has(next)) continue;
        membership.set(next, index);
        pending.push(next);
      }
    }
  }
  for (const triple of triples)
    components[membership.get(triple.subject)!]!.push(triple);
  return components
    .map((items) => {
      const entities = graphEntities(items).map(([name]) => name);
      const identity = [...entities].sort()[0]!;
      const hue = [...identity].reduce(
        (value, char) => (value * 31 + char.charCodeAt(0)) >>> 0,
        0,
      );
      return {
        id: `cluster:${encodeURIComponent(identity)}`,
        title: entities[0]!,
        entities,
        triples: items,
        color: palette[hue % palette.length]!,
      };
    })
    .sort(
      (a, b) =>
        b.entities.length - a.entities.length || a.title.localeCompare(b.title),
    );
}

export function graphColors(raw: string | null): Record<string, string> {
  try {
    const parsed: unknown = JSON.parse(raw ?? "{}");
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed))
      return {};
    return Object.fromEntries(
      Object.entries(parsed).filter(
        ([key, color]) =>
          key.startsWith("cluster:") &&
          typeof color === "string" &&
          /^#[0-9a-f]{6}$/i.test(color),
      ),
    );
  } catch {
    return {};
  }
}

export function graphColorText(color: string) {
  const channels = [1, 3, 5].map((index) => {
    const value = parseInt(color.slice(index, index + 2), 16) / 255;
    return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
  });
  const luminance =
    channels[0]! * 0.2126 + channels[1]! * 0.7152 + channels[2]! * 0.0722;
  return luminance > 0.179 ? "#000000" : "#ffffff";
}

// Geometry is calculated only when source triples change, never on toggle,
// color changes or dragging. Reserve each cluster's expanded footprint.
export function graphGeometry(clusters: GraphCluster[]) {
  const centers: Record<string, XYPosition> = {};
  const entities: Record<string, XYPosition> = {};
  const placed: { x: number; y: number; radius: number }[] = [];
  for (const cluster of clusters) {
    const points = cluster.entities.map((_, index) => {
      const angle = index * 2.399963;
      const radius = index ? 70 * Math.sqrt(index) : 0;
      return { x: Math.cos(angle) * radius, y: Math.sin(angle) * radius };
    });
    const radius = Math.max(
      90,
      ...points.map((point) => Math.hypot(point.x, point.y) + 70),
    );
    let center = { x: 0, y: 0 };
    let candidate = 0;
    while (
      placed.some(
        (other) =>
          Math.hypot(center.x - other.x, center.y - other.y) <
          radius + other.radius + 24,
      )
    ) {
      candidate++;
      const angle = candidate * 2.399963;
      center = {
        x: Math.cos(angle) * 90 * Math.sqrt(candidate),
        y: Math.sin(angle) * 90 * Math.sqrt(candidate),
      };
    }
    centers[cluster.id] = center;
    placed.push({ ...center, radius });
    cluster.entities.forEach((name, index) => {
      entities[`entity:${encodeURIComponent(name)}`] = points[index]!;
    });
  }
  return { centers, entities };
}

export function graphLayout(
  clusters: GraphCluster[],
  expanded: ReadonlySet<string>,
  colors: Record<string, string> = {},
  geometry = graphGeometry(clusters),
) {
  const nodes: GraphNode[] = [];
  const edges: Edge[] = [];
  const visible: GraphTriple[] = [];
  for (const cluster of clusters) {
    const color = colors[cluster.id] ?? cluster.color;
    const isExpanded = expanded.has(cluster.id);
    nodes.push({
      id: cluster.id,
      zIndex: 2,
      type: "cluster",
      position: geometry.centers[cluster.id]!,
      data: {
        label: cluster.title,
        clusterId: cluster.id,
        color,
        size: 30 + Math.min(14, cluster.entities.length),
        count: cluster.entities.length,
        relations: cluster.triples.length,
        expanded: isExpanded,
      },
      focusable: false,
      selectable: false,
    });
    if (!isExpanded) continue;
    const ids = new Map(
      cluster.entities.map((name, index) => [
        name,
        index ? `entity:${encodeURIComponent(name)}` : cluster.id,
      ]),
    );
    const counts = new Map(graphEntities(cluster.triples));
    for (const name of cluster.entities.slice(1)) {
      const id = ids.get(name)!;
      nodes.push({
        id,
        zIndex: 2,
        type: "entity",
        position: {
          x: geometry.centers[cluster.id]!.x + geometry.entities[id]!.x,
          y: geometry.centers[cluster.id]!.y + geometry.entities[id]!.y,
        },
        data: {
          label: name,
          color,
          clusterId: cluster.id,
          size: 10 + Math.min(10, counts.get(name)!),
        },
        focusable: false,
        selectable: false,
      });
    }
    const pairs = new Map<string, number>();
    for (const triple of cluster.triples) {
      const pair = [triple.subject, triple.object].sort().join("\u0000");
      const lane = pairs.get(pair) ?? 0;
      pairs.set(pair, lane + 1);
      edges.push({
        id: String(triple.id),
        zIndex: 0,
        source: ids.get(triple.subject)!,
        target: ids.get(triple.object)!,
        label: triple.predicate,
        type: "graph",
        interactionWidth: 20,
        data: { lane, clusterId: cluster.id },
        markerEnd: {
          type: MarkerType.ArrowClosed,
          color,
          width: 12,
          height: 12,
        },
        style: { stroke: color, strokeWidth: 1.3, opacity: 0.5 },
        ariaLabel: `${triple.subject}，${triple.predicate}，${triple.object}`,
      });
    }
    visible.push(...cluster.triples);
  }
  return { nodes, edges, visible };
}
