import { ownValue } from "@/lib/ownValue";

// React Flow 13's own node and edge types (`builtinNodeTypes` and
// `builtinEdgeTypes` in @xyflow/react), which it draws for a type the editor
// does not register.
export const REACT_FLOW_NODE_TYPES: readonly string[] = ["input", "default", "output", "group"];
export const REACT_FLOW_EDGE_TYPES: readonly string[] = ["default", "straight", "step", "smoothstep", "simplebezier"];

/**
 * A canvas node or edge as React Flow may draw it (issue #1784): `item`
 * itself when its stored `type` is absent, one of the editor's registered
 * types (`registered`, the page's `nodeTypes` or `edgeTypes`), or one of React
 * Flow's own (`builtIn`); otherwise a copy with no `type`, which React Flow
 * draws as its default node or edge.
 *
 * React Flow looks a type up with `nodeTypes?.[type] || builtinNodeTypes[type]`
 * (the same for edges), so a stored type named like a member every object
 * inherits (`constructor`, `toString`, `__proto__`, ...) found that member and
 * the canvas failed to render; cabling stores any value as a node's or edge's
 * `type`. An ordinary unknown string already fell through to the default, so
 * it draws as before. The store keeps the stored type; only what React Flow
 * is handed changes, so a save writes the canvas back as it was loaded.
 */
export function withDrawableType<T extends { type?: unknown }>(
  item: T,
  registered: Readonly<Record<string, unknown>>,
  builtIn: readonly string[],
): T {
  const { type } = item;
  if (type === undefined || type === null) return item;
  if (typeof type === "string" && (ownValue(registered, type) !== undefined || builtIn.includes(type))) return item;
  return { ...item, type: undefined };
}
