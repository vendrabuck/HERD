import { LoadError } from "@/components/ui/LoadError";
import type { useCablesReadAgain } from "./useCablesReadAgain";

/** Why a form's button is held after a create with no usable answer, and the way on. */
export function CablesUnreadNotice({ check }: { check: ReturnType<typeof useCablesReadAgain> }) {
  if (!check.isUnread) return null;
  if (!check.failure) {
    return (
      <p role="status" className="text-xs text-gray-600">
        Reading the connections again to see what was created...
      </p>
    );
  }
  return (
    <LoadError
      what="the stored connections"
      error={check.failure.error}
      note="Until they are read, it is not known what was created."
      onRetry={check.retry}
      retrying={check.failure.retrying}
      compact
    />
  );
}
