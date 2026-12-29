import {
  aiCommitTopologyUnwireableDetail,
  hasFields,
  isInvalidRoute,
  isListOf,
  isOptionalString,
  isString,
  isStringList,
  isStringOrNull,
  configApplyErrorText,
  configRestoreErrorText,
  dailyAiLimitText,
  deletePortErrorText,
  detailText,
  driverCannotConfigureDetail,
  errorDetail,
  formatRestoreBlocked,
  restoreBlockedDetail,
  type NameBlocker,
  formatMixedTypesDetail,
  formatTopologyInUse,
  formatUnconnectableDetail,
  LOGIN_LOCKED_FALLBACK,
  loginRetryAfterSeconds,
  loginRetryAfterText,
  profileSaveErrorText,
  topologyMixedTypesDetail,
  topologyDeleteErrorText,
  topologyInUseDetail,
  topologyUnconnectableDetail,
  VALIDATION_DETAIL_MAX_ITEMS,
  VALIDATION_DETAIL_MAX_LENGTH,
  STRING_DETAIL_MAX_LENGTH,
  type TopologyMixedTypesDetail,
  type TopologyUnconnectableDetail,
} from "@/lib/errors";
import { refusedByReservationLabel } from "@/lib/connectionSharing";

function axiosLike(status: number, detail: unknown) {
  return { response: { status, data: { detail } } };
}

// Issue #1314: every shape a response detail can take, and the one string
// errorDetail gives for it. A FastAPI 422 entry is {type, loc, msg, input, ctx}.
const FALLBACK = "Fallback text";
const TOO_LONG = "String should have at most 100 characters";

function entry(loc: unknown, msg: unknown, extra: Record<string, unknown> = {}) {
  return { type: "string_too_long", loc, msg, input: "SECRET-INPUT", ...extra };
}

const DETAIL_SHAPES: [string, unknown, string][] = [
  ["a plain string passes through", "Name already in use", "Name already in use"],
  ["an empty string falls back", "", FALLBACK],
  ["a blank string falls back", "   ", FALLBACK],
  ["undefined falls back", undefined, FALLBACK],
  ["null falls back", null, FALLBACK],
  ["a number falls back", 422, FALLBACK],
  ["a boolean falls back", true, FALLBACK],
  ["an object with a message is that message", { message: "x", error: "e" }, "x"],
  ["an object with a message and other fields is the message alone", { message: "x", reservations: [{ status: "ACTIVE" }] }, "x"],
  [
    "an object's message is cut like a plain string",
    { message: "m".repeat(STRING_DETAIL_MAX_LENGTH + 1) },
    "m".repeat(STRING_DETAIL_MAX_LENGTH - 3) + "...",
  ],
  ["an object without a message falls back", { error: "e", detail: "d", msg: "m" }, FALLBACK],
  ["an object with an empty message falls back", { message: "" }, FALLBACK],
  ["an object with a blank message falls back", { message: "  " }, FALLBACK],
  ["an object whose message is a number falls back", { message: 7 }, FALLBACK],
  ["an object whose message is null falls back", { message: null }, FALLBACK],
  ["an object whose message is an object with a message falls back", { message: { message: "x" } }, FALLBACK],
  ["an object whose message is a validation list falls back", { message: [{ msg: "x" }] }, FALLBACK],
  ["an empty object falls back", {}, FALLBACK],
  ["a list of objects with a message falls back", [{ message: "x" }], FALLBACK],
  ["an empty list falls back", [], FALLBACK],
  ["a body field drops the body source", [entry(["body", "name"], TOO_LONG)], "name: " + TOO_LONG],
  [
    "a query parameter drops the query source",
    [entry(["query", "limit"], "Input should be a valid integer")],
    "limit: Input should be a valid integer",
  ],
  [
    "a nested location is dotted, list indexes included",
    [entry(["body", "ports", 0, "name"], "Field required")],
    "ports.0.name: Field required",
  ],
  ["a bare source location is kept", [entry(["body"], "Field required")], "body: Field required"],
  [
    "empty and blank location parts are dropped",
    [entry(["body", "", " ", "name", ""], "Field required")],
    "name: Field required",
  ],
  ["a location of only blank parts after the source keeps the source", [entry(["body", "", ""], "m")], "body: m"],
  ["an entry without loc is its msg alone", [{ msg: "Value error, bad" }], "Value error, bad"],
  [
    "a location with a non-scalar part is dropped, the msg kept",
    [entry(["body", { x: 1 }], "Field required")],
    "Field required",
  ],
  [
    "two entries are joined with a semicolon",
    [entry(["body", "name"], TOO_LONG), entry(["body", "description"], "Field required")],
    "name: " + TOO_LONG + "; description: Field required",
  ],
  ["an entry without msg falls back", [{ type: "missing", loc: ["body", "name"] }], FALLBACK],
  ["an entry with a non-string msg falls back", [entry(["body", "name"], { m: 1 })], FALLBACK],
  ["an entry with a blank msg falls back", [entry(["body", "name"], "  ")], FALLBACK],
  ["a null entry falls back", [null], FALLBACK],
  ["a string entry falls back", ["just text"], FALLBACK],
  ["a nested list falls back", [[entry(["body", "name"], TOO_LONG)]], FALLBACK],
  [
    "one bad entry among good ones falls back",
    [entry(["body", "name"], TOO_LONG), { loc: ["body", "x"] }],
    FALLBACK,
  ],
];

describe("errorDetail and detailText shapes (issue #1314)", () => {
  it.each(DETAIL_SHAPES)("%s", (_label, detail, expected) => {
    const text = errorDetail(axiosLike(422, detail), FALLBACK);
    expect(typeof text).toBe("string");
    expect(text).toBe(expected);
    expect(detailText(detail, FALLBACK)).toBe(expected);
  });

  it("never shows the input echo of a 422 entry", () => {
    expect(errorDetail(axiosLike(422, [entry(["body", "name"], TOO_LONG)]), FALLBACK)).not.toContain(
      "SECRET-INPUT",
    );
  });

  it("falls back for an error without a response, or not an object at all", () => {
    for (const err of [new Error("Network Error"), null, undefined, "boom", 7, { response: null }]) {
      expect(errorDetail(err, FALLBACK)).toBe(FALLBACK);
    }
  });

  it("names the first entries and counts the rest", () => {
    const many = Array.from({ length: VALIDATION_DETAIL_MAX_ITEMS + 2 }, (_, i) =>
      entry(["body", "f" + i], "Field required"),
    );
    expect(errorDetail(axiosLike(422, many), FALLBACK)).toBe(
      "f0: Field required; f1: Field required; f2: Field required (and 2 more)",
    );
  });

  it("cuts a long 422 text to the length bound with an ellipsis", () => {
    const text = errorDetail(axiosLike(422, [entry(["body", "name"], "x".repeat(1000))]), FALLBACK);
    expect(text).toHaveLength(VALIDATION_DETAIL_MAX_LENGTH);
    expect(text.startsWith("name: xxx")).toBe(true);
    expect(text.endsWith("...")).toBe(true);
  });

  it("cuts by code point, never leaving half a surrogate pair", () => {
    const wide = "\u{20000}".repeat(VALIDATION_DETAIL_MAX_LENGTH);
    const text = errorDetail(axiosLike(422, [{ msg: wide }]), FALLBACK);
    expect(Array.from(text)).toHaveLength(VALIDATION_DETAIL_MAX_LENGTH);
    expect(text).not.toMatch(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])/);
  });

  it.each([
    ["one under the cap", STRING_DETAIL_MAX_LENGTH - 1, false],
    ["at the cap", STRING_DETAIL_MAX_LENGTH, false],
    ["one over the cap", STRING_DETAIL_MAX_LENGTH + 1, true],
    ["a megabyte", 1_000_000, true],
  ])("bounds a plain string detail: %s", (_label, length, cut) => {
    const long = "y".repeat(length);
    const text = errorDetail(axiosLike(400, long), FALLBACK);
    if (cut) {
      expect(text).toHaveLength(STRING_DETAIL_MAX_LENGTH);
      expect(text.endsWith("...")).toBe(true);
    } else {
      expect(text).toBe(long);
    }
  });

  it("shows a window conflict's sentence whatever the conflicts list beside it holds (issue #1939)", () => {
    const sentence =
      "Time conflict: devices ['5d1c7d62-0a43-4b52-9d52-0f6f1f0c9f3a'] already reserved in the requested window";
    const err = {
      response: {
        status: 409,
        data: {
          detail: sentence,
          conflicts: [
            {
              device_id: "5d1c7d62-0a43-4b52-9d52-0f6f1f0c9f3a",
              free_at: "2030-01-07T12:00:00Z",
              busy: [{ start_time: "2030-01-07T10:00:00Z", end_time: "2030-01-07T12:00:00Z" }],
            },
          ],
        },
      },
    };
    expect(errorDetail(err, FALLBACK)).toBe(sentence);
  });
});

const DETAIL: TopologyUnconnectableDetail = {
  error: "topology_unconnectable",
  pairs: [
    {
      source_role: "fw-a",
      target_role: "client",
      source_template: "EX3400",
      target_template: "Ubuntu Client",
    },
    {
      source_role: "fw-b",
      target_role: "client",
      source_template: "EX3400",
      target_template: "Ubuntu Client",
    },
  ],
  message: "The lab has no cabled path for 2 proposed connections.",
};

describe("topologyUnconnectableDetail", () => {
  it("narrows the structured 422 body", () => {
    expect(topologyUnconnectableDetail(axiosLike(422, DETAIL))).toEqual(DETAIL);
  });

  it("returns null for a different status carrying the same body", () => {
    expect(topologyUnconnectableDetail(axiosLike(409, DETAIL))).toBeNull();
  });

  it("returns null for a plain-string detail", () => {
    expect(topologyUnconnectableDetail(axiosLike(422, "Unprocessable"))).toBeNull();
  });

  it("returns null for another structured 422 (the fork malformed shape)", () => {
    expect(
      topologyUnconnectableDetail(axiosLike(422, { error: "l3_intent_malformed" })),
    ).toBeNull();
  });

  it("returns null when pairs is not an array", () => {
    expect(
      topologyUnconnectableDetail(
        axiosLike(422, { error: "topology_unconnectable", pairs: null, message: "x" }),
      ),
    ).toBeNull();
  });

  it("returns null for a non-axios error", () => {
    expect(topologyUnconnectableDetail(new Error("boom"))).toBeNull();
  });
});

describe("formatUnconnectableDetail", () => {
  it("renders one 'source to target' line per pair under the message", () => {
    expect(formatUnconnectableDetail(DETAIL)).toBe(
      "The lab has no cabled path for 2 proposed connections.\n\u2068fw-a\u2069 to \u2068client\u2069\n\u2068fw-b\u2069 to \u2068client\u2069",
    );
  });

  it("falls back to a sentence when the server sends none", () => {
    const text = formatUnconnectableDetail({ ...DETAIL, message: "" });
    expect(text).toMatch(/cannot be wired/);
    expect(text).toContain("\u2068fw-a\u2069 to \u2068client\u2069");
  });

  it("returns the message alone when there are no pairs", () => {
    expect(formatUnconnectableDetail({ ...DETAIL, pairs: [] })).toBe(DETAIL.message);
  });

  it("holds a role name with a stray U+2069, an open isolate, or a separator inside its isolate (issue #1854)", () => {
    // The stray U+2069 is dropped, the U+000A is a space (no new line), the open U+2067 is closed.
    const pairs = [{ ...DETAIL.pairs[0], source_role: "fw\u2069\u202E-a", target_role: "c\n\u2067x" }];
    expect(formatUnconnectableDetail({ ...DETAIL, message: "M", pairs })).toBe(
      "M\n\u2068fw\u202E-a\u2069 to \u2068c \u2067x\u2069\u2069",
    );
  });
});

describe("topologyMixedTypesDetail (#1038)", () => {
  const MIXED: TopologyMixedTypesDetail = {
    error: "topology_mixed_types",
    groups: [
      { topology_type: "CLOUD", roles: ["vm"], templates: ["CloudVM"] },
      { topology_type: "PHYSICAL", roles: ["fw", "sw"], templates: ["EX3400", "QFX"] },
    ],
    message: "The proposal mixes CLOUD and PHYSICAL devices.",
  };

  it("narrows the structured 422 body", () => {
    expect(topologyMixedTypesDetail(axiosLike(422, MIXED))).toEqual(MIXED);
  });

  it("returns null for the unconnectable 422 and a plain string", () => {
    expect(topologyMixedTypesDetail(axiosLike(422, DETAIL))).toBeNull();
    expect(topologyMixedTypesDetail(axiosLike(422, "Unprocessable"))).toBeNull();
    expect(topologyMixedTypesDetail(axiosLike(409, MIXED))).toBeNull();
  });

  it("holds a template name with a stray U+2069, an open isolate, or a separator inside its isolate (issue #1854)", () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    const groups = [{ topology_type: "PHYSICAL" as const, roles: ["fw"], templates: ["EX\u2069\u202E1", "Q\u2029\u2067x"] }];
    expect(formatMixedTypesDetail({ ...MIXED, message: "M", groups })).toBe(
      "M\nPHYSICAL: \u2068EX\u202E1\u2069, \u2068Q \u2067x\u2069\u2069",
    );
  });

  it("renders the message then one line per type", () => {
    expect(formatMixedTypesDetail(MIXED)).toBe(
      "The proposal mixes CLOUD and PHYSICAL devices.\nCLOUD: \u2068CloudVM\u2069\nPHYSICAL: \u2068EX3400\u2069, \u2068QFX\u2069",
    );
  });
});

describe("dailyAiLimitText (issue #2338)", () => {
  const resetAt = "2030-01-08T00:00:00+00:00";
  it.each([
    [
      "the quota object",
      { limit: 1, used: 2, remaining: 0, reset_at: resetAt },
      `Daily AI limit reached; it resets at ${new Date(resetAt).toLocaleString()}`,
    ],
    ["a sentence", "Slow down", "Slow down"],
    ["a reset time that names no instant", { reset_at: "soon" }, "Daily AI limit reached"],
    ["a reset time that is a number", { reset_at: 1893974400 }, "Daily AI limit reached"],
    ["an object with no reset time", { limit: 1 }, "Daily AI limit reached"],
    ["null", null, "Daily AI limit reached"],
    ["nothing", undefined, "Daily AI limit reached"],
  ])("words %s", (_case, detail, text) => {
    expect(dailyAiLimitText(detail)).toBe(text);
  });
});

// Issue #1406: a structured narrower checks every field its type names, list
// entries included, so a renderer can never be handed an object where it
// expects text.
describe("the shared field checks (issue #1406)", () => {
  it("hasFields wants a plain object whose named fields pass", () => {
    const fields = { a: isString, b: isOptionalString };
    expect(hasFields({ a: "x", b: "y" }, fields)).toBe(true);
    expect(hasFields({ a: "x" }, fields)).toBe(true);
    expect(hasFields({ a: "x", b: "y", c: {} }, fields)).toBe(true);
    expect(hasFields({ a: 1 }, fields)).toBe(false);
    expect(hasFields({ a: "x", b: null }, fields)).toBe(false);
    expect(hasFields({}, fields)).toBe(false);
    for (const value of [null, undefined, "x", 1, ["x"], true]) {
      expect(hasFields(value, fields)).toBe(false);
    }
  });

  it("hasFields reads only a field's own value, never one inherited from Object", () => {
    // `toString` is inherited by every object; it must read as absent.
    expect(hasFields({}, { toString: isOptionalString })).toBe(true);
    expect(hasFields({}, { constructor: (v: unknown) => v === undefined })).toBe(true);
  });

  it("isListOf wants an array whose every entry passes; an empty one passes", () => {
    expect(isListOf([], isString)).toBe(true);
    expect(isListOf(["a", "b"], isString)).toBe(true);
    expect(isListOf(["a", 1], isString)).toBe(false);
    expect(isListOf([null], isString)).toBe(false);
    for (const value of [null, undefined, "ab", { 0: "a", length: 1 }]) {
      expect(isListOf(value, isString)).toBe(false);
    }
    expect(isStringList(["a"])).toBe(true);
    expect(isStringList([["a"]])).toBe(false);
  });

  it("isStringOrNull and isOptionalString differ only on null and absence", () => {
    expect(isStringOrNull(null)).toBe(true);
    expect(isStringOrNull(undefined)).toBe(false);
    expect(isOptionalString(undefined)).toBe(true);
    expect(isOptionalString(null)).toBe(false);
    for (const check of [isString, isStringOrNull, isOptionalString]) {
      expect(check("")).toBe(true);
      expect(check({})).toBe(false);
      expect(check(1)).toBe(false);
    }
  });

  it("isInvalidRoute matches cabling's InvalidRoute and nothing looser", () => {
    const route = { node_id: "n", device_id: "d", index: 2, reason: "l3_bad_next_hop", detail: null };
    expect(isInvalidRoute(route)).toBe(true);
    expect(isInvalidRoute({ ...route, device_id: null, index: null, detail: "why" })).toBe(true);
    for (const broken of [
      { ...route, node_id: undefined },
      { ...route, device_id: undefined },
      { ...route, index: undefined },
      { ...route, index: 1.5 },
      { ...route, index: "2" },
      { ...route, reason: { code: 1 } },
      { ...route, detail: ["x"] },
      null,
      [route],
    ]) {
      expect(isInvalidRoute(broken)).toBe(false);
    }
  });
});

describe("the AI narrowers check every entry they format (issue #1406)", () => {
  it("topologyUnconnectableDetail refuses a non-string message or a malformed pair", () => {
    const pair = DETAIL.pairs[0];
    for (const detail of [
      { ...DETAIL, message: { text: "x" } },
      { ...DETAIL, message: undefined },
      { ...DETAIL, pairs: [pair, null] },
      { ...DETAIL, pairs: [{ ...pair, source_role: 1 }] },
      { ...DETAIL, pairs: [{ ...pair, target_role: {} }] },
      { ...DETAIL, pairs: [{ ...pair, source_template: null }] },
      { ...DETAIL, pairs: [{ ...pair, target_template: ["t"] }] },
    ]) {
      expect(topologyUnconnectableDetail(axiosLike(422, detail))).toBeNull();
    }
  });

  it("topologyMixedTypesDetail refuses a non-string message or a malformed group", () => {
    const group = { topology_type: "CLOUD", roles: ["vm"], templates: ["CloudVM"] };
    const mixed = { error: "topology_mixed_types", groups: [group], message: "m" };
    expect(topologyMixedTypesDetail(axiosLike(422, mixed))).toEqual(mixed);
    for (const detail of [
      { ...mixed, message: ["m"] },
      { ...mixed, groups: [null] },
      { ...mixed, groups: [{ ...group, topology_type: 1 }] },
      { ...mixed, groups: [{ ...group, roles: "vm" }] },
      { ...mixed, groups: [{ ...group, templates: [null] }] },
    ]) {
      expect(topologyMixedTypesDetail(axiosLike(422, detail))).toBeNull();
    }
  });

  it("aiCommitTopologyUnwireableDetail refuses a non-string message or a malformed edge", () => {
    const edge = { edge_id: "e1", source_role: "fw-a", target_role: "sw-a", reason: "no_path" };
    const body = { error: "topology_unwireable", invalid_edges: [edge], message: "m" };
    expect(aiCommitTopologyUnwireableDetail(axiosLike(422, body))).toEqual(body);
    for (const detail of [
      { ...body, message: {} },
      { ...body, invalid_edges: [null] },
      { ...body, invalid_edges: [{ ...edge, edge_id: null }] },
      { ...body, invalid_edges: [{ ...edge, source_role: 1 }] },
      { ...body, invalid_edges: [{ ...edge, target_role: {} }] },
      { ...body, invalid_edges: [{ ...edge, reason: ["no_path"] }] },
    ]) {
      expect(aiCommitTopologyUnwireableDetail(axiosLike(422, detail))).toBeNull();
    }
  });
});

describe("topologyInUseDetail (#977)", () => {
  const IN_USE = { error: "topology_in_use", reservation_ids: ["r-1", "r-2"] };

  it("narrows the structured 409 body", () => {
    expect(topologyInUseDetail(axiosLike(409, IN_USE))).toEqual(IN_USE);
  });

  it("narrows an empty id list (the shape still matches)", () => {
    const empty = { error: "topology_in_use", reservation_ids: [] };
    expect(topologyInUseDetail(axiosLike(409, empty))).toEqual(empty);
  });

  it.each([
    ["a different status", axiosLike(503, IN_USE)],
    ["a plain-string 409", axiosLike(409, "Conflict")],
    ["another structured 409", axiosLike(409, { error: "device_in_use", reservation_ids: [] })],
    ["reservation_ids missing", axiosLike(409, { error: "topology_in_use" })],
    ["reservation_ids not a list", axiosLike(409, { error: "topology_in_use", reservation_ids: "r" })],
    ["a non-string id", axiosLike(409, { error: "topology_in_use", reservation_ids: [1] })],
    ["a non-axios error", new Error("boom")],
  ])("returns null for %s", (_label, err) => {
    expect(topologyInUseDetail(err)).toBeNull();
  });
});

describe("formatTopologyInUse (#977)", () => {
  it("uses the singular for one reservation", () => {
    expect(formatTopologyInUse({ error: "topology_in_use", reservation_ids: ["r-1"] })).toBe(
      "In use by 1 reservation. Cancel it or wait for it to end, then delete again.",
    );
  });

  it("uses the plural for several", () => {
    expect(
      formatTopologyInUse({ error: "topology_in_use", reservation_ids: ["r-1", "r-2", "r-3"] }),
    ).toBe("In use by 3 reservations. Cancel them or wait for them to end, then delete again.");
  });
});

describe("topologyDeleteErrorText (#977)", () => {
  it("gives the in-use wording for the structured 409", () => {
    expect(
      topologyDeleteErrorText(
        axiosLike(409, { error: "topology_in_use", reservation_ids: ["r-1"] }),
        "fallback",
      ),
    ).toBe("In use by 1 reservation. Cancel it or wait for it to end, then delete again.");
  });

  it("passes a plain-string detail through (the fail-closed 503)", () => {
    expect(
      topologyDeleteErrorText(axiosLike(503, "Could not verify topology is not in use"), "fb"),
    ).toBe("Could not verify topology is not in use");
  });

  it("falls back when the 409 detail is not in shape", () => {
    expect(
      topologyDeleteErrorText(axiosLike(409, { error: "topology_in_use" }), "fallback"),
    ).toBe("fallback");
  });
});

describe("deletePortErrorText (issue #1023)", () => {
  it("names the connection count for a port_cabled refusal", () => {
    expect(
      deletePortErrorText(
        axiosLike(409, { error: "port_cabled", connection_count: 1, connection_ids: ["c1"] }),
      ),
    ).toBe("Port is still cabled (1 connection) and cannot be deleted. Remove its cables first.");
    expect(
      deletePortErrorText(
        axiosLike(409, { error: "port_cabled", connection_count: 12, connection_ids: [] }),
      ),
    ).toBe("Port is still cabled (12 connections) and cannot be deleted. Remove its cables first.");
  });

  it("drops the count when it is missing or not a positive number", () => {
    for (const count of [undefined, 0, -1, "3"]) {
      expect(
        deletePortErrorText(axiosLike(409, { error: "port_cabled", connection_count: count })),
      ).toBe("Port is still cabled and cannot be deleted. Remove its cables first.");
    }
  });

  it("passes a plain-string detail through (404, the fail-closed 503)", () => {
    expect(deletePortErrorText(axiosLike(503, "Could not verify port is not cabled"))).toBe(
      "Could not verify port is not cabled",
    );
    expect(deletePortErrorText(axiosLike(404, "Port not found"))).toBe("Port not found");
  });

  it("falls back for any other shape, never returning an object", () => {
    expect(deletePortErrorText(axiosLike(409, { error: "device_cabled" }))).toBe(
      "Failed to delete port",
    );
    expect(deletePortErrorText(axiosLike(500, { error: "port_cabled" }))).toBe(
      "Failed to delete port",
    );
    expect(deletePortErrorText(new Error("network"))).toBe("Failed to delete port");
  });
});

const GATE_MESSAGE =
  "This device's driver implements the Layer 3 Switch contract, which has no configure " +
  "method, so a config apply cannot run. Config versions on this device store intent only.";

describe("configApplyErrorText (issue #1098)", () => {
  it("shows the driver gate's sentence and the driver's name for the structured 409", () => {
    const err = axiosLike(409, {
      error: "driver_cannot_configure",
      connection_type: "Layer 3 Switch",
      driver: "frr_l3",
      message: GATE_MESSAGE,
    });
    expect(driverCannotConfigureDetail(err)).not.toBeNull();
    expect(configApplyErrorText(err, "Apply request failed")).toBe(
      GATE_MESSAGE + " (driver: frr_l3)",
    );
  });

  it("builds a sentence from the connection type when the message is missing", () => {
    expect(
      configApplyErrorText(
        axiosLike(409, { error: "driver_cannot_configure", connection_type: "Layer 2 Switch" }),
        "Apply request failed",
      ),
    ).toBe(
      "This device's driver implements the Layer 2 Switch contract, which has no configure " +
        "method, so a config apply cannot run.",
    );
    expect(
      configApplyErrorText(axiosLike(409, { error: "driver_cannot_configure" }), "x"),
    ).toBe("This device's driver has no configure method, so a config apply cannot run.");
  });

  it("passes a plain-string detail through (403, 422, the fail-closed 503)", () => {
    const forbidden =
      "manage grant required on this device for an immediate apply " +
      "(a reservation owner can schedule the apply instead)";
    expect(configApplyErrorText(axiosLike(403, forbidden), "Apply request failed")).toBe(
      forbidden,
    );
    expect(
      configApplyErrorText(axiosLike(503, "reservations service unreachable"), "Schedule failed"),
    ).toBe("reservations service unreachable");
  });

  it("falls back for any other shape, never returning an object", () => {
    expect(configApplyErrorText(axiosLike(409, { error: "other" }), "Schedule failed")).toBe(
      "Schedule failed",
    );
    expect(
      configApplyErrorText(axiosLike(500, { error: "driver_cannot_configure" }), "Apply failed"),
    ).toBe("Apply failed");
    // A 422 list entry without a string msg is not readable text (issue #1314).
    expect(configApplyErrorText(axiosLike(422, [{ type: "bad" }]), "Schedule failed")).toBe(
      "Schedule failed",
    );
    expect(configApplyErrorText(new Error("network"), "Apply request failed")).toBe(
      "Apply request failed",
    );
  });
});

describe("configRestoreErrorText (issues #1098, #2153)", () => {
  const asAdmin: NameBlocker = (r) => refusedByReservationLabel(r, true);
  const asUser: NameBlocker = (r) => refusedByReservationLabel(r, false);
  const SENTENCE = "Device has active reservations; restore blocked";
  const id = (n: number) => `${n}${n}${n}${n}aaaa-0000-0000-0000-000000000000`;
  const res = (n: number, name: object = {}, status = "ACTIVE") => ({
    id: id(n),
    status,
    end_time: "2026-10-09T00:00:00Z",
    ...name,
  });
  const NAMED = [
    res(0, { purpose: "Core soak", owner_name: "alice" }),
    res(1, { purpose: null, owner_name: "bob" }, "PENDING"),
    res(2, { purpose: "Upgrade", owner_name: "" }),
  ];
  const I = (text: string) => `\u2068${text}\u2069`;

  it("names each blocking reservation by purpose and owner, either one alone, with its short id for an admin only", () => {
    const err = axiosLike(409, { message: SENTENCE, reservations: NAMED });
    expect(restoreBlockedDetail(err)).not.toBeNull();
    const text = (ref: (n: number) => string) =>
      `${SENTENCE}: ${I("Core soak")} (${I("alice")})${ref(0)}, ACTIVE; ` +
      `a reservation of ${I("bob")}${ref(1)}, PENDING; ${I("Upgrade")}${ref(2)}, ACTIVE`;
    expect(configRestoreErrorText(err, asUser)).toBe(text(() => ""));
    expect(configRestoreErrorText(err, asAdmin)).toBe(text((n) => ` ${id(n).slice(0, 8)}`));
  });

  it("lists an entry that holds only a status as another user's reservation, and skips one with nothing", () => {
    const reservations = [{ status: "ACTIVE" }, {}, { id: 7, status: "" }, { status: "PENDING" }];
    for (const nameOf of [asAdmin, asUser]) {
      expect(formatRestoreBlocked({ message: SENTENCE, reservations }, nameOf)).toBe(
        `${SENTENCE}: another user's reservation, ACTIVE; another user's reservation, PENDING`,
      );
    }
  });

  it("says only another user's reservation for one the reader may not see, and the short id to an admin", () => {
    const detail = { message: SENTENCE, reservations: [res(3), res(4, { purpose: " ", owner_name: " " })] };
    expect(formatRestoreBlocked(detail, asUser)).toBe(
      `${SENTENCE}: another user's reservation, ACTIVE; another user's reservation, ACTIVE`,
    );
    expect(formatRestoreBlocked(detail, asAdmin)).toBe(
      `${SENTENCE}: reservation 3333aaaa, ACTIVE; reservation 4444aaaa, ACTIVE`,
    );
  });

  it("shows at most three, then the count of the rest", () => {
    expect(
      formatRestoreBlocked({ message: SENTENCE, reservations: [...NAMED, res(3), res(4)] }, asUser),
    ).toMatch(/, ACTIVE; .*, PENDING; .*, ACTIVE and 2 more$/);
  });

  it("keeps the sentence when the message or the ids are missing, and never shows a wrong-typed name", () => {
    expect(formatRestoreBlocked({ reservations: [] }, asAdmin)).toBe(SENTENCE);
    expect(formatRestoreBlocked({ reservations: [{ id: "abcdef0123", status: null }] }, asAdmin)).toBe(
      `${SENTENCE}: reservation abcdef01`,
    );
    const odd = { id: "abcdef0123", status: "ACTIVE", purpose: { a: 1 }, owner_name: 7 };
    expect(formatRestoreBlocked({ reservations: [odd] }, asUser)).toBe(
      `${SENTENCE}: another user's reservation, ACTIVE`,
    );
  });

  it("shows the caller's sentence for a refusal with none of its own", () => {
    for (const message of [undefined, "", "  ", 7]) {
      expect(formatRestoreBlocked({ message, reservations: [{ status: "ACTIVE" }] }, asUser, "Not saved")).toBe(
        "Not saved: another user's reservation, ACTIVE",
      );
    }
  });

  it("passes a plain-string detail through (403, 422, the fail-closed 503)", () => {
    const unreachable = "reservations service unreachable while checking active reservations";
    expect(configRestoreErrorText(axiosLike(503, unreachable), asUser)).toBe(unreachable);
    expect(configRestoreErrorText(axiosLike(403, "manage permission required"), asUser)).toBe(
      "manage permission required",
    );
  });

  it("falls back for any other shape, never returning an object", () => {
    expect(configRestoreErrorText(axiosLike(409, { error: "x" }), asUser)).toBe("Restore failed");
    expect(configRestoreErrorText(axiosLike(503, { reservations: [] }), asUser)).toBe("Restore failed");
    expect(configRestoreErrorText(new Error("network"), asUser)).toBe("Restore failed");
  });
});

// Issue #1126: the config login's 429 from the attempt limit (OPS-CONFIG-22).
describe("loginRetryAfterSeconds and loginRetryAfterText", () => {
  function locked(headers: unknown, detail: unknown = LOGIN_LOCKED_FALLBACK, status = 429) {
    return { response: { status, headers, data: { detail } } };
  }

  it("reads a whole-second Retry-After from a plain header object, in any case", () => {
    expect(loginRetryAfterSeconds(locked({ "retry-after": "12" }))).toBe(12);
    expect(loginRetryAfterSeconds(locked({ "Retry-After": " 7 " }))).toBe(7);
    expect(loginRetryAfterText(locked({ "retry-after": "12" }))).toBe(
      "Too many failed login attempts; try again in 12 seconds",
    );
    expect(loginRetryAfterText(locked({ "retry-after": "1" }))).toBe(
      "Too many failed login attempts; try again in 1 second",
    );
  });

  it("reads Retry-After through an AxiosHeaders-style get()", () => {
    const headers = {
      get(name: string) {
        return name.toLowerCase() === "retry-after" ? "45" : undefined;
      },
    };
    expect(loginRetryAfterSeconds(locked(headers))).toBe(45);
  });

  it("falls back to the server's sentence when Retry-After is missing or unusable", () => {
    for (const headers of [
      {},
      undefined,
      { "retry-after": "" },
      { "retry-after": "0" },
      { "retry-after": "-3" },
      { "retry-after": "2.5" },
      { "retry-after": "Wed, 21 Oct 2026 07:28:00 GMT" },
    ]) {
      expect(loginRetryAfterSeconds(locked(headers))).toBeNull();
      expect(loginRetryAfterText(locked(headers))).toBe(LOGIN_LOCKED_FALLBACK);
    }
    expect(loginRetryAfterText(locked({}, "Slow down"))).toBe("Slow down");
  });

  it("writes the sentence itself when the 429 detail is not a string", () => {
    expect(loginRetryAfterText(locked({}, { msg: "x" }))).toBe(
      "Too many failed login attempts; try again later",
    );
  });

  it("answers null for anything that is not a 429", () => {
    for (const err of [
      locked({ "retry-after": "10" }, "Invalid password", 401),
      locked({ "retry-after": "10" }, "boom", 503),
      new Error("Network Error"),
      undefined,
    ]) {
      expect(loginRetryAfterSeconds(err)).toBeNull();
      expect(loginRetryAfterText(err)).toBeNull();
    }
  });
});


describe("profileSaveErrorText bounds and blanks (issue #1314)", () => {
  it("falls back for an empty or blank string detail", () => {
    expect(profileSaveErrorText(axiosLike(404, ""), "Save failed")).toBe("Save failed");
    expect(profileSaveErrorText(axiosLike(404, "  "), "Save failed")).toBe("Save failed");
  });

  it("bounds a long string detail", () => {
    const text = profileSaveErrorText(axiosLike(400, "z".repeat(5000)), "Save failed");
    expect(text).toHaveLength(STRING_DETAIL_MAX_LENGTH);
  });

  it("joins a 422 list with the shared item count and length bound", () => {
    const many = [
      { loc: ["body", "full_name"], msg: "a".repeat(400), type: "string_too_long" },
      { loc: ["body", "phone"], msg: "bad", type: "value_error" },
      { loc: ["body", "contact_email"], msg: "bad", type: "value_error" },
      { loc: ["body", "phone"], msg: "worse", type: "value_error" },
    ];
    const text = profileSaveErrorText(axiosLike(422, many), "Save failed");
    expect(text).toHaveLength(VALIDATION_DETAIL_MAX_LENGTH);
    expect(text.startsWith("Name: aaa")).toBe(true);
    expect(text.endsWith("...")).toBe(true);

    const four = many.map((e) => ({ ...e, msg: "bad" }));
    expect(profileSaveErrorText(axiosLike(422, four), "Save failed")).toBe(
      "Name: bad; Phone: bad; Contact email: bad (and 1 more)",
    );
  });
});

describe("profileSaveErrorText (issue #1252)", () => {
  it("shows a string detail as is", () => {
    expect(profileSaveErrorText(axiosLike(404, "User not found"), "Failed")).toBe(
      "User not found",
    );
  });

  it("labels each profile field of a 422 list and joins them", () => {
    const err = axiosLike(422, [
      { loc: ["body", "contact_email"], msg: "value is not a valid email address: bad" },
      { loc: ["body", "phone"], msg: "String should have at most 32 characters" },
    ]);
    expect(profileSaveErrorText(err, "Failed")).toBe(
      "Contact email: value is not a valid email address: bad; " +
        "Phone: String should have at most 32 characters",
    );
  });

  it("words the phone character rule instead of showing the regex", () => {
    const err = axiosLike(422, [
      {
        type: "string_pattern_mismatch",
        loc: ["body", "phone"],
        msg: "String should match pattern '^[0-9 +()-]*[0-9][0-9 +()-]*$'",
      },
      { type: "value_error", loc: ["body", "contact_email"], msg: "bad address" },
    ]);
    expect(profileSaveErrorText(err, "Failed")).toBe(
      "Phone may contain only digits, spaces, +, -, (, and ), with at least one digit; " +
        "Contact email: bad address",
    );
  });

  it("keeps the message of a phone 422 that is not the character rule", () => {
    const err = axiosLike(422, [
      { type: "string_too_long", loc: ["body", "phone"], msg: "String should have at most 32 characters" },
    ]);
    expect(profileSaveErrorText(err, "Failed")).toBe(
      "Phone: String should have at most 32 characters",
    );
  });

  it("labels the name field", () => {
    const err = axiosLike(422, [
      { loc: ["body", "full_name"], msg: "String should have at least 1 character" },
    ]);
    expect(profileSaveErrorText(err, "Failed")).toBe(
      "Name: String should have at least 1 character",
    );
  });

  it("falls back when a 422 entry names another field", () => {
    const err = axiosLike(422, [
      { loc: ["body", "phone"], msg: "bad" },
      { loc: ["body", "role"], msg: "Extra inputs are not permitted" },
    ]);
    expect(profileSaveErrorText(err, "Failed to save profile")).toBe("Failed to save profile");
  });

  it("falls back for an empty list, a missing detail, and a non-axios error", () => {
    expect(profileSaveErrorText(axiosLike(422, []), "F")).toBe("F");
    expect(profileSaveErrorText(axiosLike(500, undefined), "F")).toBe("F");
    expect(profileSaveErrorText(new Error("network"), "F")).toBe("F");
  });
});
