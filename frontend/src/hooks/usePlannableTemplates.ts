import { useTemplates } from "@/api/templates";
import { canBePlanned } from "@/lib/devicePlans";
import { isList, loadState } from "@/lib/loadState";

/** The templates a plan can be made of, and the one picked; one deleted since it was picked is picked no more. */
export function usePlannableTemplates(templateId: string) {
  const query = useTemplates("device");
  const isLoaded = loadState(query, undefined, isList) === "loaded";
  const offered = (isLoaded ? (query.data ?? []) : []).filter(canBePlanned);
  return { query, isLoaded, offered, picked: offered.find((template) => template.id === templateId) ?? null };
}
