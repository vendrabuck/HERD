import {
  actsOnReservationAs,
  addsForAnotherOwnerAs,
  canCancel,
  canCancelAs,
  canClassifyPurpose,
  canDeclareLongRunningAs,
  canEditAs,
  canEditForkAs,
  canReadCablePeerNamesAs,
  canRelease,
  canReleaseAs,
  canViewAsBuiltAs,
  reservationReadAs,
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

// Issue #2164: who may change a reservation. Every helper below is the caller
// rule (the owner, or an admin or superadmin whoever owns it) and its own status
// gate, matching the backend's one loader `get_reservation_owned_or_admin`. The
// table is written out per status and per caller, never computed through the
// helpers; every status is listed, so a new one fails until it is placed.
describe("the edit helpers by caller and status (issue #2164)", () => {
  type Row = { edit: boolean; fork: boolean; asBuilt: boolean; cancel: boolean; release: boolean };
  const BY_STATUS: Record<ReservationStatus, Row> = {
    PENDING: { edit: true, fork: false, asBuilt: false, cancel: true, release: false },
    PENDING_PROVISION: { edit: false, fork: false, asBuilt: false, cancel: true, release: false },
    ACTIVE: { edit: true, fork: true, asBuilt: false, cancel: true, release: true },
    COMPLETED: { edit: false, fork: false, asBuilt: true, cancel: false, release: false },
    CANCELLED: { edit: false, fork: false, asBuilt: true, cancel: false, release: false },
    FAILED: { edit: false, fork: false, asBuilt: true, cancel: false, release: false },
  };
  const NOBODY: Row = { edit: false, fork: false, asBuilt: false, cancel: false, release: false };
  const CALLERS = [
    { label: "the owner (a regular user)", user: { id: "owner-1", role: "user" }, acts: true },
    { label: "the owner (an admin)", user: { id: "owner-1", role: "admin" }, acts: true },
    { label: "an admin", user: { id: "admin-2", role: "admin" }, acts: true },
    { label: "a superadmin", user: { id: "super-3", role: "superadmin" }, acts: true },
    { label: "another regular user", user: { id: "user-4", role: "user" }, acts: false },
    { label: "a caller with no role", user: { id: "user-5", role: null }, acts: false },
    { label: "no user", user: null, acts: false },
  ];

  it("classifies every status", () => {
    expect(Object.keys(BY_STATUS).sort()).toEqual([...RESERVATION_STATUSES].sort());
  });

  describe.each(CALLERS)("$label", ({ user, acts }) => {
    it.each(Object.entries(BY_STATUS) as [ReservationStatus, Row][])("%s", (status, row) => {
      const want = acts ? row : NOBODY;
      const reservation = { status, user_id: "owner-1", topology_id: "topo-1" };
      expect(actsOnReservationAs(reservation, user)).toBe(acts);
      expect(canEditAs(reservation, user)).toBe(want.edit);
      expect(canEditForkAs(reservation, user)).toBe(want.fork);
      // Issue #2169: judged for the owner only when someone else may edit it.
      expect(addsForAnotherOwnerAs(reservation, user)).toBe(want.edit && user?.id !== "owner-1");
      expect(canViewAsBuiltAs(reservation, user)).toBe(want.asBuilt);
      expect(canCancelAs(reservation, user)).toBe(want.cancel);
      expect(canReleaseAs(reservation, user)).toBe(want.release);
      // No topology, no fork to edit or view, whoever asks.
      const noTopology = { ...reservation, topology_id: null };
      expect(canEditForkAs(noTopology, user)).toBe(false);
      expect(canViewAsBuiltAs(noTopology, user)).toBe(false);
    });
  });
});

// Issue #2164: how the page reads one reservation. An admin or superadmin reads
// another user's known row through the admin lookup alone, and their own row, or a
// row known only by id (the editor), by id and then the lookup; a regular user
// reads by id, and not at all when the row is known to be someone else's.
describe("reservationReadAs", () => {
  const mine = { user_id: "user-1" };
  const theirs = { user_id: "someone-else" };
  it.each(["admin", "superadmin"])(
    "an %s reads another user's known row through the lookup alone, and by id otherwise",
    (role) => {
      const user = { id: "user-1", role };
      expect(reservationReadAs(user, mine)).toBe("admin");
      expect(reservationReadAs(user, theirs)).toBe("admin-lookup");
      expect(reservationReadAs(user)).toBe("admin");
    },
  );
  it("a regular user reads their own by id and another user's not at all", () => {
    const user = { id: "user-1", role: "user" };
    expect(reservationReadAs(user, mine)).toBe("owner");
    expect(reservationReadAs(user, theirs)).toBeNull();
    // The editor knows only the id: it asks by id and shows the 404 it gets.
    expect(reservationReadAs(user)).toBe("owner");
  });
  it("no user reads nothing", () => {
    expect(reservationReadAs(null, mine)).toBeNull();
    expect(reservationReadAs(undefined)).toBeNull();
  });
});
