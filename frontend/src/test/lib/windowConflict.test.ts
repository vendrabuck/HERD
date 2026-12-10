import { describe, it, expect, vi, beforeEach } from "vitest";

const { toastError } = vi.hoisted(() => ({ toastError: vi.fn() }));
vi.mock("react-hot-toast", () => ({ default: { error: toastError } }));

import {
  freeFromText,
  windowConflictDetail,
  windowConflictErrorText,
} from "@/lib/errors";
import { toastReservationSaveFailure } from "@/lib/windowConflictToast";
import {
  createAvailabilityRequest,
  editDevicesAvailabilityRequest,
  extensionAvailabilityRequest,
} from "@/lib/availability";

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
const nameOf = (id: string) => NAMES[id] ?? "unknown";

describe("windowConflictDetail (issue #1939)", () => {
  it("reads a well-formed window conflict", () => {
    expect(windowConflictDetail(conflictError(WELL_FORMED))).toEqual(WELL_FORMED);
  });

  it("accepts a refused device with no runs listed and extra keys it does not read", () => {
    const body = { ...WELL_FORMED, extra: 1, conflicts: [conflictEntry({ busy: [], note: "x" })] };
    expect(windowConflictDetail(conflictError(body))).not.toBeNull();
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
    [
      "the second entry malformed",
      { detail: SENTENCE, conflicts: [conflictEntry(), conflictEntry({ device_id: null })] },
    ],
  ];

  it.each(MALFORMED)("refuses a 409 with %s, and errorDetail's fallback shows the sentence or the fallback", (_, body) => {
    const err = conflictError(body);
    expect(windowConflictDetail(err)).toBeNull();
    const expected = typeof (body as { detail?: unknown } | undefined)?.detail === "string" ? SENTENCE : "Fallback";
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
  it("is the sentence, then one line per refused device, in the server's order, by name", () => {
    const a = new Date("2030-01-07T12:00:00Z").toLocaleString();
    const b = new Date("2030-01-09T08:30:00Z").toLocaleString();
    expect(windowConflictErrorText(conflictError(WELL_FORMED), "Fallback", nameOf)).toBe(
      `${SENTENCE}\n` +
        `⁨router-alpha⁩: busy in this window, free from ${a}\n` +
        `⁨switch-beta⁩: busy in this window, free from ${b} at the earliest`,
    );
  });

  it("isolates a device name, so a name with a line break cannot start a line of its own", () => {
    const text = windowConflictErrorText(conflictError(WELL_FORMED), "Fallback", () => "evil\nname");
    expect(text.split("\n")).toHaveLength(3);
  });

  it("names no holder: nothing but the sentence, names, and times reaches the text", () => {
    const body = {
      ...WELL_FORMED,
      conflicts: [conflictEntry({ reservation_ids: ["r-secret"], owner_name: "mallory" })],
    };
    const text = windowConflictErrorText(conflictError(body), "Fallback", nameOf);
    expect(text).not.toContain("r-secret");
    expect(text).not.toContain("mallory");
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
    expect(editDevicesAvailabilityRequest(RES, ["z-9", "held-1", "a-1", "z-9"], before)).toEqual({
      device_ids: ["a-1", "z-9"],
      start_time: "2030-03-01T00:00:00.000Z",
      end_time: "2030-03-02T00:00:00.000Z",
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
      start_time: "2030-03-02T00:00:00.000Z",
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
