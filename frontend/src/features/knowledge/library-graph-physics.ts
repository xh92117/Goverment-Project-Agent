import type { Edge, XYPosition } from "@xyflow/react";
import {
  forceCollide,
  forceLink,
  forceManyBody,
  forceSimulation,
  forceX,
  forceY,
  type SimulationNodeDatum,
} from "d3-force";

import type { GraphNode } from "./library-graph-layout";

export interface PhysicsPoint extends SimulationNodeDatum {
  id: string;
  x: number;
  y: number;
  radius: number;
}

// Only copies of this cluster enter D3: it must never mutate ReactFlow nodes,
// cached triples, or the positions of another expanded/collapsed cluster.
export function createGraphSimulation(
  nodes: GraphNode[],
  edges: Edge[],
  positions: Record<string, XYPosition>,
  zoom: number,
  labelWidths: Record<string, number> = {},
) {
  const scale = Math.max(0.35, Math.min(1, zoom));
  const points: PhysicsPoint[] = nodes.map((node) => {
    const size = Math.max(
      node.data.size,
      (node.type === "cluster" ? 20 : 5) / scale,
    );
    const label =
      labelWidths[node.id] ?? Math.min(136, [...node.data.label].length * 13);
    // Include the whole one-line label below the dot, plus breathing room.
    const radius = Math.hypot(label / scale / 2, size / 2 + 24 / scale) + 8;
    return { id: node.id, ...(positions[node.id] ?? node.position), radius };
  });
  const ids = new Set(points.map((point) => point.id));
  const pairs = new Set<string>();
  const links = edges
    .filter((edge) => {
      if (
        edge.source === edge.target ||
        !ids.has(edge.source) ||
        !ids.has(edge.target)
      )
        return false;
      const key = [edge.source, edge.target].sort().join("\u0000");
      if (pairs.has(key)) return false;
      pairs.add(key);
      return true;
    })
    .map(({ source, target }) => ({ source, target }));
  const center = {
    x:
      points.reduce((sum, point) => sum + point.x, 0) /
      Math.max(1, points.length),
    y:
      points.reduce((sum, point) => sum + point.y, 0) /
      Math.max(1, points.length),
  };
  return forceSimulation(points)
    .stop()
    .alphaDecay(0.045)
    .velocityDecay(0.42)
    .force(
      "links",
      forceLink<
        PhysicsPoint,
        { source: string | PhysicsPoint; target: string | PhysicsPoint }
      >(links)
        .id((point) => point.id)
        .distance(
          (link) =>
            (link.source as PhysicsPoint).radius +
            (link.target as PhysicsPoint).radius +
            35,
        )
        .strength(0.12),
    )
    .force(
      "repulsion",
      forceManyBody<PhysicsPoint>().strength(-180).distanceMax(1000),
    )
    .force("x", forceX<PhysicsPoint>(center.x).strength(0.008))
    .force("y", forceY<PhysicsPoint>(center.y).strength(0.008))
    .force(
      "collision",
      forceCollide<PhysicsPoint>((point) => point.radius)
        .strength(1)
        .iterations(3),
    );
}
