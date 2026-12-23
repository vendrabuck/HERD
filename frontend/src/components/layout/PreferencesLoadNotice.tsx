import { useState } from "react";
import { LoadError } from "@/components/ui/LoadError";
import { usePreferencesStore } from "@/stores/preferencesStore";

/**
 * The ONE place that says the person's preferences could not be read (issue
 * #2253), under the header on every page, until a read succeeds. The pages
 * themselves keep working with their defaults. The button reads "Retrying..."
 * only for a Retry the person asked for: a read tried again on a page change
 * must not make a screen reader announce the strip again.
 */
export function PreferencesLoadNotice() {
  const failure = usePreferencesStore((s) => s.loadFailure);
  const load = usePreferencesStore((s) => s.load);
  const [retrying, setRetrying] = useState(false);
  if (!failure) return null;
  return (
    <LoadError
      what="your saved list settings"
      error={failure.error}
      note={
        "Lists open with the default filters, sorting, and rows per page. " +
        "Changes you make now are kept for this visit and saved once your settings load."
      }
      onRetry={() => {
        setRetrying(true);
        void load().finally(() => setRetrying(false));
      }}
      retrying={retrying}
      className="shrink-0 rounded-none border-x-0 border-t-0 py-2"
    />
  );
}
