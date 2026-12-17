import { describe, expect, it } from "vitest";
import {
  CONFIG_NO_REASON_TEXT,
  CONFIG_PROBLEM_MAX_LINES,
  commitConfigProblemText,
} from "@/lib/aiCommitConfigToast";
import type { DeviceConfigResult } from "@/types/ai.types";

// Issue #2066: the commit toast counted the failed configs and named none.
const I = (text: string) => `\u2068${text}\u2069`;

function result(
  role: string,
  status: DeviceConfigResult["status"],
  error?: string | null,
): DeviceConfigResult {
  return { role, device_id: `dev-${role}`, status, error };
}

describe("commitConfigProblemText", () => {
  it("is null when every device applied or had no config", () => {
    expect(commitConfigProblemText([])).toBeNull();
    expect(
      commitConfigProblemText([result("fw1", "success"), result("sw1", "skipped")]),
    ).toBeNull();
  });

  it("names each failed device by role with its reason, after the count, and leaves out the others", () => {
    expect(
      commitConfigProblemText([
        result("fw1", "failed", "Driver cannot configure this device"),
        result("sw1", "success"),
        result("rtr1", "failed", "request failed (ConnectError)"),
        result("lb1", "skipped"),
      ]),
    ).toBe(
      [
        "Topology created, but 2 device configs failed to apply:",
        `${I("fw1")}: ${I("Driver cannot configure this device")}`,
        `${I("rtr1")}: ${I("request failed (ConnectError)")}`,
      ].join("\n"),
    );
  });

  it("says one device config in the singular", () => {
    expect(commitConfigProblemText([result("fw1", "failed", "refused")])).toBe(
      `Topology created, but 1 device config failed to apply:\n${I("fw1")}: ${I("refused")}`,
    );
  });

  it.each([[undefined], [null], [""], ["   "]])(
    "gives a fixed reason when the error is %j",
    (error) => {
      expect(commitConfigProblemText([result("fw1", "failed", error)])).toBe(
        `Topology created, but 1 device config failed to apply:\n${I("fw1")}: ${I(CONFIG_NO_REASON_TEXT)}`,
      );
      expect(CONFIG_NO_REASON_TEXT).toBe("no reason given");
    },
  );

  it("lists at most five devices, then how many more", () => {
    expect(CONFIG_PROBLEM_MAX_LINES).toBe(5);
    const results = Array.from({ length: 7 }, (_, i) => result(`r${i}`, "failed", "x"));
    const lines = commitConfigProblemText(results)!.split("\n");
    expect(lines[0]).toBe("Topology created, but 7 device configs failed to apply:");
    expect(lines.slice(1, 6)).toEqual([0, 1, 2, 3, 4].map((i) => `${I(`r${i}`)}: ${I("x")}`));
    expect(lines[6]).toBe("and 2 more");
    expect(lines).toHaveLength(7);
    const exactlyFive = Array.from({ length: 5 }, (_, i) => result(`r${i}`, "failed", "x"));
    expect(commitConfigProblemText(exactlyFive)!.split("\n")).toHaveLength(6);
  });

  it("holds a role or a reason with a newline, a direction control, or markup inside its isolate", () => {
    const text = commitConfigProblemText([
      result("<b>fw</b>\n1\u202E", "failed", "bad\u2069 <i>x</i>"),
    ])!;
    const [, line] = text.split("\n", 2);
    // The newline inside the role does not start a new toast line, and no
    // stray pop isolate closes the role's isolate early.
    expect(line.startsWith("\u2068<b>fw</b>")).toBe(true);
    expect(text.split("\n")).toHaveLength(2);
    expect(line).toContain("<i>x</i>");
  });
});
