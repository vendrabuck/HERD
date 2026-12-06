import { Network, Waypoints, Cloud, Cable, Shapes, type LucideIcon } from "lucide-react";

import { ownValue } from "@/lib/ownValue";
import type { NetworkElementType } from "@/types/topology.types";

// The closed v1 element vocabulary (ADR 0012 "Canvas shape"): four fixed
// entries with their own icon and label. Single source of truth, consumed by
// NetworkElementNode.tsx (canvas node chrome), ElementAttachDialog.tsx (the
// port-picker icon), and EquipmentBrowser.tsx (the palette cards); the three
// previously carried their own copy of this table.
// No type annotation on this declaration is deliberate: annotating it as
// ReadonlyArray<{ type: NetworkElementType; ... }> would WIDEN every
// element's `type` field to the full union at the type level, which makes
// the exhaustiveness check below vacuous (it would see full coverage no
// matter what the array actually contains, or is missing). Left to
// inference, `typeof NETWORK_ELEMENT_TYPES[number]["type"]` is the union of
// the LITERAL `type` values actually present, which is what the check needs.
export const NETWORK_ELEMENT_TYPES = [
  { type: "vlan_segment", label: "VLAN segment", icon: Network },
  { type: "subnet", label: "Subnet", icon: Waypoints },
  { type: "external_cloud", label: "External cloud", icon: Cloud },
  { type: "patch_trunk", label: "Patch trunk", icon: Cable },
] as const satisfies ReadonlyArray<{ type: NetworkElementType; label: string; icon: LucideIcon }>;

// Compile-time exhaustiveness: this line only type-checks if the union of
// every `type` field actually present in NETWORK_ELEMENT_TYPES is EXACTLY
// NetworkElementType, neither missing a member nor repeating one into a
// mistaken belief of coverage. A member dropped from the array (or from
// NetworkElementType itself, uncovered here) fails tsc at this line, not
// just the runtime test in networkElements.test.ts.
type CoveredType = (typeof NETWORK_ELEMENT_TYPES)[number]["type"];
const _typesExhaustive: [CoveredType] extends [NetworkElementType]
  ? [NetworkElementType] extends [CoveredType]
    ? true
    : never
  : never = true;
void _typesExhaustive;

function toRecord<V>(
  entries: ReadonlyArray<{ type: NetworkElementType; value: V }>,
): Record<NetworkElementType, V> {
  const record = {} as Record<NetworkElementType, V>;
  for (const { type, value } of entries) record[type] = value;
  return record;
}

export const ELEMENT_ICONS: Record<NetworkElementType, LucideIcon> = toRecord(
  NETWORK_ELEMENT_TYPES.map((entry) => ({ type: entry.type, value: entry.icon })),
);

export const ELEMENT_LABELS: Record<NetworkElementType, string> = toRecord(
  NETWORK_ELEMENT_TYPES.map((entry) => ({ type: entry.type, value: entry.label })),
);

/**
 * The icon of an element whose stored type the editor does not know (issue
 * #1784): cabling stores any string as `element_type`, so a canvas saved
 * through the API, an older canvas, or a shared topology template can carry
 * one.
 */
export const UNKNOWN_ELEMENT_ICON: LucideIcon = Shapes;

/** The label of an element whose stored type is missing, empty, or not a string. */
export const UNKNOWN_ELEMENT_LABEL = "Unknown element";

/**
 * The icon for an element's stored type: the type's own icon, or
 * `UNKNOWN_ELEMENT_ICON` for any other value, a name every object inherits
 * (`constructor`, `toString`, `__proto__`, ...) included. Read through
 * `ownValue`, so such a name never answers with the inherited member.
 */
export function elementIcon(type: unknown): LucideIcon {
  return (typeof type === "string" && ownValue(ELEMENT_ICONS, type)) || UNKNOWN_ELEMENT_ICON;
}

/**
 * The label for an element's stored type: the type's own label, the stored
 * text itself for any other string (so the canvas shows what the element
 * is), or `UNKNOWN_ELEMENT_LABEL` when the type is missing, empty, or not a
 * string.
 */
export function elementTypeLabel(type: unknown): string {
  if (typeof type !== "string" || type === "") return UNKNOWN_ELEMENT_LABEL;
  return ownValue(ELEMENT_LABELS, type) ?? type;
}
