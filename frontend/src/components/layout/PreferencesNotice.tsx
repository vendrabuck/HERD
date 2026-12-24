import { useState } from "react";
import { LoadError } from "@/components/ui/LoadError";
import { usePreferencesStore } from "@/stores/preferencesStore";

/**
 * The ONE place that says the person's preferences could not be read (issue
 * #2253) or a change of them could not be saved (issue #2272), under the header
 * on every page, until a read or a save succeeds. The pages themselves keep
 * working, and the changes made are kept. The button reads "Retrying..." only for
 * a Retry the person asked for: a read or a save tried again on a page change must
 * not make a screen reader announce the strip again.
 */
export function PreferencesNotice() {
  const loadFailure = usePreferencesStore((s) => s.loadFailure);
  const saveFailure = usePreferencesStore((s) => s.saveFailure);
  const catchUp = usePreferencesStore((s) => s.catchUp);
  const [retrying, setRetrying] = useState(false);
  const failure = loadFailure ?? saveFailure;
  if (!failure) return null;
  return (
    <LoadError
      {...(loadFailure
        ? {
            what: "your saved list settings",
            note:
              "Lists open with the default filters, sorting, and rows per page. " +
              "Changes you make now are kept for this visit and saved once your settings load.",
          }
        : {
            action: "save" as const,
            what: "your list settings",
            note:
              "Your latest changes to filters, sorting, or rows per page are kept for this visit " +
              "but are not saved yet. HERD tries again when you make another change or open another page.",
          })}
      error={failure.error}
      onRetry={() => {
        setRetrying(true);
        void catchUp().finally(() => setRetrying(false));
      }}
      retrying={retrying}
      className="shrink-0 rounded-none border-x-0 border-t-0 py-2"
    />
  );
}
