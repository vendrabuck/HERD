import { describe, expect, it } from "vitest";
import { versionOnScreenText } from "@/lib/versionOnScreen";

describe("versionOnScreenText (issues #2241 and #2242)", () => {
  it("names the version and both ways on", () => {
    expect(versionOnScreenText(3)).toBe("Not available while you view v3. Exit the preview first, or restore v3.");
  });
});
