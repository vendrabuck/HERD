import { cn } from "@/lib/cn";
import { ownerLabel } from "@/lib/nameLabels";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type { OwnerDeviceAccess } from "@/lib/ownerDeviceAccess";

// What the page shows of the owner's device access (issue #2169,
// `@/lib/ownerDeviceAccess`): the reason on a marked row, and the one line for
// a read that failed.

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
 * The line above a device list whose marks could not be worked out because the
 * read failed. Nothing is marked then, and the save is still judged. While the
 * answer loads nothing is marked either, and nothing is said.
 */
export function OwnerAccessNotice({
  access,
  className,
}: {
  access: OwnerDeviceAccess;
  className?: string;
}) {
  if (!access.failed) return null;
  return (
    <p
      data-testid="owner-access-notice"
      role="status"
      className={cn("text-xs text-gray-600", className)}
    >
      Could not check which devices <OwnerName ownerName={access.ownerName} /> can
      see. The save checks it.
    </p>
  );
}
