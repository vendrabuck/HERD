import { LoadError } from "@/components/ui/LoadError";
import type { useCablesReadAgain } from "./useCablesReadAgain";

/**
 * Why a form's button is held after a create of `count` cables with no usable answer, and
 * the way on. The toast that says it too lies behind the open dialog.
 */
export function CablesUnreadNotice({
  check,
  count,
}: {
  check: ReturnType<typeof useCablesReadAgain>;
  count: number;
}) {
  if (!check.isUnread) return null;
  const maybe = `No usable answer came back, so ${count === 1 ? "the connection" : `the ${count} connections`} may have been created.`;
  if (!check.failure) {
    return (
      <p role="status" className="text-xs text-gray-600">
        {maybe} Reading the connections again...
      </p>
    );
  }
  return (
    <LoadError
      what="the stored connections"
      error={check.failure.error}
      note={`${maybe} Nothing can be sent until they are read.`}
      onRetry={check.retry}
      retrying={check.failure.retrying}
      compact
    />
  );
}
