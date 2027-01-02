import { purposeCategoryLabel } from "@/lib/purposeCategories";
import type {
  PurposeClassification,
  PurposeClassifyOutcome,
  PurposeDistributionEntry,
} from "@/types/reservation.types";

// User-facing wording for the admin "Classify now" action (issue #822), kept
// in one place so the modal and its tests read the same sentences.

export const PURPOSE_CLASSIFY_DISABLED_MESSAGE = "Purpose classification is disabled.";

export const PURPOSE_CLASSIFY_ALREADY_SUGGESTED_MESSAGE =
  "This reservation already has a suggestion. Review it on the Purpose Review page.";

export const PURPOSE_CLASSIFY_NOT_ELIGIBLE_MESSAGE =
  "This reservation is not ready to be classified.";

// Every non-ok outcome of a 200 response. `ok` is handled by
// `purposeClassifySuccessMessage`, so it is not in this map.
export const PURPOSE_CLASSIFY_OUTCOME_MESSAGES: Record<
  Exclude<PurposeClassifyOutcome, "ok">,
  string
> = {
  timeout: "Classification timed out. Check that the AI orchestrator is responding, then try again.",
  transient:
    "The AI orchestrator could not take the request right now. Check its status, then try again.",
  failed: "Classification failed. Check the AI orchestrator logs, then try again.",
  unusable:
    "The AI's answer could not be used, so there is no suggestion. Try again. If it keeps happening, check the AI orchestrator logs: the answer may be cut off at AI_MAX_TOKENS.",
  forbidden:
    "The AI orchestrator refused the request. Check that its internal token matches this service.",
};

export function purposeClassifySuccessMessage(suggestion: PurposeClassification | null): string {
  return suggestion
    ? `Suggested category: ${purposeCategoryLabel(suggestion.top_category)}.`
    : "Classification finished.";
}

// A suggestion answered with `purpose_suggestion_withheld` true (RES-PURPOSE-17)
// leaves out the keys stored too deeply to answer, so any of its fields can be
// missing: these read one field, or nothing, without assuming the rest.
export function suggestionDistribution(
  suggestion: PurposeClassification | null | undefined,
): PurposeDistributionEntry[] {
  const distribution = suggestion?.distribution;
  return Array.isArray(distribution) ? distribution : [];
}

export function suggestionTopCategory(
  suggestion: PurposeClassification | null | undefined,
): string | null {
  const top = suggestion?.top_category;
  return typeof top === "string" ? top : null;
}

// The share of the top category the suggestion shows: the probability of the
// distribution entry whose category is that top category, never simply the
// first entry's. Null when no top category is shown, when no entry names it,
// or when that entry carries no numeric probability; an entry that is not an
// object is passed over.
export function suggestionTopShare(
  suggestion: PurposeClassification | null | undefined,
): number | null {
  const top = suggestionTopCategory(suggestion);
  if (top === null) return null;
  const entry: unknown = suggestionDistribution(suggestion).find(
    (e: unknown) =>
      typeof e === "object" && e !== null && (e as { category?: unknown }).category === top,
  );
  const probability = (entry as { probability?: unknown } | undefined)?.probability;
  return typeof probability === "number" ? probability : null;
}
