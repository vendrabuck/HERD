import { isolated } from "@/lib/operatorText";

/**
 * THE paths and copy that make the topology templates page reachable without
 * typing its URL (issue #1328): the Topologies page links to it, it links
 * back, an empty list says how a template is made, and the editor's Save as
 * Template confirms a save with a link to it.
 *
 * The templates page cannot address one template (no route, no query
 * parameter), so the save toast links to the list. The list is ordered most
 * recently updated first (TOPO-TMPL-1), so a template just saved is the first
 * row of its first page.
 */
export const TOPOLOGY_TEMPLATES_PATH = "/topology-templates";
export const TOPOLOGIES_PATH = "/topology";

/** The Topologies page header link, beside New Topology. */
export const TOPOLOGY_TEMPLATES_LINK_LABEL = "Topology templates";

/** The templates page header link back to the Topologies page. */
export const BACK_TO_TOPOLOGIES_LABEL = "Back to topologies";

/**
 * The templates page with no template at all. A template is made from a
 * topology's stored canvas (`POST /templates/from-topology/{id}` reads the
 * saved topology, not the editor's unsaved canvas), so the hint says so.
 * Rendered as the lead, then a link to the Topologies page reading
 * `NO_TOPOLOGY_TEMPLATES_LINK`, then the rest.
 */
export const NO_TOPOLOGY_TEMPLATES_LEAD = "No templates yet. To make one,";
export const NO_TOPOLOGY_TEMPLATES_LINK = "open a topology";
export const NO_TOPOLOGY_TEMPLATES_REST =
  "and choose Save as Template. The template copies the topology's last saved canvas, with each device replaced by a role.";

/**
 * The editor's Save as Template success toast. The name is operator text
 * inside the toast's sentence, so it goes through `isolated` (issue #1854).
 */
export function templateSavedText(name: string): string {
  return `Template "${isolated(name)}" saved.`;
}
export const VIEW_TOPOLOGY_TEMPLATES_LABEL = "View topology templates";

/**
 * How long that toast stays: long enough for a pointer to reach its link (a
 * plain success toast stays react-hot-toast's default 2 s). A keyboard user
 * cannot count on reaching it; the Topologies page header link is the path
 * every user has (TOPO-UI-22).
 */
export const TEMPLATE_SAVED_TOAST_MS = 6000;
