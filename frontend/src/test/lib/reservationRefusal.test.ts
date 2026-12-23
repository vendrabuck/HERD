import { describe, expect, it } from "vitest";
import { refusedByNameText } from "@/lib/reservationRefusal";
import { wiringErrorText } from "@/lib/deviceLabels";

// Issue #2152: a refusal that answers ids beside its sentence is written with
// names; the server's sentence, which holds the ids, is never the text.
const A = "aaaaaaaa-1111-4222-8333-444455556666";
const B = "bbbbbbbb-1111-4222-8333-444455556666";
const nameOf = (id: string) => (id === A ? "fw-1" : undefined);
const refusal = (beside: object, status = 422) => ({
  response: { status, data: { detail: `Device ${A} not found in inventory`, ...beside } },
});
const text = (beside: object, status?: number) =>
  refusedByNameText(refusal(beside, status), "Reservation refused", nameOf);

describe("refusedByNameText", () => {
  it("names a device that was not found, without saying whether it is deleted or hidden", () => {
    expect(text({ missing_device_ids: [A] })).toBe(
      "Reservation refused: 1 device was not found. It was deleted, or you cannot see it.\n\u2068fw-1\u2069",
    );
    expect(text({ missing_device_ids: [A, B] }, 400)).toBe(
      "Reservation refused: 2 devices were not found. Each was deleted, or you cannot see it.\n\u2068fw-1\u2069\nUnknown device",
    );
  });
  it("names a template through its own lookup, else in words", () => {
    const err = refusal({ missing_template_ids: [A] });
    const heading = "Reservation refused: 1 template was not found. It was deleted, or you cannot see it.\n";
    expect(refusedByNameText(err, "Reservation refused", nameOf, () => "vm")).toBe(`${heading}\u2068vm\u2069`);
    expect(refusedByNameText(err, "Reservation refused", nameOf)).toBe(`${heading}Unknown template`);
  });
  it("names both ends of each line that cannot be wired, and bounds the list", () => {
    const edge = { source_device_id: A, target_device_id: null, reason: "no_path" };
    expect(text({ unreachable_edges: [edge] })).toBe(
      "Reservation refused: 1 line of the topology cannot be wired\n\u2068fw-1\u2069 to Unknown device: no cable path",
    );
    const lines = text({ unreachable_edges: Array(7).fill(edge) })!.split("\n");
    expect(lines).toHaveLength(7);
    expect(lines[0]).toContain("7 lines");
    expect(lines[6]).toBe("and 2 more");
  });
  it("says the lines are of the reservation's wiring where the server says so", () => {
    const edge = { source_device_id: A, target_device_id: null, reason: "no_path" };
    const heading = (count: number, wiring_of: unknown) =>
      text({ unreachable_edges: Array(count).fill(edge), wiring_of }, 400)!.split("\n")[0];
    expect(heading(1, "reservation")).toBe(
      "Reservation refused: 1 line of the reservation's wiring cannot be wired",
    );
    expect(heading(2, "reservation")).toBe(
      "Reservation refused: 2 lines of the reservation's wiring cannot be wired",
    );
    expect(heading(1, "topology")).toBe("Reservation refused: 1 line of the topology cannot be wired");
  });
  it("is null for any other failure, so the caller shows the server's sentence", () => {
    for (const err of [
      undefined,
      new Error("network"),
      refusal({}),
      refusal({ missing_device_ids: [] }),
      refusal({ missing_device_ids: [7] }),
      refusal({ unreachable_edges: [{ source_device_id: A }] }),
      refusal({ missing_device_ids: [A] }, 409),
      { response: { status: 422, data: null } },
    ]) {
      expect(refusedByNameText(err, "Reservation refused", nameOf)).toBeNull();
    }
  });
});

describe("wiringErrorText", () => {
  it("leaves out the row's own switch id, which the heading names, and nothing else", () => {
    expect(wiringErrorText(`recorded hop unresolvable: L2 switch ${A} not found`, A)).toBe(
      "recorded hop unresolvable: L2 switch not found",
    );
    expect(wiringErrorText("driver raised TimeoutError", A)).toBe("driver raised TimeoutError");
  });
});
