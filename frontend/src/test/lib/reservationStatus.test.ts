import {
  canCancel,
  canClassifyPurpose,
  canDeclareLongRunningAs,
  canReadCablePeerNamesAs,
  canRelease,
} from "@/lib/reservationStatus";
import { RESERVATION_STATUSES } from "@/lib/reservationFilters";
import type { PurposeClassification, ReservationStatus } from "@/types/reservation.types";

// Table-driven against every ReservationStatus value (issue #841): the UI
// gate must match the backend's cancel_reservation/release_reservation rule
// exactly (services/reservations/app/services/reservation_service.py:2286
// and :2382), never stricter and never looser.
const CASES: { status: ReservationStatus; cancel: boolean; release: boolean }[] = [
  { status: "PENDING", cancel: true, release: false },
  { status: "PENDING_PROVISION", cancel: true, release: false },
  { status: "ACTIVE", cancel: true, release: true },
  { status: "COMPLETED", cancel: false, release: false },
  { status: "CANCELLED", cancel: false, release: false },
  { status: "FAILED", cancel: false, release: false },
];

describe("canCancel", () => {
  it.each(CASES)("$status -> canCancel $cancel", ({ status, cancel }) => {
    expect(canCancel(status)).toBe(cancel);
  });
});

describe("canRelease", () => {
  it.each(CASES)("$status -> canRelease $release", ({ status, release }) => {
    expect(canRelease(status)).toBe(release);
  });
});

// Issue #822: mirrors trigger_purpose_classify (services/reservations/app/
// routers/purpose_review.py). Eligible means terminal (the proxy for the
// unexposed purpose_classify_requested_at stamp) and no suggestion yet; a
// dismissed or accepted suggestion stays set, so it refuses like any other.
const SUGGESTION: PurposeClassification = {
  distribution: [{ category: "qa_regression", probability: 0.9 }],
  top_category: "qa_regression",
  pass: "end",
  model: "m",
  rationale: "r",
  generated_at: "2026-06-02T01:00:00Z",
  signals_used: ["purpose_text"],
};

const ALL_STATUSES: ReservationStatus[] = [
  "PENDING",
  "PENDING_PROVISION",
  "ACTIVE",
  "COMPLETED",
  "CANCELLED",
  "FAILED",
];
const TERMINAL = new Set<ReservationStatus>(["COMPLETED", "CANCELLED", "FAILED"]);

describe("canClassifyPurpose", () => {
  describe.each([
    { label: "suggestion null", purpose_suggestion: null, hasSuggestion: false },
    { label: "suggestion absent", purpose_suggestion: undefined, hasSuggestion: false },
    { label: "suggestion set", purpose_suggestion: SUGGESTION, hasSuggestion: true },
  ])("$label", ({ purpose_suggestion, hasSuggestion }) => {
    it.each(ALL_STATUSES)("status %s", (status) => {
      expect(canClassifyPurpose({ status, purpose_suggestion })).toBe(
        TERMINAL.has(status) && !hasSuggestion,
      );
    });
  });
});

// Issue #1943: mirrors declare_reservation_long_running and
// clear_reservation_long_running (services/reservations/app/routers/
// reservations.py): the owner alone (an admin who does not own it gets a 404),
// and only while PENDING or ACTIVE (LONG_RUNNING_STATUSES).
describe("canDeclareLongRunningAs", () => {
  const LONG_RUNNING: Record<ReservationStatus, boolean> = {
    PENDING: true,
    PENDING_PROVISION: false,
    ACTIVE: true,
    COMPLETED: false,
    CANCELLED: false,
    FAILED: false,
  };

  it("classifies every status the cancel table lists", () => {
    expect(Object.keys(LONG_RUNNING).sort()).toEqual(CASES.map((c) => c.status).sort());
  });

  it.each(Object.entries(LONG_RUNNING) as [ReservationStatus, boolean][])(
    "%s: the owner may %s, nobody else may",
    (status, allowed) => {
      const reservation = { status, user_id: "owner-1" };
      expect(canDeclareLongRunningAs(reservation, { id: "owner-1", role: "user" })).toBe(allowed);
      for (const role of ["user", "admin", "superadmin"]) {
        expect(canDeclareLongRunningAs(reservation, { id: "other", role })).toBe(false);
      }
      expect(canDeclareLongRunningAs(reservation, null)).toBe(false);
    },
  );
});

// Issue #2141, RES-VIEW-9: the route names switches only while the reservation
// holds its devices, and only for the owner or an admin. Every status is listed,
// so a new one fails until it is placed (the reservations service's own test
// classifies the same statuses the same way).
describe("canReadCablePeerNamesAs", () => {
  const NAMES_ANSWERED_IN: Record<ReservationStatus, boolean> = {
    PENDING: false,
    PENDING_PROVISION: true,
    ACTIVE: true,
    COMPLETED: false,
    CANCELLED: false,
    FAILED: false,
  };

  it("classifies every status", () => {
    expect(Object.keys(NAMES_ANSWERED_IN).sort()).toEqual([...RESERVATION_STATUSES].sort());
  });

  it.each(Object.entries(NAMES_ANSWERED_IN) as [ReservationStatus, boolean][])(
    "%s: the owner and an admin ask exactly when names are answered (%s), anyone else never",
    (status, answered) => {
      const reservation = { status, user_id: "owner-1" };
      expect(canReadCablePeerNamesAs(reservation, { id: "owner-1", role: "user" })).toBe(answered);
      for (const role of ["admin", "superadmin"]) {
        expect(canReadCablePeerNamesAs(reservation, { id: "other", role })).toBe(answered);
      }
      expect(canReadCablePeerNamesAs(reservation, { id: "other", role: "user" })).toBe(false);
      expect(canReadCablePeerNamesAs(reservation, null)).toBe(false);
    },
  );
});
