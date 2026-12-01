import { Link } from "react-router-dom";
import {
  TOPOLOGY_TEMPLATES_PATH,
  VIEW_TOPOLOGY_TEMPLATES_LABEL,
  templateSavedText,
} from "@/lib/topologyTemplateLinks";

/**
 * The body of the editor's Save as Template success toast (issue #1328): the
 * saved name and a link to the topology templates page, the only place a
 * template can be used or deleted. Rendered by react-hot-toast inside the
 * router, so the link navigates in place.
 */
export function TemplateSavedToast({ name }: { name: string }) {
  return (
    <span>
      {templateSavedText(name)}{" "}
      <Link to={TOPOLOGY_TEMPLATES_PATH} className="text-blue-600 hover:underline">
        {VIEW_TOPOLOGY_TEMPLATES_LABEL}
      </Link>
    </span>
  );
}
