import {
  applySettled,
  confirmDescription,
  confirmLabel,
  describeSkipped,
  noneEligibleMessage,
  partitionSelection,
  sharedReason,
  summarizeOutcome,
} from "@/lib/reservationBulk";
import type { BulkAction, SkipReason } from "@/lib/reservationBulk";
import { canCancelAs, canReleaseAs } from "@/lib/reservationStatus";
import type { Reservation, ReservationStatus } from "@/types/reservation.types";

const ME = "me";
const OTHER = "someone-else";
const OWNER = { id: ME, role: "user" };
const ADMIN = { id: "admin-id", role: "admin" };
const STRANGER = { id: "stranger", role: "user" };

function res(id: string, status: ReservationStatus, userId = ME): Reservation {
  return { id, user_id: userId, status } as Reservation;
}

const STATUSES: ReservationStatus[] = [
  "PENDING",
  "PENDING_PROVISION",
  "ACTIVE",
  "COMPLETED",
  "CANCELLED",
  "FAILED",
];

// Reservations here are owned by ME. Three caller kinds by every status: the
// owner, an admin who does not own it, and a non-admin who does not own it.
// Cancel and Release both follow the backend rule: the owner or an admin
// (issue #2164 opened Release to an admin).
const NOT_YOURS_FOR_CALLER: Record<string, { cancel: boolean; release: boolean }> = {
  owner: { cancel: false, release: false },
  admin: { cancel: false, release: false },
  stranger: { cancel: true, release: true },
};
const CALLERS = { owner: OWNER, admin: ADMIN, stranger: STRANGER };

const EXPECT: Record<BulkAction, Record<ReservationStatus, SkipReason | null>> = {
  cancel: {
    PENDING: null,
    PENDING_PROVISION: null,
    ACTIVE: null,
    COMPLETED: "finished",
    CANCELLED: "finished",
    FAILED: "finished",
  },
  release: {
    PENDING: "not_active",
    PENDING_PROVISION: "not_active",
    ACTIVE: null,
    COMPLETED: "finished",
    CANCELLED: "finished",
    FAILED: "finished",
  },
};

describe("partitionSelection eligibility matrix", () => {
  for (const action of ["cancel", "release"] as const) {
    for (const [kind, caller] of Object.entries(CALLERS)) {
      it.each(STATUSES)(`${action}: ${kind}, status %s`, (status) => {
        const { eligible, skipped } = partitionSelection(action, [res("a", status)], caller);
        const notYours = NOT_YOURS_FOR_CALLER[kind][action];
        const want = notYours ? "not_yours" : EXPECT[action][status];
        if (want === null) {
          expect(eligible.map((r) => r.id)).toEqual(["a"]);
          expect(skipped).toEqual([]);
        } else {
          expect(eligible).toEqual([]);
          expect(skipped.map((s) => s.reason)).toEqual([want]);
        }
      });
    }

    it(`${action}: no signed-in user means nothing is eligible`, () => {
      const { eligible, skipped } = partitionSelection(action, [res("a", "ACTIVE")], undefined);
      expect(eligible).toEqual([]);
      expect(skipped[0].reason).toBe("not_yours");
    });
  }

  it("agrees with the single-row gates for every status, owner and caller kind", () => {
    for (const status of STATUSES) {
      for (const owner of [ME, OTHER]) {
        for (const caller of Object.values(CALLERS)) {
          const r = res("a", status, owner);
          expect(partitionSelection("cancel", [r], caller).eligible.length === 1).toBe(
            canCancelAs(r, caller),
          );
          expect(partitionSelection("release", [r], caller).eligible.length === 1).toBe(
            canReleaseAs(r, caller),
          );
        }
      }
    }
  });

  it("partitions a mixed selection per row, keeping order", () => {
    const rows = [res("1", "ACTIVE"), res("2", "CANCELLED"), res("3", "PENDING"), res("4", "ACTIVE", OTHER)];
    const cancel = partitionSelection("cancel", rows, OWNER);
    expect(cancel.eligible.map((r) => r.id)).toEqual(["1", "3"]);
    expect(cancel.skipped.map((s) => [s.reservation.id, s.reason])).toEqual([
      ["2", "finished"],
      ["4", "not_yours"],
    ]);
    const release = partitionSelection("release", rows, OWNER);
    expect(release.eligible.map((r) => r.id)).toEqual(["1"]);
    expect(release.skipped.map((s) => s.reason)).toEqual(["finished", "not_active", "not_yours"]);
  });

  it("skips a locked row as already sent, whatever its status or owner, and names it first (issue #1799)", () => {
    const rows = [res("1", "ACTIVE"), res("2", "ACTIVE"), res("3", "CANCELLED"), res("4", "ACTIVE", OTHER)];
    const locked = new Set(["2", "3", "4"]);
    for (const action of ["cancel", "release"] as const) {
      const part = partitionSelection(action, rows, OWNER, (id) => locked.has(id));
      expect(part.eligible.map((r) => r.id)).toEqual(["1"]);
      expect(part.skipped.map((s) => [s.reservation.id, s.reason])).toEqual([
        ["2", "sent"],
        ["3", "sent"],
        ["4", "sent"],
      ]);
    }
    const mixed = partitionSelection("cancel", rows, OWNER, (id) => id === "2");
    expect(describeSkipped(mixed.skipped)).toBe("1 already sent, 1 already finished, 1 not yours");
    expect(confirmLabel("cancel", mixed)).toBe("Cancel 1 reservation");
    expect(noneEligibleMessage("cancel", partitionSelection("cancel", [rows[1]], OWNER, () => true).skipped)).toBe(
      "None of the selected reservations can be cancelled: 1 already sent.",
    );
    // No predicate: nothing is locked.
    expect(partitionSelection("cancel", [rows[1]], OWNER).eligible.map((r) => r.id)).toEqual(["2"]);
  });

  it("lets an admin cancel and release across owners (issue #2164)", () => {
    const rows = [res("1", "ACTIVE", OTHER), res("2", "ACTIVE", ADMIN.id)];
    expect(partitionSelection("cancel", rows, ADMIN).eligible.map((r) => r.id)).toEqual(["1", "2"]);
    const release = partitionSelection("release", rows, ADMIN);
    expect(release.eligible.map((r) => r.id)).toEqual(["1", "2"]);
    expect(release.skipped).toEqual([]);
  });

  it("still skips another user's rows as not yours for a regular user, for both actions", () => {
    const rows = [res("1", "ACTIVE", OTHER), res("2", "ACTIVE", STRANGER.id)];
    for (const action of ["cancel", "release"] as const) {
      const p = partitionSelection(action, rows, STRANGER);
      expect(p.eligible.map((r) => r.id)).toEqual(["2"]);
      expect(p.skipped.map((s) => s.reason)).toEqual(["not_yours"]);
    }
  });
});

describe("applySettled", () => {
  const ok = { status: "fulfilled", value: undefined } as const;
  const fail = (reason: unknown) => ({ status: "rejected", reason }) as const;
  // An axios-shaped failure: a status and, when given, the server's text.
  const answered = (status: number, detail?: string) => ({ response: { status, data: detail ? { detail } : {} } });
  const reasonOf = (e: unknown) =>
    ((e as { response?: { data?: { detail?: string } } }).response?.data?.detail ?? null);

  it("drops every id when all succeed", () => {
    const out = applySettled(new Set(["a", "b", "c"]), ["a", "b"], [ok, ok], reasonOf);
    expect([...out.remaining]).toEqual(["c"]);
    expect(out.succeeded).toBe(2);
    expect(out.failures).toEqual([]);
    expect(out.unanswered).toEqual([]);
  });

  it.each([[400], [403], [404], [409], [422], [499], [503]])(
    "keeps a row refused with %s selected, with the server's reason (issue #1782)",
    (status) => {
      const out = applySettled(new Set(["a", "b", "c"]), ["a", "b", "c"], [ok, fail(answered(status, "busy")), ok], reasonOf);
      expect([...out.remaining]).toEqual(["b"]);
      expect(out.succeeded).toBe(2);
      expect(out.failures).toEqual([{ id: "b", reason: "busy" }]);
      expect(out.unanswered).toEqual([]);
    },
  );

  it.each([
    ["no answer", new Error("Network Error")],
    ["a 500", answered(500)],
    ["a gateway 502", answered(502)],
    ["a gateway 504", answered(504)],
    ["a 200 the client could not use", answered(200)],
    ["a status outside 100 to 599", answered(600)],
  ])("keeps a row that got %s selected as unanswered, neither done nor refused (issue #1782)", (_case, reason) => {
    const out = applySettled(new Set(["a", "b"]), ["a", "b"], [ok, fail(reason)], reasonOf);
    expect([...out.remaining]).toEqual(["b"]);
    expect(out.succeeded).toBe(1);
    expect(out.failures).toEqual([]);
    expect(out.unanswered).toEqual(["b"]);
  });

  it("judges each row by the rule it is given", () => {
    const out = applySettled(new Set(["a"]), ["a"], [fail(answered(503))], reasonOf, () => true);
    expect(out.unanswered).toEqual(["a"]);
    expect(out.failures).toEqual([]);
  });

  it("keeps an id with no result and counts it as unanswered, never done", () => {
    const out = applySettled(new Set(["a", "b"]), ["a", "b"], [ok], reasonOf);
    expect([...out.remaining]).toEqual(["b"]);
    expect(out.succeeded).toBe(1);
    expect(out.failures).toEqual([]);
    expect(out.unanswered).toEqual(["b"]);
  });

  it("does not mutate the input selection", () => {
    const selection = new Set(["a"]);
    applySettled(selection, ["a"], [ok], reasonOf);
    expect([...selection]).toEqual(["a"]);
  });
});

describe("summaries", () => {
  const fails = (...reasons: (string | null)[]) => reasons.map((reason, i) => ({ id: `f${i}`, reason }));
  const base = { remaining: new Set<string>(), failures: [], unanswered: [] };

  it("sharedReason is the common reason only when every failure agrees", () => {
    expect(sharedReason([])).toBeNull();
    expect(sharedReason(fails("x", "x"))).toBe("x");
    expect(sharedReason(fails("x", "y"))).toBeNull();
    expect(sharedReason(fails("x", null))).toBeNull();
    expect(sharedReason(fails(null))).toBeNull();
    expect(sharedReason(fails(""))).toBeNull();
  });

  it("reports all-success with singular and plural nouns", () => {
    expect(summarizeOutcome("cancel", { ...base, succeeded: 1 })).toBe("Cancelled 1 reservation");
    expect(summarizeOutcome("cancel", { ...base, succeeded: 3 })).toBe("Cancelled 3 reservations");
    expect(summarizeOutcome("release", { ...base, succeeded: 2 })).toBe("Released 2 reservations");
  });

  it("appends the reason when all failures share one", () => {
    const out = { ...base, succeeded: 2, failures: fails("Reservation not found", "Reservation not found") };
    expect(summarizeOutcome("cancel", out)).toBe("Cancelled 2, failed 2: Reservation not found");
  });

  it("gives only the counts when reasons differ or are unknown", () => {
    expect(summarizeOutcome("release", { ...base, succeeded: 1, failures: fails("a", "b") })).toBe("Released 1, failed 2");
    expect(summarizeOutcome("cancel", { ...base, succeeded: 0, failures: fails(null) })).toBe("Cancelled 0, failed 1");
  });

  it("says a row with no usable answer may have been acted on (issue #1782)", () => {
    expect(summarizeOutcome("cancel", { ...base, succeeded: 0, unanswered: ["a"] })).toBe(
      "No usable answer came back for 1 reservation, so it may have been cancelled. Check the list before trying again.",
    );
    expect(summarizeOutcome("release", { ...base, succeeded: 2, unanswered: ["a", "b"] })).toBe(
      "Released 2 reservations. No usable answer came back for 2 reservations, so they may have been released. Check the list before trying again.",
    );
    expect(summarizeOutcome("cancel", { ...base, succeeded: 1, failures: fails("Busy"), unanswered: ["a"] })).toBe(
      "Cancelled 1, failed 1: Busy. No usable answer came back for 1 reservation, so it may have been cancelled. Check the list before trying again.",
    );
  });
});

describe("confirmation text", () => {
  it("states the consequence with no skipped rows (singular and plural)", () => {
    const one = partitionSelection("cancel", [res("1", "ACTIVE")], OWNER);
    expect(confirmDescription("cancel", one)).toBe(
      "Cancel 1 reservation? This releases their devices and cannot be undone.",
    );
    expect(confirmLabel("cancel", one)).toBe("Cancel 1 reservation");
    const two = partitionSelection("release", [res("1", "ACTIVE"), res("2", "ACTIVE")], OWNER);
    expect(confirmDescription("release", two)).toBe(
      "Release 2 reservations? This ends them early and frees their devices.",
    );
  });

  it("reports how many will be acted on and how many skipped, with reasons", () => {
    const rows = [res("1", "ACTIVE"), res("2", "CANCELLED"), res("3", "COMPLETED"), res("4", "ACTIVE", OTHER)];
    const p = partitionSelection("cancel", rows, OWNER);
    expect(confirmDescription("cancel", p)).toBe(
      "Cancel 1 of the 4 selected reservations? This releases their devices and cannot be undone. " +
        "3 will be skipped: 2 already finished, 1 not yours.",
    );
  });

  it("describeSkipped uses a fixed reason order", () => {
    const p = partitionSelection(
      "release",
      [res("1", "ACTIVE", OTHER), res("2", "PENDING"), res("3", "FAILED")],
      OWNER,
    );
    expect(describeSkipped(p.skipped)).toBe("1 already finished, 1 not active, 1 not yours");
  });

  it("explains a disabled action in plain words", () => {
    const p = partitionSelection("release", [res("1", "PENDING"), res("2", "CANCELLED")], OWNER);
    expect(noneEligibleMessage("release", p.skipped)).toBe(
      "None of the selected reservations can be released: 1 already finished, 1 not active.",
    );
    const c = partitionSelection("cancel", [res("1", "CANCELLED")], OWNER);
    expect(noneEligibleMessage("cancel", c.skipped)).toBe(
      "None of the selected reservations can be cancelled: 1 already finished.",
    );
  });
});
