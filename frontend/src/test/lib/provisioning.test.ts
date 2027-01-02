import { describe, expect, it } from "vitest";

import { shownProvisioning } from "@/lib/provisioning";
import type { Provisioning, Reservation } from "@/types/reservation.types";

const shown = (status: Reservation["status"], provisioning: unknown) =>
  shownProvisioning({ status, provisioning: provisioning as Provisioning });

describe("shownProvisioning", () => {
  it.each([
    ["waiting", "one at a time"],
    ["making", "making them now"],
    ["retrying", "tries again by itself"],
    ["finishing", "starts in a moment"],
    ["stopped", "cancel it now"],
  ])("says how many are made and what %s means", (state, words) => {
    const answer = shown("PENDING_PROVISION", { state, made: 2, wanted: 4, failure: null });
    expect(answer).toMatchObject({ failed: false, headline: "2 of 4 instances made." });
    expect(answer?.detail).toContain(words);
  });

  it.each([
    ["create_failed", "could not"],
    ["not_started", "never started"],
    ["queue_too_long", "waited too long"],
    ["stopped", "stopped partway"],
    ["step_overran", "did not end within its time limit"],
    ["given_up", "before every instance was made"],
    ["result_lost", "never reached"],
    ["window_ended", "more time"],
    ["of_a_later_release", "could not make the instances in time"],
    [null, "could not make the instances in time"],
    ["__proto__", "could not make the instances in time"],
  ])("says what %s means and what to do", (failure, words) => {
    const answer = shown("FAILED", { state: "failed", made: 0, wanted: 1, failure });
    expect(answer).toMatchObject({
      failed: true,
      headline: "This reservation failed with 0 of 1 instance made.",
    });
    expect(answer?.detail).toContain(words);
    expect(answer?.detail).toMatch(/[Bb]ook again/);
    expect(answer?.detail).not.toContain("removes");
  });

  it("says that the instances already made are removed", () => {
    const answer = shown("FAILED", { state: "failed", made: 2, wanted: 4, failure: "stopped" });
    expect(answer?.detail).toMatch(/HERD removes the instances it made\.$/);
  });

  it("shows the count alone for a state this build does not know", () => {
    expect(shown("PENDING_PROVISION", { state: "paused", made: 1, wanted: 4 })).toEqual({
      failed: false,
      headline: "1 of 4 instances made.",
      detail: null,
    });
  });

  it.each([
    ["null", null],
    ["a missing field", undefined],
    ["a list", []],
    ["text", "waiting"],
    ["no count", { state: "making", wanted: 4 }],
    ["a negative count", { state: "making", made: -1, wanted: 4 }],
    ["nothing wanted", { state: "making", made: 0, wanted: 0 }],
    ["a state that is no text", { state: 1, made: 0, wanted: 4 }],
  ])("shows nothing for %s", (_, value) => {
    expect(shown("PENDING_PROVISION", value)).toBeNull();
    expect(shown("FAILED", value)).toBeNull();
  });

  it.each(["PENDING", "ACTIVE", "COMPLETED", "CANCELLED"] as const)(
    "shows nothing on a %s reservation",
    (status) => {
      expect(shown(status, { state: "making", made: 1, wanted: 4 })).toBeNull();
    },
  );
});
