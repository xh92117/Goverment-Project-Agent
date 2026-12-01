"use client";

import {
  BaseEdge,
  Controls,
  Handle,
  MiniMap,
  Position,
  ReactFlow,
  useStore,
  type EdgeProps,
  type NodeProps,
  type ReactFlowInstance,
  type XYPosition,
} from "@xyflow/react";
import { ChevronDown, ChevronUp, RotateCcw } from "lucide-react";
import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
} from "react";
import "@xyflow/react/dist/style.css";

import type { Reference } from "./library-api";
import type { GraphPage } from "./library-graph";
import {
  graphEntities,
  graphClusters,
  graphColors,
  graphColorText,
  graphGeometry,
  graphLayout,
  type GraphNode,
} from "./library-graph-layout";
import { createGraphSimulation } from "./library-graph-physics";

import styles from "./library-workspace.module.css";

function GraphPoint({ id, data, type }: NodeProps<GraphNode>) {
  const cluster = type === "cluster";
  const zoom = useStore((state) => state.transform[2]);
  const action = cluster
    ? `${data.expanded ? "收起" : "展开"}簇：${data.label}`
    : `实体：${data.label}`;
  return (
    <div
      className={styles.graphPoint}
      style={
        {
          "--graph-color": data.color,
          "--graph-size": `${Math.max(data.size, (cluster ? 20 : 5) / zoom)}px`,
          "--graph-hit": `${Math.max(44, (cluster ? 24 : 12) / zoom)}px`,
          "--graph-label-size": `${13 / Math.min(1, zoom)}px`,
          "--graph-label-width": `${136 / Math.min(1, zoom)}px`,
          "--graph-label-gap": `${6 / zoom}px`,
          "--graph-number-size": `${Math.max(13, 10 / zoom)}px`,
          "--graph-text": graphColorText(data.color),
        } as CSSProperties
      }
      data-compact={zoom < 0.35}
    >
      <Handle type="target" position={Position.Top} />
      <button
        className={styles.graphHit}
        onClick={(event) => {
          event.stopPropagation();
          data.onActivate?.(id);
        }}
        onKeyDown={(event) => event.stopPropagation()}
        aria-label={action}
        aria-expanded={cluster ? data.expanded : undefined}
        title={
          cluster
            ? `${data.label} · ${data.count} 个实体 · ${data.relations} 条关系`
            : data.label
        }
      >
        <span className={styles.graphDot}>
          {cluster &&
            (data.expanded ? <ChevronUp size={18} aria-hidden /> : data.count)}
        </span>
        <span className={styles.graphLabel}>{data.label}</span>
      </button>
      <Handle type="source" position={Position.Bottom} />
    </div>
  );
}

function GraphLink({
  id,
  sourceX,
  sourceY,
  targetX,
  targetY,
  source,
  target,
  data,
  style,
  markerEnd,
  label,
  interactionWidth,
}: EdgeProps) {
  const lane = Number(data?.lane ?? 0);
  const dx = targetX - sourceX;
  const dy = targetY - sourceY;
  const length = Math.max(1, Math.hypot(dx, dy));
  const bend = lane ? 24 * Math.ceil(lane / 2) * (lane % 2 ? 1 : -1) : 0;
  const x = (sourceX + targetX) / 2 - (dy / length) * bend;
  const y = (sourceY + targetY) / 2 + (dx / length) * bend;
  const self = source === target;
  const path = self
    ? `M ${sourceX} ${sourceY} C ${sourceX + 70} ${sourceY - 80}, ${sourceX - 70} ${sourceY - 80}, ${sourceX} ${sourceY}`
    : `M ${sourceX} ${sourceY} Q ${x} ${y}, ${targetX} ${targetY}`;
  return (
    <BaseEdge
      id={id}
      path={path}
      style={style}
      markerEnd={markerEnd}
      interactionWidth={interactionWidth}
      label={label}
      labelX={self ? sourceX : x}
      labelY={self ? sourceY - 60 : y}
    />
  );
}

const nodeTypes = { cluster: GraphPoint, entity: GraphPoint };
const edgeTypes = { graph: GraphLink };

export default function GraphCanvas({
  data,
  preferenceKey,
  busy,
  onRead,
}: {
  data: GraphPage;
  preferenceKey: string;
  busy: boolean;
  onRead: (reference: Reference) => void;
}) {
  const entities = useMemo(() => graphEntities(data.triples), [data.triples]);
  const clusters = useMemo(() => graphClusters(data.triples), [data.triples]);
  const [target, setTarget] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  const [positions, setPositions] = useState<Record<string, XYPosition>>({});
  const savedPositions = useRef<Record<string, XYPosition>>({});
  const simulation = useRef<ReturnType<typeof createGraphSimulation> | null>(
    null,
  );
  const frame = useRef(0);
  const dragging = useRef<string | null>(null);
  const canvasRoot = useRef<HTMLDivElement>(null);
  const [hovered, setHovered] = useState<string | null>(null);
  const [relation, setRelation] = useState<number | null>(null);
  const [colors, setColors] = useState<Record<string, string>>(() => {
    try {
      return graphColors(localStorage.getItem(preferenceKey));
    } catch {
      return {};
    }
  });
  const [colorError, setColorError] = useState(false);
  const flow = useRef<ReactFlowInstance<GraphNode>>(null);
  const lastZoom = useRef(1);
  const current = clusters.find((item) => item.id === target) ?? clusters[0]!;
  const geometry = useMemo(() => graphGeometry(clusters), [clusters]);
  const layout = useMemo(
    () => graphLayout(clusters, expanded, colors, geometry),
    [clusters, expanded, colors, geometry],
  );
  function stopSimulation() {
    cancelAnimationFrame(frame.current);
    simulation.current?.stop();
    simulation.current = null;
    dragging.current = null;
  }
  useEffect(() => {
    const stop = () => {
      cancelAnimationFrame(frame.current);
      simulation.current?.stop();
      simulation.current = null;
      dragging.current = null;
    };
    document.addEventListener("visibilitychange", stop);
    return () => {
      stop();
      document.removeEventListener("visibilitychange", stop);
    };
  }, []);
  function savePositions(next: Record<string, XYPosition>) {
    savedPositions.current = { ...savedPositions.current, ...next };
    setPositions(savedPositions.current);
  }
  function relaxCluster(id: string, pinned?: string) {
    stopSimulation();
    const scene = graphLayout(clusters, new Set([id]), colors, geometry);
    const members = scene.nodes.filter((node) => node.data.clusterId === id);
    const context = document.createElement("canvas").getContext("2d");
    if (context && canvasRoot.current)
      context.font = `13px ${getComputedStyle(canvasRoot.current).fontFamily}`;
    const widths = Object.fromEntries(
      members.map((node) => [
        node.id,
        Math.min(136, context?.measureText(node.data.label).width ?? 136),
      ]),
    );
    const sim = createGraphSimulation(
      members,
      scene.edges,
      savedPositions.current,
      flow.current?.getZoom() ?? 1,
      widths,
    );
    simulation.current = sim;
    dragging.current = pinned ?? null;
    if (pinned) {
      const point = sim.nodes().find((item) => item.id === pinned)!;
      point.fx = point.x;
      point.fy = point.y;
    }
    const publish = () =>
      savePositions(
        Object.fromEntries(
          sim.nodes().map((point) => [point.id, { x: point.x, y: point.y }]),
        ),
      );
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) {
      if (!pinned) {
        sim.tick(160);
        publish();
        stopSimulation();
      }
      return;
    }
    // D3's own timer stays stopped. One cancellable frame loop owns only the
    // current cluster and cools down; hidden/unmounted canvases do no work.
    const tick = () => {
      if (simulation.current !== sim || document.hidden) return;
      if (dragging.current) sim.alpha(Math.max(0.3, sim.alpha()));
      sim.tick();
      publish();
      if (dragging.current || sim.alpha() > sim.alphaMin())
        frame.current = requestAnimationFrame(tick);
      else stopSimulation();
    };
    frame.current = requestAnimationFrame(tick);
  }
  function toggleCluster(id: string) {
    stopSimulation();
    if (!expanded.has(id)) relaxCluster(id);
    setTarget(id);
    setRelation(null);
    setExpanded((previous) => {
      const next = new Set(previous);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }
  function activateNode(id: string) {
    const node = layout.nodes.find((item) => item.id === id);
    if (!node) return;
    if (node.type === "cluster") toggleCluster(node.id);
    else {
      setTarget(node.data.clusterId);
      setRelation(
        layout.visible.find(
          (item) =>
            item.subject === node.data.label || item.object === node.data.label,
        )?.id ?? null,
      );
    }
  }
  const neighbors = new Set([hovered]);
  for (const edge of layout.edges) {
    if (edge.source === hovered) neighbors.add(edge.target);
    if (edge.target === hovered) neighbors.add(edge.source);
  }
  const nodes = layout.nodes.map((node) => ({
    ...node,
    position: positions[node.id] ?? node.position,
    style: { opacity: hovered && !neighbors.has(node.id) ? 0.3 : 1 },
    data: { ...node.data, onActivate: activateNode },
  }));
  function saveColor(color?: string) {
    const next = { ...colors };
    if (color) next[current.id] = color;
    else delete next[current.id];
    setColors(next);
    try {
      localStorage.setItem(preferenceKey, JSON.stringify(next));
      setColorError(false);
    } catch {
      setColorError(true);
    }
  }
  const selected =
    layout.visible.find((item) => item.id === relation) ??
    layout.visible.find(
      (item) => item.subject === current.title || item.object === current.title,
    ) ??
    layout.visible[0];
  const edges = useMemo(
    () =>
      layout.edges.map((edge) => ({
        ...edge,
        label: edge.id === String(selected?.id) ? edge.label : undefined,
        selected: edge.id === String(selected?.id),
        style: {
          ...edge.style,
          opacity: hovered
            ? edge.source === hovered || edge.target === hovered
              ? 1
              : 0.12
            : edge.id === String(selected?.id)
              ? 1
              : 0.5,
        },
      })),
    [layout.edges, selected?.id, hovered],
  );
  return (
    <>
      <div className={`${styles.toolbar} ${styles.graphTools}`}>
        <label className={styles.field}>
          <span>簇</span>
          <select
            value={current.id}
            onChange={(event) => {
              const id = event.target.value;
              setTarget(id);
              setRelation(null);
              const point = positions[id] ?? geometry.centers[id]!;
              void flow.current?.setCenter(point.x + 22, point.y + 22, {
                zoom: 0.9,
                duration: 0,
              });
            }}
          >
            {clusters.map((item) => (
              <option key={item.id} value={item.id}>
                {item.title} · {item.entities.length} 个实体
              </option>
            ))}
          </select>
        </label>
        <button
          className={styles.button}
          aria-expanded={expanded.has(current.id)}
          onClick={() => toggleCluster(current.id)}
        >
          {expanded.has(current.id) ? (
            <ChevronUp size={16} aria-hidden />
          ) : (
            <ChevronDown size={16} aria-hidden />
          )}
          {expanded.has(current.id) ? "收起簇" : "展开簇"}
        </button>
        <label className={styles.graphColor}>
          <span>簇颜色</span>
          <input
            type="color"
            value={colors[current.id] ?? current.color}
            onChange={(event) => saveColor(event.target.value)}
          />
        </label>
        <button
          className={styles.textButton}
          onClick={() => saveColor()}
          disabled={!colors[current.id]}
          aria-label="恢复簇默认颜色"
          title="恢复默认颜色"
        >
          <RotateCcw size={16} aria-hidden />
        </button>
      </div>
      {colorError && (
        <p role="status">
          颜色已应用；当前浏览器无法保存，下次打开将恢复默认。
        </p>
      )}
      <div className={styles.graphSummary}>
        <span className={styles.muted}>
          {clusters.length} 个簇 · {entities.length} 个实体 · {data.total}{" "}
          条关系{!data.indexed && " · 待重建索引"}
        </span>
      </div>
      <div className={styles.graphWorkspace}>
        <div
          ref={canvasRoot}
          className={styles.graphCanvas}
          aria-label="知识图谱关系图"
        >
          <ReactFlow<GraphNode>
            zIndexMode="manual"
            nodes={nodes}
            edges={edges}
            nodeTypes={nodeTypes}
            edgeTypes={edgeTypes}
            onInit={(instance) => {
              flow.current = instance;
            }}
            onMoveEnd={(_, viewport) => {
              if (Math.abs(viewport.zoom - lastZoom.current) > 0.02) {
                lastZoom.current = viewport.zoom;
                if (expanded.has(current.id) && !dragging.current)
                  relaxCluster(current.id);
              }
            }}
            nodesDraggable
            nodeDragThreshold={4}
            nodesConnectable={false}
            deleteKeyCode={null}
            fitView
            minZoom={0.03}
            maxZoom={3}
            fitViewOptions={{
              padding: 0.12,
              minZoom: 0.03,
              maxZoom: 1,
            }}
            nodeClickDistance={4}
            onNodeDragStart={(_, node) => {
              setTarget(node.data.clusterId);
              if (expanded.has(node.data.clusterId))
                relaxCluster(node.data.clusterId, node.id);
              else stopSimulation();
            }}
            onNodeDrag={(_, node) => {
              const point = simulation.current
                ?.nodes()
                .find((item) => item.id === node.id);
              if (point) {
                point.x = point.fx = node.position.x;
                point.y = point.fy = node.position.y;
              }
            }}
            onNodeDragStop={(_, node) => {
              savePositions({ [node.id]: node.position });
              if (expanded.has(node.data.clusterId))
                relaxCluster(node.data.clusterId);
            }}
            onNodeMouseEnter={(_, node) => setHovered(node.id)}
            onNodeMouseLeave={() => setHovered(null)}
            onEdgeClick={(_, edge) => setRelation(Number(edge.id))}
            onNodesChange={(changes) => {
              const moved = changes.filter(
                (change) => change.type === "position" && change.position,
              );
              if (moved.length) {
                const next: Record<string, XYPosition> = {};
                for (const change of moved)
                  if (change.type === "position" && change.position) {
                    next[change.id] = change.position;
                    const cluster = clusters.find(
                      (item) => item.id === change.id,
                    );
                    if (cluster && !expanded.has(cluster.id)) {
                      const before =
                        savedPositions.current[cluster.id] ??
                        geometry.centers[cluster.id]!;
                      for (const name of cluster.entities.slice(1)) {
                        const id = `entity:${encodeURIComponent(name)}`;
                        const point = savedPositions.current[id] ?? {
                          x:
                            geometry.centers[cluster.id]!.x +
                            geometry.entities[id]!.x,
                          y:
                            geometry.centers[cluster.id]!.y +
                            geometry.entities[id]!.y,
                        };
                        next[id] = {
                          x: point.x + change.position.x - before.x,
                          y: point.y + change.position.y - before.y,
                        };
                      }
                    }
                  }
                savePositions(next);
              }
            }}
            onEdgesChange={(changes) => {
              const change = changes.find(
                (item) => item.type === "select" && item.selected,
              );
              if (change?.type === "select") setRelation(Number(change.id));
            }}
            ariaLabelConfig={{
              "node.a11yDescription.default":
                "按回车或空格展开、收起簇或查看实体关系。",
              "edge.a11yDescription.default": "按回车或空格查看关系证据。",
              "controls.ariaLabel": "图谱视图控制",
              "controls.zoomIn.ariaLabel": "放大图谱",
              "controls.zoomOut.ariaLabel": "缩小图谱",
              "controls.fitView.ariaLabel": "适应画布",
              "minimap.ariaLabel": "图谱导航",
            }}
          >
            <Controls showInteractive={false} />
            <MiniMap
              pannable
              zoomable
              nodeColor={(node) => String(node.data.color)}
              maskColor="var(--c-border)"
              style={{ width: 116, height: 76 }}
            />
          </ReactFlow>
        </div>
        {selected && (
          <aside className={styles.graphEvidence} aria-label="关系证据">
            <h3>关系证据</h3>
            {selected && (
              <>
                <p className={styles.graphRelation}>
                  {selected.subject}
                  <span>{selected.predicate}</span>
                  {selected.object}
                </p>
                <label className={styles.field}>
                  <span>关系 · {layout.visible.length} 条</span>
                  <select
                    value={selected.id}
                    onChange={(event) =>
                      setRelation(Number(event.target.value))
                    }
                  >
                    {layout.visible.map((item) => (
                      <option key={item.id} value={item.id}>
                        {item.subject} → {item.predicate} → {item.object}
                      </option>
                    ))}
                  </select>
                </label>
                <blockquote className={styles.graphQuote}>
                  {selected.quote}
                </blockquote>
                <button
                  className={styles.button}
                  disabled={busy}
                  onClick={() => onRead(selected.reference)}
                >
                  核对原文
                </button>
              </>
            )}
          </aside>
        )}
      </div>
    </>
  );
}
