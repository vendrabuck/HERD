import { useState } from "react";
import { LoadError, LoadErrorNotice, type RefreshableQuery } from "@/components/ui/LoadError";
import { useHeldFailure } from "@/hooks/useHeldFailure";
import { loadState, type LoadableQuery } from "@/lib/loadState";

/** The slice of a TanStack Query result `ReadFailure` reads. */
export interface FailableQuery<T> extends RefreshableQuery<T> {
  errorUpdateCount: number;
  dataUpdatedAt: number;
  fetchStatus: "fetching" | "paused" | "idle";
}

/**
 * What a screen says of one read that failed, in one element: `LoadError` with
 * Retry while nothing was ever read, `LoadErrorNotice` while an earlier answer
 * stays on screen, and nothing otherwise. For a read that fills a part of a
 * screen (a select, a menu, a section) or that is polled; a page whose whole
 * content is one list switches on `loadState` itself.
 *
 * The error stays, with its reason, through every new attempt until the read
 * succeeds or is switched off (`useHeldFailure`), and its button reads
 * "Retrying..." only for a Retry the person asked for, so a poll neither blinks
 * nor makes a screen reader announce the strip again.
 */
export function ReadFailure<T>({
  what,
  query,
  isValid,
  note,
  of,
  compact,
  className,
}: {
  what: string;
  query: FailableQuery<T>;
  /** The same predicate the caller passes to `loadState`. */
  isValid?: (data: T) => boolean;
  /** What the failure means for what the screen still shows. */
  note?: string;
  /** The thing that is read, where the caller can change it (`useHeldFailure`). */
  of?: string;
  compact?: boolean;
  className?: string;
}) {
  const read = useHeldFailure(query, isValid, of);
  // The answers and failures seen when Retry was pressed: one more ends the wait.
  const attempts = `${of ?? ""} ${query.errorUpdateCount} ${query.dataUpdatedAt}`;
  const [askedAt, setAskedAt] = useState<string | null>(null);
  const retrying = askedAt === attempts && query.isFetching;
  const onRetry = () => {
    setAskedAt(attempts);
    void query.refetch();
  };
  if (loadState(read, undefined, isValid) !== "error") {
    return (
      <LoadErrorNotice
        what={what}
        query={query}
        isValid={isValid}
        retrying={retrying}
        onRetry={onRetry}
        compact={compact}
        className={className}
      />
    );
  }
  return (
    <LoadError
      what={what}
      error={read.error}
      note={note}
      onRetry={onRetry}
      retrying={retrying}
      compact={compact}
      className={className}
    />
  );
}

/**
 * The option a select holds while the list of its choices is not there, so a
 * short list never reads as the whole one: still loading, or not read. Nothing
 * once the list has answered. The reason and Retry stand beside the select
 * (`ReadFailure`).
 */
export function UnreadChoicesOption<T>({
  query,
  isValid,
}: {
  query: LoadableQuery<T>;
  isValid?: (data: T) => boolean;
}) {
  const state = loadState(query, undefined, isValid);
  if (state === "loaded") return null;
  return (
    <option disabled value="unread-choices">
      {state === "loading" ? "Loading choices..." : "Choices could not be loaded"}
    </option>
  );
}
