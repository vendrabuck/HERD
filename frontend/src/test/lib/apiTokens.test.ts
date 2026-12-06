import { describe, it, expect } from "vitest";
import {
  API_TOKEN_ROLES,
  apiTokenStatus,
  canMintForPrincipal,
  expiryChoice,
  mintableRoles,
  roleRank,
} from "@/lib/apiTokens";

// The auth service's rule, written out independently of the module under
// test: services/auth/app/services/api_token_service.py ranks user 0, admin 1,
// superadmin 2, and create_token refuses a principal or a role whose rank is
// above the caller's (IAM-APITOK-2); create_api_token refuses a role above the
// principal's (IAM-APITOK-3). Equal ranks are allowed.
const SERVER_RANK: Record<string, number> = { user: 0, admin: 1, superadmin: 2 };
const ROLES = ["user", "admin", "superadmin"] as const;
const UNKNOWN = [undefined, null, "", "Admin", "root", "toString", "__proto__"];

function serverAccepts(caller: string, principal: string, role: string): boolean {
  return SERVER_RANK[principal] <= SERVER_RANK[caller] && SERVER_RANK[role] <= SERVER_RANK[caller]
    && SERVER_RANK[role] <= SERVER_RANK[principal];
}

describe("role ranks (IAM-APITOK-14)", () => {
  it("ranks the three roles lowest first and nothing else", () => {
    expect(API_TOKEN_ROLES).toEqual(["user", "admin", "superadmin"]);
    for (const role of ROLES) expect(roleRank(role)).toBe(SERVER_RANK[role]);
    for (const role of UNKNOWN) expect(roleRank(role)).toBeNull();
  });
});

describe("canMintForPrincipal and mintableRoles mirror the server over every role triple", () => {
  // The whole space: 3 callers x 3 principals x 3 roles. The form offers a
  // (principal, role) pair exactly when the server would answer 201.
  const triples = ROLES.flatMap((caller) =>
    ROLES.flatMap((principal) => ROLES.map((role) => [caller, principal, role] as const)),
  );

  it("offers a principal and role pair exactly when the server would accept it, over all 27 triples", () => {
    const mismatches = triples.filter(([caller, principal, role]) => {
      const offered =
        canMintForPrincipal(caller, principal) && mintableRoles(caller, principal).includes(role);
      return offered !== serverAccepts(caller, principal, role);
    });
    expect(triples).toHaveLength(27);
    expect(mismatches).toEqual([]);
  });

  it("lists the allowed roles lowest first", () => {
    expect(mintableRoles("superadmin", "superadmin")).toEqual(["user", "admin", "superadmin"]);
    expect(mintableRoles("superadmin", "admin")).toEqual(["user", "admin"]);
    expect(mintableRoles("admin", "admin")).toEqual(["user", "admin"]);
    expect(mintableRoles("admin", "user")).toEqual(["user"]);
  });

  it("offers nothing for a principal above the caller", () => {
    expect(canMintForPrincipal("admin", "superadmin")).toBe(false);
    expect(mintableRoles("admin", "superadmin")).toEqual([]);
    expect(canMintForPrincipal("user", "admin")).toBe(false);
  });

  it("fails closed on an unknown caller or principal role", () => {
    for (const unknown of UNKNOWN) {
      for (const role of ROLES) {
        expect(canMintForPrincipal(unknown, role)).toBe(false);
        expect(canMintForPrincipal(role, unknown)).toBe(false);
        expect(mintableRoles(unknown, role)).toEqual([]);
        expect(mintableRoles(role, unknown)).toEqual([]);
      }
    }
  });
});

describe("apiTokenStatus (IAM-APITOK-12)", () => {
  const now = new Date("2030-06-01T12:00:00Z");

  it("is active with no expiry, or an expiry after now", () => {
    expect(apiTokenStatus({ is_active: true, expires_at: null }, now)).toBe("active");
    expect(apiTokenStatus({ is_active: true, expires_at: "2030-06-01T12:00:00.001Z" }, now)).toBe(
      "active",
    );
  });

  it("is expired exactly at now and before it, as the exchange judges (expires_at <= now)", () => {
    expect(apiTokenStatus({ is_active: true, expires_at: "2030-06-01T12:00:00Z" }, now)).toBe(
      "expired",
    );
    expect(apiTokenStatus({ is_active: true, expires_at: "2030-06-01T11:59:59.999Z" }, now)).toBe(
      "expired",
    );
  });

  it("compares instants, not strings, across offsets", () => {
    // 13:00 at +02:00 is 11:00 UTC: an hour before now.
    expect(apiTokenStatus({ is_active: true, expires_at: "2030-06-01T13:00:00+02:00" }, now)).toBe(
      "expired",
    );
    // 08:30 at -04:00 is 12:30 UTC: after now.
    expect(apiTokenStatus({ is_active: true, expires_at: "2030-06-01T08:30:00-04:00" }, now)).toBe(
      "active",
    );
  });

  it("is revoked whenever is_active is false, expired or not", () => {
    expect(apiTokenStatus({ is_active: false, expires_at: null }, now)).toBe("revoked");
    expect(apiTokenStatus({ is_active: false, expires_at: "2000-01-01T00:00:00Z" }, now)).toBe(
      "revoked",
    );
    expect(apiTokenStatus({ is_active: false, expires_at: "2999-01-01T00:00:00Z" }, now)).toBe(
      "revoked",
    );
  });

  it("reads an expiry that does not parse as active, leaving the judgment to the server", () => {
    expect(apiTokenStatus({ is_active: true, expires_at: "not a date" }, now)).toBe("active");
  });
});

describe("expiryChoice", () => {
  it("is never for an empty, well-formed field", () => {
    expect(expiryChoice("", false)).toEqual({ kind: "never" });
  });

  it("is invalid for a half-typed field the browser reports as empty with badInput", () => {
    expect(expiryChoice("", true)).toEqual({ kind: "invalid" });
  });

  it("sends an instant already past: only the server's clock judges it (IAM-APITOK-5)", () => {
    // The browser's clock is not the server's, so any check here could refuse an
    // expiry the server accepts; the server refuses a past one and the page shows it.
    const choice = expiryChoice("2000-01-01T00:00", false);
    expect(choice).toEqual({ kind: "at", iso: new Date(2000, 0, 1, 0, 0).toISOString() });
  });

  it("is invalid for a value that does not parse", () => {
    expect(expiryChoice("2030-13-45T99:99", false)).toEqual({ kind: "invalid" });
  });

  it("converts a local value to the instant it names in the browser's zone", () => {
    const choice = expiryChoice("2030-06-01T09:30", false);
    expect(choice.kind).toBe("at");
    const iso = (choice as { kind: "at"; iso: string }).iso;
    expect(iso).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/);
    // Read back in local time, the instant is the wall-clock value typed.
    const back = new Date(iso);
    expect([back.getFullYear(), back.getMonth(), back.getDate(), back.getHours(), back.getMinutes()]).toEqual([
      2030, 5, 1, 9, 30,
    ]);
  });
});
