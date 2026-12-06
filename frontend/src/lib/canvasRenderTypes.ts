import { ownValue } from "@/lib/ownValue";
import { canvasPosition } from "@/lib/canvasValues";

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

/**
 * A canvas node whose `data.label` React Flow's own node components can draw
 * (issue #1784). React Flow's default, input, and output nodes, which draw a
 * node of a type the editor does not register, render `data.label` as a React
 * child, so a label that is an object or a list fails the render. Cabling
 * refuses such a label on every node, on write and on read (TOPO-SHAPE-1), so
 * no canvas the editor loads from cabling holds one; this is a second line
 * behind that check. `node` itself when its `data` is not an object or its
 * `data.label` is anything else; otherwise a copy whose `data.label` is the
 * empty string, drawn as React Flow draws a node with no label. The store
 * keeps the stored label, so a save writes it back as it was loaded.
 */
export function withDrawableLabel<T extends { data?: unknown }>(node: T): T {
  const { data } = node;
  if (typeof data !== "object" || data === null || Array.isArray(data)) return node;
  const label: unknown = (data as { label?: unknown }).label;
  if (typeof label !== "object" || label === null) return node;
  return { ...node, data: { ...data, label: "" } };
}

function isRecord(value: unknown): boolean {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isFiniteNumber(value: unknown): boolean {
  return typeof value === "number" && Number.isFinite(value);
}

function isFinitePair(value: unknown): boolean {
  return Array.isArray(value) && value.length === 2 && value.every(isFiniteNumber);
}

// React Flow's `extent`: "parent", or two corners, each a pair of finite numbers.
function isExtent(value: unknown): boolean {
  return value === "parent" || (Array.isArray(value) && value.length === 2 && value.every(isFinitePair));
}

// The top-level node fields React Flow reads that fail its render when they
// hold the wrong type, each with the test a value must pass to be handed over.
export const NODE_FIELD_CHECKS: ReadonlyArray<readonly [string, (value: unknown) => boolean]> = [
  ["style", isRecord],
  ["handles", Array.isArray],
  ["extent", isExtent],
  ["origin", isFinitePair],
  ["width", isFiniteNumber],
  ["height", isFiniteNumber],
  ["initialWidth", isFiniteNumber],
  ["initialHeight", isFiniteNumber],
];

// The same for a line: React Flow's own lines draw `label` as a React child
// and read the style and label-box fields as objects and a pair.
export const EDGE_FIELD_CHECKS: ReadonlyArray<readonly [string, (value: unknown) => boolean]> = [
  ["label", (value) => typeof value === "string"],
  ["style", isRecord],
  ["labelStyle", isRecord],
  ["labelBgStyle", isRecord],
  ["labelBgPadding", isFinitePair],
];

function withoutUnusableFields<T extends object>(
  item: T,
  checks: ReadonlyArray<readonly [string, (value: unknown) => boolean]>,
  copy: Record<string, unknown> | null,
): T {
  const fields = item as Record<string, unknown>;
  const unusable = checks
    .filter(([key, usable]) => fields[key] !== undefined && !usable(fields[key]))
    .map(([key]) => key);
  if (unusable.length === 0) return (copy ?? item) as T;
  // Object.fromEntries defines each entry, so a stored key named like an
  // inherited member stays an own entry of the copy.
  return Object.fromEntries(Object.entries(copy ?? fields).filter(([key]) => !unusable.includes(key))) as T;
}

/**
 * A canvas node with the top-level fields React Flow reads in a shape it can
 * draw (issue #1784). Cabling judges a node's `id` and parts of its `data`
 * (TOPO-SHAPE-1) but not these, and React Flow fails its render on some
 * values of each: a `position` that is not an object with a finite `x` and
 * `y` is handed over as `{ x: 0, y: 0 }`; a present `style` that is not an
 * object (a list or null included), `handles` that is not a list, `extent`
 * that is neither "parent" nor two pairs of finite numbers, `origin` that is
 * not a pair of finite numbers, and `width`, `height`, `initialWidth`, or
 * `initialHeight` that is not a finite number are each left out, so React
 * Flow uses its default. `node` itself when every one of them is usable (so
 * an ordinary node keeps its identity, which the page's render cache and
 * React Flow's memoized nodes rely on), otherwise a copy. The store keeps
 * every stored value, so a save writes each back as it was loaded.
 */
export function withDrawableNodeFields<T extends object>(node: T): T {
  const { position } = node as { position?: unknown };
  const at = canvasPosition(position);
  const copy = at === position ? null : { ...(node as Record<string, unknown>), position: at };
  return withoutUnusableFields(node, NODE_FIELD_CHECKS, copy);
}

/**
 * A canvas line with the top-level fields React Flow's own lines read in a
 * shape they can draw (issue #1784): a present `label` that is not a string,
 * `style`, `labelStyle`, or `labelBgStyle` that is not an object (a list or
 * null included), and `labelBgPadding` that is not a pair of finite numbers
 * are each left out. Cabling does not judge them, and a line of a type the
 * editor does not register draws as React Flow's default line, which reads
 * each. `edge` itself when every one is usable, otherwise a copy; the store
 * keeps every stored value.
 */
export function withDrawableEdgeFields<T extends object>(edge: T): T {
  return withoutUnusableFields(edge, EDGE_FIELD_CHECKS, null);
}
