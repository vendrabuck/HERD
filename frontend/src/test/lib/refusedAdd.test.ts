import { beforeEach, describe, expect, it, vi } from "vitest";

const toastError = vi.hoisted(() => vi.fn());
vi.mock("react-hot-toast", () => ({ default: { error: toastError } }));

import { STRING_DETAIL_MAX_LENGTH } from "@/lib/errors";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { toastFailedAdd } from "@/lib/refusedAdd";
import { toastText } from "../toastText";

// Issue #2333: a refused add names what it refused by the name the list showed.

const ONE = "0a1b2c3d-0000-4000-8000-00000000000a";
const TWO = "0a1b2c3d-0000-4000-8000-00000000000b";
const UNLISTED = "0a1b2c3d-0000-4000-8000-00000000000c";
const OFFERED = [
  { id: ONE, label: "Switch 3" },
  { id: TWO, label: "Router 1" },
];

const refusal = (detail: unknown, status = 422) => ({ response: { status, data: { detail } } });
const FALLBACK = "Failed to add devices";
const LOST = "The devices may have been added.";

beforeEach(() => toastError.mockClear());

describe("toastFailedAdd", () => {
  it("writes each listed id as its name, and leaves an id the list does not hold", () => {
    toastFailedAdd(refusal(`Devices not found: ${ONE}, ${UNLISTED}, ${TWO.toUpperCase()}`), OFFERED, LOST, FALLBACK);
    expect(toastError.mock.calls).toEqual([
      [
        `Devices not found: \u2068Switch 3\u2069, ${UNLISTED}, \u2068Router 1\u2069`,
        { className: BREAK_ANYWHERE_CLASS },
      ],
    ]);
  });

  it("keeps the rest of the sentence, the count of the ids it does not list included", () => {
    toastFailedAdd(refusal(`Users not found: ${ONE}, ${TWO} and 3 more`, 404), OFFERED, LOST, FALLBACK);
    expect(toastError.mock.calls[0][0]).toBe(
      "Users not found: \u2068Switch 3\u2069, \u2068Router 1\u2069 and 3 more",
    );
  });

  it("puts a name in as it is: an id, a replacement pattern, or an open isolate in it changes nothing else", () => {
    const offered = [
      { id: ONE, label: `$& ${TWO}` },
      { id: TWO, label: "<b>x</b>\u2067" },
    ];
    toastFailedAdd(refusal(`Devices not found: ${ONE}, ${TWO}`), offered, LOST, FALLBACK);
    expect(toastError.mock.calls[0][0]).toBe(
      `Devices not found: \u2068$& ${TWO}\u2069, \u2068<b>x</b>\u2067\u2069\u2069`,
    );
  });

  it("names every id of a sentence whose ids alone pass the length bound", () => {
    const many = Array.from({ length: 40 }, (_, i) => ({
      id: `0a1b2c3d-0000-4000-8000-${String(i).padStart(12, "0")}`,
      label: `d${i}`,
    }));
    const sentence = `Devices not found: ${many.map((d) => d.id).join(", ")}`;
    expect(sentence.length).toBeGreaterThan(STRING_DETAIL_MAX_LENGTH);
    toastFailedAdd(refusal(sentence), many, LOST, FALLBACK);
    expect(toastError.mock.calls[0][0]).toBe(
      `Devices not found: ${many.map((d) => `\u2068${d.label}\u2069`).join(", ")}`,
    );
  });

  it.each([
    ["a refusal with no id", refusal("Admin access required", 403), "Admin access required"],
    ["a refusal with only an id the list does not hold", refusal(`Devices not found: ${UNLISTED}`), `Devices not found: ${UNLISTED}`],
    [
      "a validation list",
      refusal([{ loc: ["body", "device_ids"], msg: "too long", type: "too_long" }]),
      "device_ids: too long",
    ],
    ["a refusal with no text", refusal(null, 404), FALLBACK],
  ])("%s shows its own words", (_name, err, text) => {
    toastFailedAdd(err, OFFERED, LOST, FALLBACK);
    expect(toastError.mock.calls).toEqual([[text, { className: BREAK_ANYWHERE_CLASS }]]);
  });

  it.each([
    ["no answer", new Error("Network Error")],
    ["a 500", refusal("Internal Server Error", 500)],
    ["a gateway's 502", { response: { status: 502, data: "Bad Gateway" } }],
    ["a gateway's 503", { response: { status: 503, data: "no available server" } }],
  ])("%s says that the items may have been added, until dismissed (issue #2489)", (_name, err) => {
    toastFailedAdd(err, OFFERED, LOST, FALLBACK);
    expect(toastError.mock.calls.map(([message, options]) => [toastText(message), options.duration])).toEqual([
      [LOST, Infinity],
    ]);
  });
});
