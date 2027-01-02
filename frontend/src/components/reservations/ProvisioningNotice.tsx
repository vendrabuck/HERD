import { shownProvisioning } from "@/lib/provisioning";
import type { Reservation } from "@/types/reservation.types";

/**
 * How many of a reservation's instances are made while it waits for them, and why
 * it failed when it did (`shownProvisioning`); nothing for any other reservation.
 * `role="status"`: it changes while the modal is open, and is announced politely.
 */
export function ProvisioningNotice({
  reservation,
}: {
  reservation: Pick<Reservation, "status" | "provisioning">;
}) {
  const shown = shownProvisioning(reservation);
  if (!shown) return null;
  const colors = shown.failed
    ? "border-red-200 bg-red-50 text-red-800"
    : "border-amber-200 bg-amber-50 text-amber-900";
  return (
    <div
      role="status"
      data-testid="provisioning-notice"
      className={`mb-3 space-y-1 rounded-lg border px-3 py-2 text-xs ${colors}`}
    >
      <p className="font-medium">{shown.headline}</p>
      {shown.detail && <p>{shown.detail}</p>}
    </div>
  );
}
