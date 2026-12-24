import { tokenSubject, useAuthStore } from "@/stores/authStore";

/**
 * A request, its retry, and its answer belong to the account they were sent
 * for (IAM-UI-2, IAM-UI-19). The API client applies that rule to every request it sends;
 * the helpers here are its parts, for the client and for the few waits that do
 * not end with a request of the client's: a wait with its own time limit, a
 * read through the query cache (which cancels it when the account changes),
 * and a write held back for later.
 */

/** True when both access tokens are one account's: the same token, or one readable `sub`. */
export function sameAccount(a: string | null, b: string | null): boolean {
  if (a === b) return true;
  if (a === null || b === null) return false;
  const subject = tokenSubject(a);
  return subject !== null && subject === tokenSubject(b);
}

/**
 * Whether this tab's state now is that of the account whose access token was
 * `accessToken`; null stands for nobody signed in. New tokens of the same
 * account leave it true.
 */
export function isSignedInAs(accessToken: string | null): boolean {
  return sameAccount(useAuthStore.getState().accessToken, accessToken);
}

/**
 * What a dropped request answers: a promise that never settles, so nothing that
 * waited for it runs: no success, no failure, no message, and no next step.
 */
export function dropped(): Promise<never> {
  return new Promise<never>(() => {});
}

/**
 * Runs `work` and passes its outcome on, a failure too, only while the account
 * signed in at the call still is; otherwise the outcome is `dropped`.
 */
export async function forTheAccountSignedIn<T>(work: () => Promise<T>): Promise<T> {
  const startedAs = useAuthStore.getState().accessToken;
  try {
    const result = await work();
    return isSignedInAs(startedAs) ? result : dropped();
  } catch (error) {
    if (isSignedInAs(startedAs)) throw error;
    return dropped();
  }
}
