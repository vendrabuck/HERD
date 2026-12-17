import { AxiosError, AxiosHeaders } from "axios";
import { describe, expect, it } from "vitest";
import { forkLoadFailure } from "@/lib/forkLoad";

function httpError(status: number): AxiosError {
  return new AxiosError("x", "ERR", undefined, undefined, {
    status,
    statusText: "",
    data: {},
    headers: {},
    config: { headers: new AxiosHeaders() },
  });
}

// Issue #2067: only a 404 on a reservation read as not ACTIVE means "no as-built record".
describe("forkLoadFailure", () => {
  it.each(["CANCELLED", "FAILED", "COMPLETED", "PENDING", "PENDING_PROVISION"] as const)(
    "is no-as-built for a 404 on a %s reservation",
    (status) => {
      expect(forkLoadFailure(httpError(404), { status }, false)).toBe("no-as-built");
    },
  );

  it("is failed for a 404 on an ACTIVE reservation", () => {
    expect(forkLoadFailure(httpError(404), { status: "ACTIVE" }, false)).toBe("failed");
  });

  it("waits on a 404 while the reservation read is out, and is failed once it failed", () => {
    expect(forkLoadFailure(httpError(404), null, true)).toBe("waiting");
    expect(forkLoadFailure(httpError(404), null, false)).toBe("failed");
  });

  it.each([[httpError(503)], [httpError(500)], [httpError(403)], [new Error("network")], [null]])(
    "is failed for any other failure (%#)",
    (err) => {
      expect(forkLoadFailure(err, { status: "CANCELLED" }, false)).toBe("failed");
      expect(forkLoadFailure(err, null, true)).toBe("failed");
    },
  );
});
