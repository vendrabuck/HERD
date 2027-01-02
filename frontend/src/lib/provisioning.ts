import { hasFields } from "@/lib/errors";
import { ownValue } from "@/lib/ownValue";
import type { Reservation } from "@/types/reservation.types";

/**
 * How far the instances of a reservation are, in words (issue #2584,
 * RES-PROGRESS-6). The server answers `provisioning` while a reservation waits
 * for its dynamic instances and once it has failed for a known reason, null
 * otherwise; an older server leaves the field out. Every field is checked here:
 * an answer of another shape shows nothing, and a state or a reason this build
 * does not know shows the count alone.
 */

/** The sentences to show: `failed` ones are a problem, the others are progress. */
export interface ShownProvisioning {
  failed: boolean;
  headline: string;
  detail: string | null;
}

const isCount = (value: unknown) => Number.isSafeInteger(value) && (value as number) >= 0;

const WAITING_DETAIL: Readonly<Record<string, string>> = {
  waiting:
    "HERD makes instances one at a time, so this reservation waits until the work ahead of it is done.",
  making: "HERD is making them now. The reservation starts when all of them are made.",
  retrying: "The last try failed. HERD tries again by itself.",
  finishing: "The reservation starts in a moment.",
  stopped:
    "HERD is not making any more of them. The reservation fails soon unless it still hears the result. You can cancel it now.",
};

/** What happened, and what to do. */
const FAILURE_DETAIL: Readonly<Record<string, string>> = {
  create_failed:
    "HERD tried to make the instances and could not. Ask an admin why this reservation's runs failed before you book again.",
  not_started:
    "The service that makes instances never started on this reservation. Tell an admin that it may be down, then book again.",
  queue_too_long:
    "The reservation waited too long for the work ahead of it. Book again at a quieter time, or ask an admin to look at the queue.",
  stopped:
    "The service that makes instances stopped partway. Tell an admin that it may be down, then book again.",
  step_overran:
    "A step of the template's recipe did not end within its time limit. Ask an admin to check the recipe and its hypervisor before you book again.",
  given_up:
    "HERD stopped before every instance was made. Ask an admin to check that the template's hypervisor is enabled, then book again.",
  result_lost:
    "The instances were made, but the result never reached the reservation. Book again, and tell an admin if it happens twice.",
  window_ended:
    "The reservation's end time came before every instance was made. Book again with more time.",
};

const UNKNOWN_FAILURE_DETAIL = "HERD could not make the instances in time. Tell an admin, then book again.";

export function shownProvisioning(
  reservation: Pick<Reservation, "status" | "provisioning">,
): ShownProvisioning | null {
  const value: unknown = reservation.provisioning;
  if (
    !hasFields(value, {
      state: (state) => typeof state === "string",
      made: isCount,
      wanted: (wanted) => isCount(wanted) && wanted !== 0,
    })
  ) {
    return null;
  }
  const { state, made, wanted, failure } = value as unknown as {
    state: string;
    made: number;
    wanted: number;
    failure?: unknown;
  };
  const count = `${made} of ${wanted} ${wanted === 1 ? "instance" : "instances"} made`;
  if (reservation.status === "FAILED") {
    const detail = typeof failure === "string" ? ownValue(FAILURE_DETAIL, failure) : undefined;
    return {
      failed: true,
      headline: `This reservation failed with ${count}.`,
      detail:
        (detail ?? UNKNOWN_FAILURE_DETAIL) +
        (made > 0 ? " HERD removes the instances it made." : ""),
    };
  }
  if (reservation.status !== "PENDING_PROVISION") return null;
  return { failed: false, headline: `${count}.`, detail: ownValue(WAITING_DETAIL, state) ?? null };
}
