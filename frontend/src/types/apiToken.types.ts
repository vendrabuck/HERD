// The auth service's API token shapes (`services/auth/app/schemas/api_token.py`).

/** The roles a token can carry, the same three an account can hold. */
export type ApiTokenRole = "user" | "admin" | "superadmin";

/** One row of GET /auth/tokens: metadata only, never the token or its hash. */
export interface ApiToken {
  id: string;
  name: string;
  principal_id: string;
  role: ApiTokenRole;
  is_active: boolean;
  expires_at: string | null;
  last_used_at: string | null;
  created_at: string;
}

/** Body of POST /auth/tokens. An omitted `expires_at` mints a token that never expires. */
export interface ApiTokenCreate {
  name: string;
  principal_id: string;
  role: ApiTokenRole;
  expires_at?: string | null;
}

/**
 * The answer of POST /auth/tokens. `token` is the raw token, returned this once
 * and never again (IAM-APITOK-4): it is held only by the dialog that shows it
 * (`components/admin/CreateApiTokenDialog.tsx`, IAM-APITOK-13), never in a
 * query cache, a store, storage, a URL, a toast, or a log.
 */
export interface ApiTokenCreated {
  id: string;
  name: string;
  principal_id: string;
  role: ApiTokenRole;
  expires_at: string | null;
  token: string;
}
