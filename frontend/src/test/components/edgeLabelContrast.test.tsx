import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";

// Issue #1323: every text color a canvas line's labels can render meets the
// WCAG 1.4.3 ratio for small text (4.5:1) against the background it actually
// sits on, and the layer badge keeps its layer's color whatever the status.
// The cases are generated from the source tables (LAYER_OPTIONS for layers,
// one input per resolveEdgeStroke branch, both diff states), and every color
// rendered must be one of EDGE_LABEL_TEXT_COLORS, which is checked whole, so
// a new color cannot reach the canvas without passing through this check.

vi.mock("@xyflow/react", () => ({
  BaseEdge: () => <div data-testid="edge" />,
  EdgeLabelRenderer: ({ children }: { children: ReactNode }) => <div data-testid="labels">{children}</div>,
  getBezierPath: () => ["M0,0", 0, 0, 0, 0],
}));

vi.mock("@/stores/topologyStore", () => ({
  useTopologyStore: (selector: (s: { removeEdge: () => void }) => unknown) => selector({ removeEdge: () => {} }),
}));

import { LayerEdge } from "@/components/topology-editor/edges/LayerEdge";
import { BundledEdge } from "@/components/topology-editor/edges/BundledEdge";
import { LAYER_OPTIONS, LAYER_STYLES } from "@/components/topology-editor/edges/layerStyles";
import {
  EDGE_LABEL_BACKGROUND,
  EDGE_LABEL_TEXT_COLORS,
  EDGE_STATUS_TEXT,
  resolveEdgeStroke,
} from "@/components/topology-editor/edges/edgeStatus";
import type { EdgeLayerType, LayerEdgeData } from "@/types/topology.types";

const MIN_RATIO = 4.5;

function parseColor(value: string): [number, number, number] {
  const hex = /^#([0-9a-f]{6})$/i.exec(value);
  if (hex) {
    const n = parseInt(hex[1], 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  }
  const rgb = /^rgb\((\d+), (\d+), (\d+)\)$/.exec(value);
  if (rgb) return [Number(rgb[1]), Number(rgb[2]), Number(rgb[3])];
  if (value === "white") return [255, 255, 255];
  throw new Error(`unparsed color: ${value}`);
}

// WCAG 2.1 relative luminance and contrast ratio.
function luminance(color: string): number {
  const [r, g, b] = parseColor(color).map((c) => {
    const s = c / 255;
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrast(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

const key = (color: string) => parseColor(color).join(",");
const REGISTRY = new Set(EDGE_LABEL_TEXT_COLORS.map(key));

// One input per resolveEdgeStroke branch.
const STATUS_CASES: Array<{ name: string; data: Partial<LayerEdgeData> }> = [
  { name: "unresolved", data: {} },
  { name: "valid path", data: { pathValid: true, pathHopCount: 3 } },
  { name: "no path", data: { pathValid: false } },
  { name: "uncabled port", data: { portsCabled: false } },
  { name: "server reason", data: { serverInvalidReason: "no_port_path" } },
];
const DIFF_CASES: Array<LayerEdgeData["diffStatus"]> = [undefined, "added", "removed"];

// The color and the background a text element renders with: its own inline
// value, or the nearest ancestor's (what CSS inheritance and painting give
// it). A label with neither is a failure, not a pass.
function inherited(el: HTMLElement, prop: "color" | "backgroundColor"): string {
  for (let cur: HTMLElement | null = el; cur; cur = cur.parentElement) {
    if (cur.style[prop]) return cur.style[prop];
  }
  return "";
}

function backgroundOf(el: HTMLElement): string {
  const bg = inherited(el, "backgroundColor");
  if (!bg) throw new Error(`no background found for "${el.textContent}"`);
  return bg;
}

// Every element under the labels root that renders its own text.
function textElements(root: HTMLElement): HTMLElement[] {
  return [...root.querySelectorAll<HTMLElement>("span, button")].filter((el) =>
    [...el.childNodes].some((n) => n.nodeType === Node.TEXT_NODE && n.textContent?.trim()),
  );
}

function assertReadable(el: HTMLElement, where: string) {
  const color = inherited(el, "color");
  expect(color, `${where}: "${el.textContent}" has no inline text color`).not.toBe("");
  expect(REGISTRY.has(key(color)), `${where}: ${color} is not in EDGE_LABEL_TEXT_COLORS`).toBe(true);
  const ratio = contrast(color, backgroundOf(el));
  expect(ratio, `${where}: "${el.textContent}" ${color} is ${ratio.toFixed(2)}:1`).toBeGreaterThanOrEqual(MIN_RATIO);
}

function renderLayerEdge(data: LayerEdgeData) {
  const props = {
    id: "e1",
    sourceX: 0,
    sourceY: 0,
    targetX: 100,
    targetY: 0,
    sourcePosition: "right",
    targetPosition: "left",
    data,
  } as unknown as Parameters<typeof LayerEdge>[0];
  return render(<LayerEdge {...props} />);
}

describe("edge label contrast (issue #1323)", () => {
  it("the contrast formula matches WCAG on known pairs", () => {
    expect(contrast("#000000", "#ffffff")).toBeCloseTo(21, 5);
    expect(contrast("#ffffff", "#ffffff")).toBeCloseTo(1, 5);
    // The issue's measured failures.
    expect(contrast("#22c55e", "#ffffff")).toBeCloseTo(2.28, 2);
    expect(contrast("#ef4444", "#ffffff")).toBeCloseTo(3.76, 2);
  });

  it("every registered label text color meets 4.5:1 on the label background", () => {
    expect(EDGE_LABEL_TEXT_COLORS.length).toBeGreaterThan(0);
    for (const color of EDGE_LABEL_TEXT_COLORS) {
      expect(contrast(color, EDGE_LABEL_BACKGROUND), color).toBeGreaterThanOrEqual(MIN_RATIO);
    }
    for (const layer of LAYER_OPTIONS) {
      expect(REGISTRY.has(key(LAYER_STYLES[layer].labelText)), layer).toBe(true);
    }
  });

  it("the status cases reach every status text color and no other", () => {
    const produced = new Set(
      LAYER_OPTIONS.flatMap((layer) =>
        STATUS_CASES.map((c) => resolveEdgeStroke({ layer, ...c.data } as LayerEdgeData).statusTextColor),
      ),
    );
    expect(produced).toEqual(new Set([null, ...Object.values(EDGE_STATUS_TEXT)]));
  });

  for (const layer of LAYER_OPTIONS) {
    for (const status of STATUS_CASES) {
      for (const diffStatus of DIFF_CASES) {
        for (const isProposal of [false, true]) {
          const where = `${layer} ${status.name} diff=${diffStatus ?? "none"} proposal=${isProposal}`;
          it(`line label ${where}: every text passes and the layer badge keeps the layer color`, () => {
            renderLayerEdge({
              layer: layer as EdgeLayerType,
              source_port_name: "eth1",
              target_port_name: "eth2",
              ...status.data,
              diffStatus,
              isProposal,
            } as LayerEdgeData);
            const texts = textElements(screen.getByTestId("labels"));
            // The layer badge and the port pair always render.
            expect(texts.length).toBeGreaterThanOrEqual(2);
            for (const el of texts) assertReadable(el, where);
            const badge = screen.getByText(LAYER_STYLES[layer].label, { exact: true });
            expect(key(badge.style.color)).toBe(key(LAYER_STYLES[layer].labelText));
          });
        }
      }
    }
  }

  it("bundled line labels pass for every member layer and status, and each member pill keeps its layer color", () => {
    const members = LAYER_OPTIONS.flatMap((layer) =>
      STATUS_CASES.map((c, i) => ({
        id: `${layer}-${i}`,
        data: {
          layer,
          source_port_name: `${layer}-s${i}`,
          target_port_name: `${layer}-t${i}`,
          ...c.data,
        } as LayerEdgeData,
      })),
    );
    const props = {
      id: "bundle",
      source: "a",
      target: "b",
      sourceX: 0,
      sourceY: 0,
      targetX: 100,
      targetY: 0,
      sourcePosition: "right",
      targetPosition: "left",
      data: { members, isReadOnly: false },
    } as unknown as Parameters<typeof BundledEdge>[0];
    render(<BundledEdge {...props} />);
    const badge = screen.getByRole("button", { name: `${members.length} connections` });
    assertReadable(badge, "bundle badge (an invalid member)");
    fireEvent.click(badge);
    const texts = textElements(screen.getByTestId("labels"));
    // The badge, one layer pill per member, and a status line for each
    // member whose status is resolved.
    expect(texts.length).toBeGreaterThan(members.length);
    for (const el of texts) assertReadable(el, `bundle member "${el.textContent}"`);
    for (const layer of LAYER_OPTIONS) {
      for (const pill of screen.getAllByText(layer, { exact: true })) {
        expect(key(pill.style.color), `${layer} pill`).toBe(key(LAYER_STYLES[layer].labelText));
      }
    }
  });

  it("a bundle with no invalid member shows its count in the neutral text color", () => {
    const props = {
      id: "bundle",
      source: "a",
      target: "b",
      sourceX: 0,
      sourceY: 0,
      targetX: 100,
      targetY: 0,
      sourcePosition: "right",
      targetPosition: "left",
      data: {
        members: [
          { id: "m1", data: { layer: "L2", pathValid: true, pathHopCount: 1 } },
          { id: "m2", data: { layer: "L1" } },
        ],
        isReadOnly: false,
      },
    } as unknown as Parameters<typeof BundledEdge>[0];
    render(<BundledEdge {...props} />);
    const badge = screen.getByRole("button", { name: "2 connections" });
    expect(key(badge.style.color)).toBe(key("#111827"));
    assertReadable(badge, "bundle badge (all valid)");
  });
});
