import { AxiosError, type AxiosResponse } from "axios";
import { describe, expect, it } from "vitest";
import { forkSaveRefusal, type ForkSaveRefusalKind } from "@/lib/forkSaveRefusal";

// THE judgment of a refused fork save, one row per kind and per answer that two kinds
// could claim. What the page does with each kind is in TopologyEditorCommitTable.test.tsx.

const answered = (status: number, detail?: unknown) =>
  new AxiosError("x", "ERR", undefined, undefined, { status, data: { detail } } as AxiosResponse);

const conflicts = [{ reservation_id: "r", device_id: "a", port: "eth1" }];
const route = { node_id: "n", device_id: "a", index: 0, reason: "l3_bad_destination", detail: null };
const line = { device_a_id: "a", port_a: "1", device_b_id: "b", port_b: null };
const newer = {
  error: "fork_version_changed",
  message: "A newer version was committed",
  current_version: 3,
  current_version_id: "v-3",
  released_lines: [line],
  released_routes: [{ device_id: "a", destination: "10.0.0.0/24" }],
};

describe("forkSaveRefusal", () => {
  it.each<[string, number, Record<string, unknown>, ForkSaveRefusalKind]>([
    ["a newer version", 409, newer, "newer version"],
    ["a newer version of which nothing is released", 409, { ...newer, released_lines: [], released_routes: [] }, "newer version"],
    ["a port claim", 409, { message: "m", conflicts }, "port claimed"],
    ["a port claim that names devices too", 409, { error: "fork_device_not_member", device_ids: ["a"], conflicts }, "port claimed"],
    ["devices not booked", 409, { error: "fork_device_not_member", device_ids: ["a"] }, "device not booked"],
    ["routes that cannot work", 409, { error: "l3_intent_invalid", invalid_routes: [route] }, "routes refused"],
    ["routes that cannot be read", 422, { error: "l3_intent_malformed", node_id: "n", message: "m" }, "routes unreadable"],
    ["routes that were not checked", 503, { error: "l3_config_unavailable" }, "routes unchecked"],
  ])("%s answers its own body", (_name, status, detail, kind) => {
    expect(forkSaveRefusal(answered(status, detail))).toEqual({ kind, detail });
  });

  it.each<[string, unknown]>([
    ["no answer", new AxiosError("Network Error", "ERR_NETWORK")],
    ["a 500", answered(500, "Internal error")],
    ["a 503 in words", answered(503, "Cabling unreachable")],
    ["a 504 that names routes not checked", answered(504, { error: "l3_config_unavailable" })],
  ])("%s may be stored", (_name, err) => {
    expect(forkSaveRefusal(err)).toEqual({ kind: "may be stored", detail: true });
  });

  // The dialog reads each of these fields, so one of another shape is told in words.
  it.each([
    { current_version: "3" },
    { current_version: 2.5 },
    { current_version_id: undefined },
    { released_lines: undefined },
    { released_lines: [{ ...line, device_a_id: null }] },
    { released_lines: [{ ...line, port_a: undefined }] },
    { released_routes: undefined },
    { released_routes: [{ device_id: "a" }] },
  ])("a newer version that is not in shape is told by its message: %j", (wrong) => {
    expect(forkSaveRefusal(answered(409, { ...newer, ...wrong }))).toEqual({
      kind: "refused",
      detail: newer.message,
    });
  });

  it.each<[string, unknown, string]>([
    ["a string", answered(409, "Fork is not ACTIVE"), "Fork is not ACTIVE"],
    ["a 503 that stored nothing", answered(503, { error: "fork_save_too_late", message: "Nothing was stored" }), "Nothing was stored"],
    ["a claim that is not in shape", answered(409, { message: "Ports are claimed", conflicts: [{}] }), "Ports are claimed"],
    ["the right body under another status", answered(400, { error: "fork_device_not_member", device_ids: ["a"] }), "Failed to save the reservation fork"],
    ["no detail", answered(404), "Failed to save the reservation fork"],
  ])("any other refusal is told in a sentence: %s", (_name, err, detail) => {
    expect(forkSaveRefusal(err)).toEqual({ kind: "refused", detail });
  });
});
