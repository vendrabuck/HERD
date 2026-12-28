import { useMemo } from "react";
import type { Side } from "./PortColumn";

/**
 * One handler for each side, stable while `handler` is: `PortColumn` is memoized,
 * so a handler made anew on each render would render its whole column again.
 */
export function useBySide<Args extends unknown[]>(
  handler: (side: Side, ...args: Args) => void,
): Record<Side, (...args: Args) => void> {
  return useMemo(
    () => ({
      source: (...args: Args) => handler("source", ...args),
      target: (...args: Args) => handler("target", ...args),
    }),
    [handler],
  );
}
