import { useState } from "react";
import { usePreferencesStore } from "@/stores/preferencesStore";

/**
 * Calls `restart` when a preferences read that succeeds while the page is open
 * changes what its list shows (issue #2253): the rows then answer other
 * filters, so the page the person was on means nothing. `view` names what the
 * list shows (filters, sort, page size) as one string. A read that changes none
 * of it, and any change the person makes, never calls it. It runs during
 * render, so no request goes out for the new filters at the old page.
 */
export function useRestartOnLatePreferences(view: string, restart: () => void): void {
  const loaded = usePreferencesStore((s) => s.loaded);
  const [seen, setSeen] = useState({ loaded, view });
  if (seen.loaded === loaded && seen.view === view) return;
  setSeen({ loaded, view });
  if (loaded && !seen.loaded && seen.view !== view) restart();
}
