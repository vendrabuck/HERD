import { cn } from "@/lib/cn";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import { shownOwnerName, type OwnerDeviceAccess } from "@/lib/ownerDeviceAccess";

// What the page shows of the owner's device access (issue #2169,
// `@/lib/ownerDeviceAccess`): the reason on a marked row, and the one line for
// an answer that is not in hand.

function OwnerName({ ownerName, words }: { ownerName: string; words: string }) {
  const name = shownOwnerName(ownerName);
  if (name === null) return words;
  return <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(name)}</bdi>;
}

/** `<owner> cannot see this device`, or `The owner ...` when the name is blank. */
export function OwnerCannotSee({ ownerName }: { ownerName: string }) {
  return (
    <span className="text-xs text-gray-500">
      <OwnerName ownerName={ownerName} words="The owner" /> cannot see this device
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
      Could not check which devices <OwnerName ownerName={access.ownerName} words="the owner" /> can
      see. The save checks it.
    </p>
  );
}
