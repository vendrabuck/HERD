import { createElement } from "react";
import { elementIcon } from "@/lib/networkElements";

/**
 * The icon for a network element's stored type (issue #1784): the type's own
 * icon, or the generic one for any other value (`elementIcon`). Built with
 * `createElement` because the icon component is chosen from data.
 */
export function ElementTypeIcon({ type, className }: { type: unknown; className?: string }) {
  return createElement(elementIcon(type), { className });
}
