// The secrets service's shapes (services/secrets/app/schemas/secret.py).
// Metadata only: no shape here carries a value. The Secrets page
// (pages/admin/SecretsPage.tsx) and the hypervisor form's secret picker read
// SecretSummary; the page's create and edit dialogs send SecretCreate and
// SecretUpdate, whose `data` the dialog holds only in its own state.

/** `SecretType`: the five types a secret may have. */
export type SecretType = "api_key" | "ssh_key" | "password" | "token" | "generic";

export interface SecretSummary {
  id: string;
  name: string;
  type: string;
  description: string | null;
  // The service that manages the secret on a subscription's behalf (issue #1650),
  // or null for a credential an admin created. A managed secret is never offered
  // as a hypervisor credential, and the Secrets page does not list it.
  managed_by: string | null;
  key_version: number;
  created_by: string | null;
  updated_by: string | null;
  created_at: string;
  updated_at: string;
}

/** The body of POST /secrets (OPS-SECRET-1); the answer is a `SecretSummary`. */
export interface SecretCreate {
  name: string;
  type?: SecretType;
  description?: string | null;
  data: Record<string, string>;
}

/** The body of PUT /secrets/{id} (OPS-SECRET-11): each field is replaced only when given. */
export interface SecretUpdate {
  type?: SecretType | null;
  description?: string | null;
  data?: Record<string, string> | null;
}

/** The answer of POST /keys/rotate (OPS-SECRET-17). */
export interface SecretRotateResult {
  new_version: number;
  reencrypted: number;
}
