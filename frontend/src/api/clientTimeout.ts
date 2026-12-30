import { CanceledError } from "axios";
import { forTheAccountSignedIn } from "@/lib/signedInAccount";

/**
 * Run `send` for at most `ms`, or until `outer` fires when one is given (a query's own
 * signal, so a superseded request is aborted too). The signal `send` is given fires then,
 * and the call rejects at once with the CanceledError an aborted axios request rejects
 * with, which carries no response. It does so also while `send` waits on something the
 * signal does not reach: the token refresh after a 401, the lock on that refresh, or
 * requests sent earlier (issue #2467). A refresh that ends later finds the request's
 * signal aborted, so the request is not sent again.
 */
export async function withClientTimeout<T>(
  ms: number,
  send: (signal: AbortSignal) => Promise<T>,
  outer?: AbortSignal,
): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), ms);
  const forward = () => controller.abort();
  if (outer?.aborted) controller.abort();
  else outer?.addEventListener("abort", forward, { once: true });
  try {
    return await Promise.race([send(controller.signal), rejectOnAbort(controller.signal)]);
  } finally {
    clearTimeout(timer);
    outer?.removeEventListener("abort", forward);
  }
}

/**
 * Rejects once `signal` fires, and only while the account signed in at the call still is
 * (IAM-UI-19): the bound is no request of the client's, which applies that rule itself.
 */
export function rejectOnAbort(signal: AbortSignal): Promise<never> {
  return forTheAccountSignedIn(
    () =>
      new Promise<never>((_, reject) => {
        const fail = () => reject(new CanceledError());
        if (signal.aborted) fail();
        else signal.addEventListener("abort", fail, { once: true });
      }),
  );
}
