import { useAvailability } from "@/api/reservations";
import { useSettledAvailabilityRequest } from "@/hooks/useSettledAvailabilityRequest";
import { cn } from "@/lib/cn";
import { freeFromText, loadFailureDetail } from "@/lib/errors";
import type { AvailabilityRequest, DeviceAvailability } from "@/types/reservation.types";

// What the reservation dialogs show of an availability answer (issue #1939,
// RES-AVAIL): each busy device with when it is free again, and never who holds
// it. The answer is advice; the server judges the booking when it is saved, so
// a check that could not be made never blocks saving.

/** The sentence after the failure's reason: the save is still possible. */
export const AVAILABILITY_SAVE_STILL_CHECKED =
  "You can still save; the server checks the devices when you do.";

/**
 * The notice for an availability check that failed (the `LoadErrorNotice`
 * strip): `Could not check availability for this window.`, the reason through
 * `loadFailureDetail` (a 403, 404, 422, or 503 sentence of the route, or that
 * no answer came or it could not be read), that saving still works, and Retry.
 * `role="status"`: the dialog still works, so it is announced politely.
 */
export function AvailabilityCheckFailed({
  error,
  onRetry,
  retrying,
  className,
}: {
  error: unknown;
  onRetry: () => void;
  retrying: boolean;
  className?: string;
}) {
  return (
    <div
      role="status"
      className={cn(
        "flex items-center justify-between gap-4 px-3 py-2 rounded-lg border border-amber-200 bg-amber-50 text-xs text-amber-800",
        className,
      )}
    >
      <p>
        Could not check availability for this window. {loadFailureDetail(error)}{" "}
        {AVAILABILITY_SAVE_STILL_CHECKED}
      </p>
      <button
        type="button"
        onClick={() => {
          if (!retrying) onRetry();
        }}
        aria-disabled={retrying || undefined}
        aria-label={retrying ? undefined : "Retry checking availability"}
        className="shrink-0 px-2 py-1 text-xs font-medium text-amber-800 bg-white border border-amber-300 rounded hover:bg-amber-100 aria-disabled:opacity-50 transition-colors"
      >
        {retrying ? "Retrying..." : "Retry"}
      </button>
    </div>
  );
}

/** The "Busy" badge: the reserved status colors (yellow), as on a RESERVED device. */
export function BusyBadge() {
  return (
    <span className="text-xs font-medium px-1.5 py-0.5 rounded bg-yellow-100 text-yellow-800">
      Busy
    </span>
  );
}

/** "free from <time>" (or "... at the earliest") for one busy device's answer. */
export function BusyFreeFrom({ device }: { device: DeviceAvailability }) {
  if (device.free_at === null) return null;
  return (
    <span className="text-xs text-gray-500">
      {freeFromText(device.free_at, device.free_at_is_lower_bound)}
    </span>
  );
}

/**
 * The busy devices of an answer, one row each: the device's name, the Busy
 * badge, and when it is free again. Renders nothing when every device is free.
 */
export function BusyDeviceList({
  devices,
  nameOf,
  heading = "Busy in this window",
  className,
}: {
  devices: DeviceAvailability[];
  nameOf: (deviceId: string) => string;
  heading?: string;
  className?: string;
}) {
  const busy = devices.filter((d) => !d.free);
  if (busy.length === 0) return null;
  return (
    <div className={cn("rounded-lg border border-gray-200", className)}>
      <p className="px-3 pt-2 text-xs font-medium text-gray-700">
        {heading} ({busy.length})
      </p>
      <ul aria-label={heading} className="px-3 pb-2">
        {busy.map((d) => (
          <li key={d.device_id} className="flex flex-wrap items-center gap-2 py-1 text-sm">
            <span className="text-gray-700">{nameOf(d.device_id)}</span>
            <BusyBadge />
            <BusyFreeFrom device={d} />
          </li>
        ))}
      </ul>
    </div>
  );
}

/**
 * The whole availability check for a dialog that only reports it (the create
 * dialog, the end-time edit, the AI commit): asks about `request` (nothing
 * while it is null), says it is checking, lists the busy devices, says when
 * no device is booked, or shows `AvailabilityCheckFailed`. "Not booked" is all
 * a free answer says: a booking that starts now is also refused for a device
 * that is not AVAILABLE (RES-CREATE-11), which this check does not read.
 * Checking, the free answer, and the busy list share one `role="status"`
 * region that stays in place while one replaces another, so the answer is
 * announced whichever it is. A changed window is asked about only once it
 * has settled (`useSettledAvailabilityRequest`); until then the checking line
 * is shown. The request the component mounts with is asked at once, so a
 * dialog that opens with a complete window keys this component on being open.
 */
export function WindowAvailability({
  request,
  nameOf,
  className,
}: {
  request: AvailabilityRequest | null;
  nameOf: (deviceId: string) => string;
  className?: string;
}) {
  const { settled, pending } = useSettledAvailabilityRequest(request);
  const query = useAvailability(settled);
  if (request === null || request.device_ids.length === 0) return null;
  if (!pending && query.isError) {
    return (
      <AvailabilityCheckFailed
        error={query.error}
        onRetry={() => void query.refetch()}
        retrying={query.isFetching}
        className={className}
      />
    );
  }
  let answer;
  if (pending || !query.data || query.isPlaceholderData) {
    answer = <p className="text-xs text-gray-500">Checking availability...</p>;
  } else if (query.data.every((d) => d.free)) {
    answer = (
      <p className="text-xs text-gray-500">
        {query.data.length === 1
          ? "The device is not booked in this window."
          : `None of the ${query.data.length} devices is booked in this window.`}
      </p>
    );
  } else {
    answer = <BusyDeviceList devices={query.data} nameOf={nameOf} />;
  }
  return (
    <div role="status" className={className}>
      {answer}
    </div>
  );
}
