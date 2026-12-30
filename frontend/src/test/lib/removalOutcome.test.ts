import { describe, expect, it } from "vitest";
import { REFUSES_WITH_4XX_ONLY, REFUSES_WITH_4XX_OR_503 } from "@/lib/removalOutcome";

// The two removal outcome rules (issue #1782), at the edges of each band: a
// rule answers true when the failure may have taken effect, false when the
// route's answer says nothing changed.
const failure = (status: number) => ({ response: { status, data: { detail: "why" } } });

describe("the removal outcome rules", () => {
  it.each([
    [399, true, true],
    [400, false, false],
    [404, false, false],
    [499, false, false],
    [500, true, true],
    [502, true, true],
    [503, false, true],
    [504, true, true],
  ])("a %i answer: REFUSES_WITH_4XX_OR_503 says %s, REFUSES_WITH_4XX_ONLY says %s", (status, shared, only) => {
    expect(REFUSES_WITH_4XX_OR_503(failure(status))).toBe(shared);
    expect(REFUSES_WITH_4XX_ONLY(failure(status))).toBe(only);
  });

  it.each([
    ["no answer at all", new Error("Network Error")],
    ["a response with no status", { response: {} }],
    ["a status that is not a whole number", { response: { status: "503" } }],
  ])("%s may have taken effect under both rules", (_case, err) => {
    expect(REFUSES_WITH_4XX_OR_503(err)).toBe(true);
    expect(REFUSES_WITH_4XX_ONLY(err)).toBe(true);
  });
});
