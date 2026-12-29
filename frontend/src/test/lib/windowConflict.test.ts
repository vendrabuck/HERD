import { describe, it, expect, vi, beforeEach } from "vitest";

const { toastError } = vi.hoisted(() => ({ toastError: vi.fn() }));
vi.mock("react-hot-toast", () => ({ default: { error: toastError } }));

import {
  aiCommitWindowConflictDetail,
  bookedInWindowText,
  freeFromText,
  windowConflictDetail,
  windowConflictErrorText,
  windowConflictLines,
} from "@/lib/errors";
import { toastReservationSaveFailure } from "@/lib/windowConflictToast";
import {
  MAX_TIMER_DELAY_MS,
  createAvailabilityRequest,
  editDevicesAvailabilityRequest,
  extensionAvailabilityRequest,
  nextAvailabilityRecheck,
} from "@/lib/availability";
import type { DeviceAvailability } from "@/types/reservation.types";

// Issue #1939: the window-conflict 409 (RES-CONFLICT-6) carries `conflicts`
// beside its string `detail`; the narrower checks every field it types (the
// issue #1406 rule) and answers null for anything else, so the caller falls
// back to the sentence. No expectation here depends on the host's time zone:
// every rendered time is computed with the same `toLocaleString` the code uses.

const SENTENCE =
  "Time conflict: devices ['5d1c7d62-0a43-4b52-9d52-0f6f1f0c9f3a', 'a1b2c3d4-0000-4000-8000-000000000002'] already reserved in the requested window";
const DEV_A = "5d1c7d62-0a43-4b52-9d52-0f6f1f0c9f3a";
const DEV_B = "a1b2c3d4-0000-4000-8000-000000000002";

function conflictEntry(overrides: Record<string, unknown> = {}) {
  return {
    device_id: DEV_A,
    free_at: "2030-01-07T12:00:00Z",
    free_at_is_lower_bound: false,
    busy: [{ start_time: "2030-01-07T10:00:00Z", end_time: "2030-01-07T12:00:00Z" }],
    ...overrides,
  };
}

function conflictError(body: unknown, status = 409) {
  return { response: { status, data: body } };
}

const WELL_FORMED = {
  detail: SENTENCE,
  conflicts: [
    conflictEntry(),
    conflictEntry({
      device_id: DEV_B,
      free_at: "2030-01-09T08:30:00Z",
      free_at_is_lower_bound: true,
      busy: [
        { start_time: "2030-01-07T09:00:00Z", end_time: "2030-01-07T11:00:00Z" },
        { start_time: "2030-01-08T00:00:00Z", end_time: "2030-01-09T08:30:00Z" },
      ],
    }),
  ],
};

const NAMES: Record<string, string> = { [DEV_A]: "router-alpha", [DEV_B]: "switch-beta" };
const nameOf = (id: string): string | undefined => NAMES[id];

describe("windowConflictDetail (issue #1939)", () => {
  it("reads a well-formed window conflict", () => {
    expect(windowConflictDetail(conflictError(WELL_FORMED))).toEqual(WELL_FORMED);
  });

  it("accepts a refused device with no runs listed and extra keys it does not read", () => {
    const body = { ...WELL_FORMED, extra: 1, conflicts: [conflictEntry({ busy: [], note: "x" })] };
    expect(windowConflictDetail(conflictError(body))).not.toBeNull();
  });

  it("reads an entry of the device_id alone, beside one with its times", () => {
    const body = { detail: SENTENCE, conflicts: [conflictEntry(), { device_id: DEV_B }] };
    expect(windowConflictDetail(conflictError(body))).toEqual(body);
  });

  // Each malformed field, one at a time, on an otherwise well-formed body.
  const MALFORMED: [string, unknown][] = [
    ["no body", undefined],
    ["a string body", "conflict"],
    ["detail missing", { conflicts: WELL_FORMED.conflicts }],
    ["detail an object", { detail: { message: SENTENCE }, conflicts: WELL_FORMED.conflicts }],
    ["detail a list", { detail: [SENTENCE], conflicts: WELL_FORMED.conflicts }],
    ["conflicts missing (an older server)", { detail: SENTENCE }],
    ["conflicts null", { detail: SENTENCE, conflicts: null }],
    ["conflicts an object", { detail: SENTENCE, conflicts: { [DEV_A]: conflictEntry() } }],
    ["conflicts empty", { detail: SENTENCE, conflicts: [] }],
    ["an entry null", { detail: SENTENCE, conflicts: [null] }],
    ["an entry a string", { detail: SENTENCE, conflicts: [DEV_A] }],
    ["device_id missing", { detail: SENTENCE, conflicts: [conflictEntry({ device_id: undefined })] }],
    ["device_id a number", { detail: SENTENCE, conflicts: [conflictEntry({ device_id: 7 })] }],
    ["free_at null", { detail: SENTENCE, conflicts: [conflictEntry({ free_at: null })] }],
    ["free_at a number", { detail: SENTENCE, conflicts: [conflictEntry({ free_at: 1893931200000 })] }],
    ["free_at not a time", { detail: SENTENCE, conflicts: [conflictEntry({ free_at: "soon" })] }],
    [
      "free_at_is_lower_bound missing",
      { detail: SENTENCE, conflicts: [conflictEntry({ free_at_is_lower_bound: undefined })] },
    ],
    [
      "free_at_is_lower_bound a string",
      { detail: SENTENCE, conflicts: [conflictEntry({ free_at_is_lower_bound: "false" })] },
    ],
    ["busy missing", { detail: SENTENCE, conflicts: [conflictEntry({ busy: undefined })] }],
    ["busy an object", { detail: SENTENCE, conflicts: [conflictEntry({ busy: {} })] }],
    ["a run null", { detail: SENTENCE, conflicts: [conflictEntry({ busy: [null] })] }],
    [
      "a run's start_time not a time",
      {
        detail: SENTENCE,
        conflicts: [conflictEntry({ busy: [{ start_time: "x", end_time: "2030-01-07T12:00:00Z" }] })],
      },
    ],
    [
      "a run's end_time missing",
      {
        detail: SENTENCE,
        conflicts: [conflictEntry({ busy: [{ start_time: "2030-01-07T10:00:00Z" }] })],
      },
    ],
    ["free_at alone missing", { detail: SENTENCE, conflicts: [conflictEntry({ free_at: undefined })] }],
    ["runs and no free_at", { detail: SENTENCE, conflicts: [{ device_id: DEV_A, busy: [] }] }],
    ["every time null", { detail: SENTENCE, conflicts: [{ device_id: DEV_A, free_at: null, free_at_is_lower_bound: null, busy: null }] }],
    ["an entry with no field", { detail: SENTENCE, conflicts: [{}] }],
    [
      "the second entry malformed",
      { detail: SENTENCE, conflicts: [conflictEntry(), conflictEntry({ device_id: null })] },
    ],
  ];

  it.each(MALFORMED)("refuses a 409 with %s, and errorDetail's fallback shows the sentence or the fallback", (_, body) => {
    const err = conflictError(body);
    expect(windowConflictDetail(err)).toBeNull();
    const detail = (body as { detail?: unknown } | undefined)?.detail;
    const holdsSentence = typeof detail === "string" || (detail as { message?: unknown } | undefined)?.message === SENTENCE;
    const expected = holdsSentence ? SENTENCE : "Fallback";
    expect(windowConflictErrorText(err, "Fallback", nameOf)).toBe(expected);
  });

  it.each([400, 403, 422, 503])("refuses the same body under status %i", (status) => {
    expect(windowConflictDetail(conflictError(WELL_FORMED, status))).toBeNull();
  });

  it("refuses a failure with no response at all", () => {
    expect(windowConflictDetail(new Error("Network Error"))).toBeNull();
    expect(windowConflictDetail(null)).toBeNull();
  });
});

describe("freeFromText (issue #1939)", () => {
  it("says the exact time, or that it is the earliest when the server says it is a lower bound", () => {
    const time = new Date("2030-01-07T12:00:00Z").toLocaleString();
    expect(freeFromText("2030-01-07T12:00:00Z", false)).toBe(`free from ${time}`);
    expect(freeFromText("2030-01-07T12:00:00Z", true)).toBe(`free from ${time} at the earliest`);
  });
});

describe("windowConflictErrorText (issue #1939)", () => {
  it("leads with its own words, then one line per refused device, in the server's order, by name (issue #2140)", () => {
    const a = new Date("2030-01-07T12:00:00Z").toLocaleString();
    const b = new Date("2030-01-09T08:30:00Z").toLocaleString();
    expect(windowConflictErrorText(conflictError(WELL_FORMED), "Fallback", nameOf)).toBe(
      "Update refused: 2 devices are booked in this window\n" +
        `⁨router-alpha⁩: busy in this window, free from ${a}\n` +
        `⁨switch-beta⁩: busy in this window, free from ${b} at the earliest`,
    );
  });

  it("isolates a device name, so a name with a line break cannot start a line of its own", () => {
    const text = windowConflictErrorText(conflictError(WELL_FORMED), "Fallback", () => "evil\nname");
    expect(text.split("\n")).toHaveLength(3);
  });

  it("names no holder and no id: nothing but its own words, names, and times reaches the text (issue #2140)", () => {
    const body = {
      ...WELL_FORMED,
      conflicts: [conflictEntry({ reservation_ids: ["r-secret"], owner_name: "mallory" })],
    };
    const text = windowConflictErrorText(conflictError(body), "Fallback", nameOf);
    expect(text).not.toContain("r-secret");
    expect(text).not.toContain("mallory");
    expect(text).not.toContain(DEV_A);
    expect(text).not.toContain("5d1c7d62");
    expect(text).not.toContain(SENTENCE);
  });

  it("says one device in the singular", () => {
    const one = { ...WELL_FORMED, conflicts: [conflictEntry()] };
    expect(windowConflictErrorText(conflictError(one), "Fallback", nameOf).split("\n")[0]).toBe(
      "Update refused: 1 device is booked in this window",
    );
  });

  // Fixed words are not operator text, so they take no isolate (the
  // `isolated` rule), as in the fork save toast; a name always does.
  it("a device the lookup cannot name reads Unknown device, outside any isolate, never its id", () => {
    const text = windowConflictErrorText(conflictError(WELL_FORMED), "Fallback", (id) =>
      id === DEV_A ? "router-alpha" : undefined,
    );
    expect(text.split("\n").slice(1).map((line) => line.split(":")[0])).toEqual([
      "\u2068router-alpha\u2069",
      "Unknown device",
    ]);
    expect(text).not.toContain("a1b2c3d4");
  });

  it("isolates a device that is named Unknown device, since a name is operator text", () => {
    const text = windowConflictErrorText(conflictError(WELL_FORMED), "Fallback", () => "Unknown device");
    expect(text.split("\n").slice(1).map((line) => line.split(":")[0])).toEqual([
      "\u2068Unknown device\u2069",
      "\u2068Unknown device\u2069",
    ]);
  });

  it("keeps an older server's plain 409 sentence", () => {
    expect(windowConflictErrorText(conflictError({ detail: SENTENCE }), "Fallback", nameOf)).toBe(SENTENCE);
  });
});

describe("toastReservationSaveFailure (issue #1939)", () => {
  beforeEach(() => toastError.mockClear());

  it("toasts the per-device text, breakable anywhere, for a window conflict", () => {
    toastReservationSaveFailure(conflictError(WELL_FORMED), "Fallback", nameOf);
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(toastError).toHaveBeenCalledWith(windowConflictErrorText(conflictError(WELL_FORMED), "Fallback", nameOf), {
      className: "[overflow-wrap:anywhere]",
    });
  });

  it("toasts the server's sentence alone for any other failure", () => {
    toastReservationSaveFailure(conflictError({ detail: "Reservation not found" }, 404), "Fallback", nameOf);
    expect(toastError).toHaveBeenCalledWith("Reservation not found");
    toastReservationSaveFailure(new Error("Network Error"), "Fallback", nameOf);
    expect(toastError).toHaveBeenLastCalledWith("Fallback");
  });

  it("says first that nothing was changed for a 503, and for no other status", () => {
    const failed = (status: number, body: unknown = { detail: "the reason" }) => {
      toastReservationSaveFailure(conflictError(body, status), "Fallback", nameOf);
      return toastError.mock.lastCall?.[0];
    };
    const unchanged = "The reservation was not changed. Try again in a minute. Reason: ";
    expect(failed(503)).toBe(`${unchanged}the reason`);
    expect(failed(503, "<html>")).toBe(`${unchanged}Fallback`);
    // With these the edit may have been carried out.
    for (const status of [500, 502, 504]) expect(failed(status)).toBe("the reason");
    expect(failed(409)).toBe("the reason");
  });
});

describe("toastReservationSaveFailure on a device-set edit (issue #2240)", () => {
  beforeEach(() => toastError.mockClear());
  const said = () => toastError.mock.calls.map(([text]) => String(text));

  it("names the devices the topology draws and says what to do", () => {
    const refusal = (device_ids: unknown) =>
      conflictError({ detail: { error: "topology_device_not_member", device_ids } }, 400);
    toastReservationSaveFailure(refusal([DEV_A]), "Fallback", nameOf);
    toastReservationSaveFailure(refusal([DEV_A, "d-none"]), "Fallback", () => undefined);
    // A body out of shape names nothing.
    toastReservationSaveFailure(refusal([7]), "Fallback", nameOf);
    expect(said()).toEqual([
      `Update refused: the topology draws 1 device this reservation would not hold\n\u2068${nameOf(DEV_A)}\u2069\n` +
        "Keep it on the reservation, or take it off the topology first.",
      "Update refused: the topology draws 2 devices this reservation would not hold\nUnknown device\nUnknown device\n" +
        "Keep them on the reservation, or take them off the topology first.",
      "Fallback",
    ]);
  });

  it("adds the caller's hint to a refusal for lines of the reservation, and to no other", () => {
    const ofTheTopology = {
      detail: "a sentence with ids",
      unreachable_edges: [{ source_device_id: DEV_A, target_device_id: null, reason: "no_path" }],
    };
    const lines = { ...ofTheTopology, wiring_of: "reservation" };
    toastReservationSaveFailure(conflictError(lines, 400), "Fallback", nameOf, "Do this first.");
    toastReservationSaveFailure(conflictError(lines, 400), "Fallback", nameOf);
    toastReservationSaveFailure(conflictError(ofTheTopology, 400), "Fallback", nameOf, "Do this first.");
    toastReservationSaveFailure(conflictError(WELL_FORMED), "Fallback", nameOf, "Do this first.");
    expect(said().map((text) => text.endsWith("\nDo this first."))).toEqual([true, false, false, false]);
  });
});

describe("bookedInWindowText and windowConflictLines (issues #1939, #2140)", () => {
  it("counts in the singular and the plural", () => {
    expect(bookedInWindowText(1)).toBe("1 device is booked in this window");
    expect(bookedInWindowText(2)).toBe("2 devices are booked in this window");
    expect(bookedInWindowText(12)).toBe("12 devices are booked in this window");
  });

  it("is one line per device, in order, each name isolated", () => {
    const a = new Date("2030-01-07T12:00:00Z").toLocaleString();
    expect(windowConflictLines([conflictEntry()], nameOf)).toEqual([
      `\u2068router-alpha\u2069: busy in this window, free from ${a}`,
    ]);
    expect(windowConflictLines([], nameOf)).toEqual([]);
  });

  it("ends an entry with no times after busy in this window, Hidden device where it has no name", () => {
    const a = new Date("2030-01-07T12:00:00Z").toLocaleString();
    const entries = [{ device_id: "no-name" }, { device_id: DEV_B }, conflictEntry()];
    expect(windowConflictLines(entries, nameOf)).toEqual([
      "Hidden device: busy in this window",
      "\u2068switch-beta\u2069: busy in this window",
      `\u2068router-alpha\u2069: busy in this window, free from ${a}`,
    ]);
  });
});

describe("aiCommitWindowConflictDetail (issue #2140)", () => {
  const relay = (detail: unknown, status = 409) => ({ response: { status, data: { detail } } });
  const BODY = {
    error: "reservation_window_conflict",
    message: `Failed to create reservation: ${SENTENCE}`,
    conflicts: WELL_FORMED.conflicts,
  };

  it("reads the AI commit's structured relay", () => {
    expect(aiCommitWindowConflictDetail(relay(BODY))).toEqual(BODY);
    const oneWithoutTimes = { ...BODY, conflicts: [{ device_id: DEV_B }, conflictEntry()] };
    expect(aiCommitWindowConflictDetail(relay(oneWithoutTimes))).toEqual(oneWithoutTimes);
  });

  const NOT_A_RELAY: [string, unknown][] = [
    ["another status", relay(BODY, 422)],
    ["a plain string detail", relay(`Failed to create reservation: ${SENTENCE}`)],
    ["another error code", relay({ ...BODY, error: "topology_unwireable" })],
    ["no message", relay({ ...BODY, message: undefined })],
    ["a message that is not text", relay({ ...BODY, message: 7 })],
    ["an empty conflicts list", relay({ ...BODY, conflicts: [] })],
    ["no conflicts list", relay({ ...BODY, conflicts: undefined })],
    ["an entry with no device_id", relay({ ...BODY, conflicts: [conflictEntry({ device_id: undefined })] })],
    ["an entry whose free_at is no instant", relay({ ...BODY, conflicts: [conflictEntry({ free_at: "soon" })] })],
    ["an entry whose flag is not a boolean", relay({ ...BODY, conflicts: [conflictEntry({ free_at_is_lower_bound: "no" })] })],
    ["a run whose time is no instant", relay({ ...BODY, conflicts: [conflictEntry({ busy: [{ start_time: "x", end_time: "y" }] })] })],
    ["the conflicts beside the detail, not inside it", { response: { status: 409, data: WELL_FORMED } }],
    ["no response", new Error("Network Error")],
  ];

  it.each(NOT_A_RELAY)("is null for %s", (_case, err) => {
    expect(aiCommitWindowConflictDetail(err)).toBeNull();
  });
});

describe("the availability questions (issue #1939)", () => {
  // datetime-local values carry no zone: each is read in the viewer's zone,
  // so the expected instants are computed the same way, never written as UTC.
  const START = "2030-03-01T10:00";
  const END = "2030-03-01T12:00";

  it("create: the devices over the typed window, once both times make one", () => {
    expect(createAvailabilityRequest(true, ["d-1", "d-2"], START, END)).toEqual({
      device_ids: ["d-1", "d-2"],
      start_time: new Date(START).toISOString(),
      end_time: new Date(END).toISOString(),
    });
  });

  it.each([
    ["closed", false, ["d-1"], START, END],
    ["no device", true, [], START, END],
    ["no start", true, ["d-1"], "", END],
    ["no end", true, ["d-1"], START, ""],
    ["an unreadable start", true, ["d-1"], "not a time", END],
    ["an end equal to the start", true, ["d-1"], START, START],
    ["an end before the start", true, ["d-1"], END, START],
  ])("create: nothing to ask when %s", (_, open, ids, start, end) => {
    expect(createAvailabilityRequest(open as boolean, ids as string[], start as string, end as string)).toBeNull();
  });

  const RES = {
    id: "r-1",
    device_ids: ["held-1", "held-2"],
    start_time: "2030-03-01T00:00:00Z",
    end_time: "2030-03-02T00:00:00Z",
  };

  it("edit devices: the devices not held, sorted and deduped, from the later of now and the start, own booking excluded", () => {
    const before = new Date("2030-02-28T00:00:00Z");
    // Each bound the reservation supplies is sent as stored (issue #1970).
    expect(editDevicesAvailabilityRequest(RES, ["z-9", "held-1", "a-1", "z-9"], before)).toEqual({
      device_ids: ["a-1", "z-9"],
      start_time: "2030-03-01T00:00:00Z",
      end_time: "2030-03-02T00:00:00Z",
      exclude_reservation_id: "r-1",
    });
    const during = new Date("2030-03-01T06:30:00Z");
    expect(editDevicesAvailabilityRequest(RES, ["a-1"], during)?.start_time).toBe(
      "2030-03-01T06:30:00.000Z",
    );
  });

  it("edit devices: nothing to ask with only held devices, or once the end has passed", () => {
    expect(editDevicesAvailabilityRequest(RES, ["held-1", "held-2"], new Date("2030-02-28T00:00:00Z"))).toBeNull();
    expect(editDevicesAvailabilityRequest(RES, ["a-1"], new Date("2030-03-02T00:00:00Z"))).toBeNull();
    expect(editDevicesAvailabilityRequest(RES, ["a-1"], new Date("2030-03-03T00:00:00Z"))).toBeNull();
  });

  // Issue #1970: a stored time can carry microseconds, which a Date drops. A
  // window start sent a fraction of a millisecond early would meet a booking
  // that ends exactly at the reservation's start, which the server judges free.
  const MICRO = {
    ...RES,
    start_time: "2030-03-01T00:00:00.000500+00:00",
    end_time: "2030-03-02T00:00:00.000250+00:00",
  };

  it("edit devices: a stored start and end with microseconds are sent exactly as stored", () => {
    // Before the start, and inside the start's own millisecond: the start is
    // not before now, so it is sent as stored.
    for (const now of ["2030-02-28T00:00:00.000Z", "2030-03-01T00:00:00.000Z"]) {
      expect(editDevicesAvailabilityRequest(MICRO, ["a-1"], new Date(now))).toEqual({
        device_ids: ["a-1"],
        start_time: "2030-03-01T00:00:00.000500+00:00",
        end_time: "2030-03-02T00:00:00.000250+00:00",
        exclude_reservation_id: "r-1",
      });
    }
    // One millisecond past it, the window starts at now.
    expect(
      editDevicesAvailabilityRequest(MICRO, ["a-1"], new Date("2030-03-01T00:00:00.001Z"))?.start_time,
    ).toBe("2030-03-01T00:00:00.001Z");
  });

  it("edit devices: nothing to ask when a stored time cannot be read", () => {
    const now = new Date("2030-02-28T00:00:00Z");
    expect(editDevicesAvailabilityRequest({ ...RES, start_time: "soon" }, ["a-1"], now)).toBeNull();
    expect(editDevicesAvailabilityRequest({ ...RES, end_time: "later" }, ["a-1"], now)).toBeNull();
  });

  it("end-time edit: the stored end is the window's start exactly as stored, microseconds included", () => {
    expect(extensionAvailabilityRequest(MICRO, "2030-03-05T00:00")?.start_time).toBe(
      "2030-03-02T00:00:00.000250+00:00",
    );
  });

  // Issue #1970: when an Edit devices dialog reads the clock again.
  const answer = (id: string, freeAt: string | null, lowerBound = false): DeviceAvailability => ({
    device_id: id,
    exclusive: true,
    free: freeAt === null,
    free_at: freeAt,
    free_at_is_lower_bound: lowerBound,
    busy: freeAt === null ? [] : [{ start_time: "2030-02-28T00:00:00Z", end_time: freeAt }],
  });
  const RES_END = "2030-03-02T00:00:00Z";
  const NOW = new Date("2030-03-01T06:00:00.000Z");

  it("recheck: one millisecond past the earliest free time still ahead of now and before the end", () => {
    const answers = [
      answer("free", null),
      answer("late", "2030-03-01T09:00:00Z"),
      answer("soon", "2030-03-01T07:00:00Z"),
    ];
    expect(nextAvailabilityRecheck(answers, NOW, RES_END)).toBe(Date.parse("2030-03-01T07:00:00.001Z"));
  });

  it("recheck: a free time with microseconds is followed from the millisecond after it", () => {
    const answers = [answer("micro", "2030-03-01T07:00:00.000999+00:00")];
    expect(nextAvailabilityRecheck(answers, NOW, RES_END)).toBe(Date.parse("2030-03-01T07:00:00.001Z"));
  });

  it("recheck: the boundary at now on both sides", () => {
    // now is the free time's millisecond: one millisecond more is still ahead.
    expect(nextAvailabilityRecheck([answer("x", "2030-03-01T06:00:00.000Z")], NOW, RES_END)).toBe(
      NOW.getTime() + 1,
    );
    // now is already one millisecond past it: the window from now is free.
    expect(nextAvailabilityRecheck([answer("x", "2030-03-01T05:59:59.999Z")], NOW, RES_END)).toBeNull();
  });

  it("recheck: a free time at or after the end, a lower bound, or no busy device follows nothing", () => {
    expect(nextAvailabilityRecheck([], NOW, RES_END)).toBeNull();
    expect(nextAvailabilityRecheck([answer("free", null)], NOW, RES_END)).toBeNull();
    expect(nextAvailabilityRecheck([answer("at-end", RES_END)], NOW, RES_END)).toBeNull();
    expect(nextAvailabilityRecheck([answer("after", "2030-03-03T00:00:00Z", true)], NOW, RES_END)).toBeNull();
    // Just before the end is followed.
    expect(nextAvailabilityRecheck([answer("before", "2030-03-01T23:59:59.999Z")], NOW, RES_END)).toBe(
      Date.parse(RES_END),
    );
  });

  it("recheck: the timer bound is the longest delay setTimeout keeps", () => {
    expect(MAX_TIMER_DELAY_MS).toBe(2147483647);
  });

  // The datetime-local value the end-time field shows for an instant, in the
  // viewer's zone, so each test reads the same instant back in every zone.
  const local = (d: Date) => {
    const shifted = new Date(d.getTime() - d.getTimezoneOffset() * 60000);
    return shifted.toISOString().slice(0, 16);
  };

  it("end-time edit: the booked devices over [old end, new end), own booking excluded", () => {
    const stored = new Date(RES.end_time);
    const newEnd = local(new Date(stored.getTime() + 5 * 3600000));
    expect(extensionAvailabilityRequest(RES, newEnd)).toEqual({
      device_ids: ["held-1", "held-2"],
      start_time: "2030-03-02T00:00:00Z",
      end_time: "2030-03-02T05:00:00.000Z",
      exclude_reservation_id: "r-1",
    });
  });

  it("end-time edit: nothing to ask for an end not later than the stored one, or unreadable", () => {
    const stored = new Date(RES.end_time);
    expect(extensionAvailabilityRequest(RES, local(stored))).toBeNull();
    expect(extensionAvailabilityRequest(RES, local(new Date(stored.getTime() - 3600000)))).toBeNull();
    expect(extensionAvailabilityRequest(RES, "")).toBeNull();
    expect(extensionAvailabilityRequest({ ...RES, device_ids: [] }, "2030-03-05T00:00")).toBeNull();
  });
});
