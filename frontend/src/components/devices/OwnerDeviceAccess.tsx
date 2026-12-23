import { cn } from "@/lib/cn";
import { ownerLabel } from "@/lib/nameLabels";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type { OwnerDeviceAccess } from "@/lib/ownerDeviceAccess";

// What the page shows of the owner's device access (issue #2169,
// `@/lib/ownerDeviceAccess`): the reason on a marked row, and the one line for
// an answer that is not in hand.

function OwnerName({ ownerName, startsSentence = false }: { ownerName: string; startsSentence?: boolean }) {
  const { text, named } = ownerLabel(ownerName, startsSentence);
  if (!named) return text;
  return <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(text)}</bdi>;
}

/** `<owner> cannot see this device`, or `The owner ...` when the name is blank. */
export function OwnerCannotSee({ ownerName }: { ownerName: string }) {
  return (
    <span className="text-xs text-gray-500">
      <OwnerName ownerName={ownerName} startsSentence /> cannot see this device
    </span>
  );
}

/**
 * The line above a device list whose marks could not be worked out, while the
 * answer loads and after it failed. Nothing is marked then, and the save is
 * still judged. Announced (`role="status"`) only once the read has failed.
 */
export function OwnerAccessNotice({
  access,
  className,
}: {
  access: OwnerDeviceAccess;
  className?: string;
}) {
  if (!access.unchecked) return null;
  return (
    <p
      data-testid="owner-access-notice"
      role={access.failed ? "status" : undefined}
      className={cn("text-xs text-gray-600", className)}
    >
      Could not check which devices <OwnerName ownerName={access.ownerName} /> can
      see. The save checks it.
    </p>
  );
}
