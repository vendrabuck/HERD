import type { ApiToken, ApiTokenRole } from "@/types/apiToken.types";

/**
 * The API Tokens page's rules (IAM-APITOK-12, IAM-APITOK-14), the client side
 * of the auth service's own: `_ROLE_RANK` and `_role_exceeds` in
 * `services/auth/app/services/api_token_service.py`, applied by
 * `create_token` in `services/auth/app/routers/tokens.py`. The form offers
 * exactly what the server would accept, never less and never more: a
 * principal who outranks the caller (IAM-APITOK-2) and a role above the
 * caller's or the principal's (IAM-APITOK-2, IAM-APITOK-3) are not offered.
 * The server stays the judge; a refusal still reaches the page.
 */

/** Lowest rank first, as the auth service ranks them. */
export const API_TOKEN_ROLES: readonly ApiTokenRole[] = ["user", "admin", "superadmin"];

const ROLE_RANK: Record<ApiTokenRole, number> = { user: 0, admin: 1, superadmin: 2 };

/** The rank of a role, or null for anything that is not one of the three. */
export function roleRank(role: string | null | undefined): number | null {
  return typeof role === "string" && Object.prototype.hasOwnProperty.call(ROLE_RANK, role)
    ? ROLE_RANK[role as ApiTokenRole]
    : null;
}

/**
 * True when a caller holding `callerRole` may mint a token for a principal
 * holding `principalRole`: the principal's rank is at most the caller's, an
 * equal rank included (IAM-APITOK-2). An unknown role on either side is false.
 */
export function canMintForPrincipal(
  callerRole: string | null | undefined,
  principalRole: string | null | undefined,
): boolean {
  const caller = roleRank(callerRole);
  const principal = roleRank(principalRole);
  return caller !== null && principal !== null && principal <= caller;
}

/**
 * The roles a token may carry when `callerRole` mints it for a principal
 * holding `principalRole`, lowest first: every role whose rank is at most the
 * caller's (IAM-APITOK-2) and at most the principal's (IAM-APITOK-3). Empty
 * when either role is unknown or the principal outranks the caller.
 */
export function mintableRoles(
  callerRole: string | null | undefined,
  principalRole: string | null | undefined,
): ApiTokenRole[] {
  if (!canMintForPrincipal(callerRole, principalRole)) return [];
  const ceiling = roleRank(principalRole) as number;
  return API_TOKEN_ROLES.filter((role) => ROLE_RANK[role] <= ceiling);
}

export type ApiTokenStatus = "active" | "expired" | "revoked";

/**
 * The token's own state at `now`, by the token checks of the exchange
 * (IAM-APITOK-8): `revoked` when `is_active` is false (revocation is
 * terminal, so it wins over an expiry), else `expired` when `expires_at` is
 * at or before `now`, else `active`. An `expires_at` that does not parse
 * reads as `active`: the row still shows its raw value, and only the server
 * decides. It does not look at the principal: the exchange also refuses an
 * `active` token whose principal account is missing or inactive; the page
 * marks the principal cell when the account list shows the account inactive
 * (IAM-APITOK-12).
 */
export function apiTokenStatus(
  token: Pick<ApiToken, "is_active" | "expires_at">,
  now: Date,
): ApiTokenStatus {
  if (!token.is_active) return "revoked";
  if (token.expires_at !== null) {
    const expires = Date.parse(token.expires_at);
    if (!Number.isNaN(expires) && expires <= now.getTime()) return "expired";
  }
  return "active";
}

/** What the expiry field holds: nothing (no expiry), one instant, or an unusable value. */
export type ExpiryChoice = { kind: "never" } | { kind: "at"; iso: string } | { kind: "invalid" };

/**
 * The expiry a `datetime-local` value names, read in the browser's time zone
 * with the conversion the device page's schedule uses
 * (`new Date(local).toISOString()`). An empty value is no expiry, unless
 * `badInput` is true: a browser reports a half-typed date as an empty value
 * with `validity.badInput` set, and reading that as "never expires" would mint
 * a token that outlives what the admin typed. A value that does not parse is
 * unusable too. An instant already past is sent like any other: the server
 * refuses it by its own clock (IAM-APITOK-5), which the browser's clock may not
 * match, so a check here could refuse an expiry the server accepts.
 */
export function expiryChoice(value: string, badInput: boolean): ExpiryChoice {
  if (badInput) return { kind: "invalid" };
  if (value === "") return { kind: "never" };
  const instant = new Date(value);
  if (Number.isNaN(instant.getTime())) return { kind: "invalid" };
  return { kind: "at", iso: instant.toISOString() };
}
