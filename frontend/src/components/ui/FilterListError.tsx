import { LoadError, type RefreshableQuery } from "@/components/ui/LoadError";
import type { CheckedFilter } from "@/hooks/useCheckedFilter";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { cn } from "@/lib/cn";

/**
 * The error beside a filter whose list of choices could not be read (issue
 * #2226): the shared `LoadError` with its Retry and, while a saved value waits
 * for that list, the sentence that the saved filter is not applied. Renders
 * nothing in every other state. Stacked, since a filter panel is narrow.
 */
export function FilterListError<T>({
  label,
  what,
  filter,
  list,
}: {
  /** The filter's own label, as the page shows it. */
  label: string;
  /** The choices, in the plural, as they read after "Could not load ". */
  what: string;
  filter: CheckedFilter;
  list: RefreshableQuery<T>;
}) {
  if (!filter.listFailed) return null;
  return (
    <LoadError
      what={what}
      error={list.error}
      note={
        filter.keep !== filter.applied
          ? `Your saved ${label} filter is not applied until the ${what} load.`
          : undefined
      }
      onRetry={() => void list.refetch()}
      retrying={list.isFetching}
      className={cn("flex-col items-start gap-2 px-3 py-2 text-xs", BREAK_ANYWHERE_CLASS)}
    />
  );
}
