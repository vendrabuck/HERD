import axios, { CanceledError, type AxiosError, type InternalAxiosRequestConfig } from "axios";
import { readStoredTokens, useAuthStore, type StoredTokens } from "@/stores/authStore";
import { dropped, forTheAccountSignedIn, isSignedInAs, sameAccount } from "@/lib/signedInAccount";
import { rejectUnreadableAnswer } from "./answerGuard";
import { sendBodiesAsBuilt } from "./sendAsBuilt";

interface AccountRequest extends InternalAxiosRequestConfig {
  _retry?: boolean;
  /**
   * The access token the request was first sent with, which names the account
   * it belongs to; null when nobody was signed in. A retry keeps it.
   */
  _sentAs?: string | null;
}

const apiClient = axios.create({
  baseURL: "/api",
  headers: { "Content-Type": "application/json" },
});

// Every body is sent exactly as the caller built it, keys named `__proto__`,
// `constructor`, and `prototype` included (`sendAsBuilt.ts`).
sendBodiesAsBuilt(apiClient);

// Attach the access token of the account signed in at the call, and keep it as
// the request's account. Synchronous, so the token is read in the call itself
// and not in a later microtask. A retry already carries the token
// `freshTokenOfSameAccount` gave it and is left as it is.
apiClient.interceptors.request.use(
  (config) => {
    const request = config as AccountRequest;
    if (request._sentAs !== undefined) return request;
    const token = useAuthStore.getState().accessToken;
    request._sentAs = token;
    if (token) {
      request.headers.Authorization = `Bearer ${token}`;
    }
    return request;
  },
  undefined,
  { synchronous: true },
);

/**
 * Silent refresh across tabs (issue #1316). Auth rotates the refresh token on
 * every use and refuses a used one with no grace window (IAM-SESSION-2), and
 * every tab of the profile shares one stored pair, so:
 *
 * 1. The decision to refresh is made on the tokens storage holds NOW, never on
 *    this tab's memory: when storage already holds an access token other than
 *    the one that got the 401, another tab (or an earlier refresh) has moved
 *    on, and the request is retried with it, with no refresh call. A token of
 *    ANOTHER account is never used for the request, whether it was stored by
 *    another tab (the store then signs this tab out, `syncFromStorage`), is
 *    held by this tab by now, or came with the refresh
 *    (`freshTokenOfSameAccount`).
 * 2. Refresh is single-flight per tab (one promise every 401 of the tab
 *    awaits) and, where `navigator.locks` exists, across tabs (an exclusive
 *    Web Lock, REFRESH_LOCK_NAME). Logout takes the same lock. A tab waits for
 *    the lock at most LOCK_WAIT_TIMEOUT_MS, then goes on without it, so a
 *    frozen or hung holder cannot block the others forever. Without Web Locks
 *    (a page that is not a secure context) there is no cross-tab exclusion.
 * 3. A refresh 401 clears the shared tokens only when storage still holds the
 *    refused refresh token (or none) after REFUSAL_GRACE_MS; when storage has
 *    moved on, this tab adopts what is stored.
 * 4. A refreshed pair is written only when storage still holds the refresh
 *    token that was sent (compare and set). Otherwise another tab logged out
 *    or logged in meanwhile: that tab wins, and the new pair is revoked.
 * 5. Only a 401 from the refresh route is a refusal. A network error, a
 *    timeout, or any other status rejects the waiting requests and keeps the
 *    tokens, so an auth outage does not sign every tab out.
 */
export const REFRESH_LOCK_NAME = "herd-auth-refresh";

/**
 * A refresh refused while storage still holds the refused token polls storage
 * this long for another tab's write before it concludes the session ended,
 * with or without Web Locks: a lock grant and the propagation of another
 * tab's storage write are not ordered across processes, so the lock holder
 * can still read the old token. A genuinely revoked session therefore signs
 * out up to this much later. The race that remains: another tab's new pair
 * reaching this tab's view of storage later than this. This tab then clears
 * storage, which signs out every tab, and that tab's compare and set (rule 4)
 * finds storage empty, so it revokes its new pair instead of writing it.
 */
export const REFUSAL_GRACE_MS = 2000;
const REFUSAL_POLL_MS = 50;

/** A refresh that never answers would hold the cross-tab lock; give up after this. */
export const REFRESH_TIMEOUT_MS = 15000;

/** How long a tab waits for the refresh lock before it goes on without it. */
export const LOCK_WAIT_TIMEOUT_MS = REFRESH_TIMEOUT_MS + 5000;

/** The client-side limit on `POST /api/auth/login` (issue #1333). */
export const LOGIN_TIMEOUT_MS = 15000;

/**
 * Run `send` with an AbortSignal that fires after `ms`, or as soon as `outer`
 * fires when one is given (a query's own signal, so a superseded request is
 * aborted too). axios rejects an aborted request at once with a CanceledError
 * that carries no response.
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
    return await send(controller.signal);
  } finally {
    clearTimeout(timer);
    outer?.removeEventListener("abort", forward);
  }
}

/**
 * A promise that rejects, with the CanceledError an aborted axios request rejects
 * with, once `signal` fires. Raced with work under `withClientTimeout` that the
 * signal does not reach (a wait on the token refresh after a 401, a wait on
 * requests sent earlier), so that wait ends at the bound too. The bound passes
 * its failure on only while the account signed in at the call still is (IAM-UI-19).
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

function webLocks(): LockManager | null {
  try {
    const locks = typeof navigator === "undefined" ? undefined : navigator.locks;
    return locks && typeof locks.request === "function" ? locks : null;
  } catch {
    return null;
  }
}

/**
 * Run `work` holding the cross-tab refresh lock when Web Locks exist. When the
 * lock is not granted within LOCK_WAIT_TIMEOUT_MS (or the lock manager
 * refuses), `work` runs without it.
 */
async function underRefreshLock<T>(work: () => Promise<T>): Promise<T> {
  const locks = webLocks();
  if (!locks) return work();
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), LOCK_WAIT_TIMEOUT_MS);
  let granted = false;
  try {
    return await locks
      .request(REFRESH_LOCK_NAME, { signal: controller.signal }, () => {
        granted = true;
        clearTimeout(timer);
        return work();
      })
      .then((value) => value);
  } catch (error) {
    if (!granted) return work();
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

/** Storage now, or this tab's memory when storage cannot be used. */
function currentTokens(): StoredTokens {
  const stored = readStoredTokens();
  if (stored) return stored;
  const { accessToken, refreshToken } = useAuthStore.getState();
  return { accessToken, refreshToken };
}

/**
 * Take what storage holds as this tab's state and return the access token to
 * retry with. When the store did not adopt it (another account's token: the
 * tab was signed out instead), the request fails with `failure`.
 */
function adoptStored(stored: StoredTokens, failure: unknown): string {
  useAuthStore.getState().syncFromStorage();
  const adopted = useAuthStore.getState().accessToken;
  if (stored.accessToken && adopted === stored.accessToken) return adopted;
  throw failure;
}

function revokeQuietly(refreshToken: string): void {
  axios.post("/api/auth/logout", { refresh_token: refreshToken }).catch(() => {});
}

async function waitForRefreshTokenChange(refused: string): Promise<StoredTokens | null> {
  const deadline = Date.now() + REFUSAL_GRACE_MS;
  let stored = readStoredTokens();
  while (stored && stored.refreshToken === refused && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, REFUSAL_POLL_MS));
    stored = readStoredTokens();
  }
  return stored;
}

async function onRefreshRefused(refused: string, refusal: unknown): Promise<string> {
  const held = (await waitForRefreshTokenChange(refused)) ?? currentTokens();
  if (!held.refreshToken || held.refreshToken === refused) {
    // The refused token is still the one held (or none is): the session really
    // ended, in every tab.
    useAuthStore.getState().clearAuth();
    throw refusal;
  }
  // Storage moved on (another tab refreshed or logged in): adopt it.
  return adoptStored(held, refusal);
}

function commitRefreshed(sent: string, accessToken: string, refreshToken: string): string {
  const held = currentTokens();
  if (held.refreshToken === sent) {
    useAuthStore.getState().setTokens(accessToken, refreshToken);
    return accessToken;
  }
  // The tokens changed while the refresh was in flight: another tab logged out
  // (logout wins, so the new pair must not resurrect the session) or logged
  // in. Either way this pair is unused; revoke it and follow storage.
  revokeQuietly(refreshToken);
  return adoptStored(held, new Error("Signed out in another tab"));
}

async function refreshOnce(failedAccess: string | null, original: unknown): Promise<string> {
  const tokens = currentTokens();
  if (tokens.accessToken && tokens.accessToken !== failedAccess) {
    return adoptStored(tokens, original);
  }
  const refreshToken = tokens.refreshToken;
  if (!refreshToken) {
    useAuthStore.getState().clearAuth();
    throw original;
  }
  let data: { access_token: string; refresh_token: string };
  try {
    ({ data } = await withClientTimeout(REFRESH_TIMEOUT_MS, (signal) =>
      axios.post("/api/auth/refresh", { refresh_token: refreshToken }, { signal }),
    ));
  } catch (refreshError) {
    if (axios.isAxiosError(refreshError) && refreshError.response?.status === 401) {
      return onRefreshRefused(refreshToken, refreshError);
    }
    throw refreshError;
  }
  return commitRefreshed(refreshToken, data.access_token, data.refresh_token);
}

let refreshInFlight: Promise<string> | null = null;

/**
 * This tab's usable access token after a request that carried `failedAccess`
 * got a 401. Every 401 of this tab that arrives while a refresh is in flight
 * waits for that same refresh and gets its result or its error.
 */
function freshAccessToken(failedAccess: string | null, original: unknown): Promise<string> {
  if (!refreshInFlight) {
    refreshInFlight = underRefreshLock(() => refreshOnce(failedAccess, original)).finally(() => {
      refreshInFlight = null;
    });
  }
  return refreshInFlight;
}

/**
 * The access token to send a request again with, once, after its 401: a token
 * of the account it was sent for (`sentAs`), or none. Rejects with the
 * refresh's error, or with `failure`, when no token was to be had; when
 * another account is signed in in this tab by then, or its session is in
 * storage, the request is `dropped`.
 * Exported for the one request that cannot go through apiClient, the
 * assistant's server-sent stream (`fetch`, since axios buffers); it must not
 * grow a second refresh path.
 */
export async function freshTokenOfSameAccount(sentAs: string, failure: unknown): Promise<string> {
  try {
    const fresh = await freshAccessToken(sentAs, failure);
    return sameAccount(fresh, sentAs) ? fresh : dropped();
  } catch (error) {
    // With nobody signed in the session ended, unless storage holds the session
    // of another account, which this tab takes next (`syncFromStorage`).
    if (isSignedInAs(sentAs)) throw error;
    if (isSignedInAs(null) && currentTokens().accessToken === null) throw error;
    return dropped();
  }
}

/**
 * Logout (issue #1316): waits for this tab's refresh in flight, then, under
 * the same cross-tab lock as a refresh, revokes the refresh token storage
 * holds at that moment (memory when storage cannot be used) through `send`,
 * and clears the shared tokens whether or not `send` succeeded. A refresh in
 * another tab that holds the lock therefore finishes first, and the token it
 * stored is the one revoked. It ends the session of the account that asked for
 * it and no other: when the tokens held are another account's, the refresh
 * token this tab held at the call is revoked and the tab follows storage.
 */
export async function logoutUnderRefreshLock(
  send: (refreshToken: string) => Promise<void>,
): Promise<void> {
  const own = useAuthStore.getState();
  const heldByAnother = () => {
    const held = currentTokens().accessToken;
    return held !== null && !sameAccount(held, own.accessToken);
  };
  if (refreshInFlight) await refreshInFlight.catch(() => undefined);
  await underRefreshLock(async () => {
    if (!heldByAnother()) {
      try {
        await send(currentTokens().refreshToken ?? "");
      } finally {
        if (!heldByAnother()) useAuthStore.getState().clearAuth();
      }
    } else if (own.refreshToken) {
      revokeQuietly(own.refreshToken);
    }
    useAuthStore.getState().syncFromStorage();
  });
}

/**
 * Routes whose 401 is an answer about the request itself, never an expired
 * access token, so the interceptor below passes it through without a refresh:
 * the sign-in routes, logout, the public login-options read, and the single
 * sign-on handoff exchange (ADR 0016: a refused handoff is final, and the page
 * sending it has no session to refresh). Each entry matches the request path
 * (query string ignored) when the path ends with it, so `/auth/login` does not
 * also cover `/auth/login-options`; every entry stands on its own.
 */
export const REFRESH_SKIP_PATHS: readonly string[] = [
  "/auth/refresh",
  "/auth/login",
  "/auth/logout",
  "/auth/login-options",
  "/auth/oidc/exchange",
];

export function skipsRefresh(url: string | undefined): boolean {
  const path = (url ?? "").split(/[?#]/, 1)[0];
  return REFRESH_SKIP_PATHS.some((skipped) => path.endsWith(skipped));
}

/**
 * Whether an answer to `request` still has someone to go to: the account the
 * request was sent for is signed in, or it was sent for none (nobody was signed
 * in, or its route is one of REFRESH_SKIP_PATHS, which judge what the request
 * carries and not who sent it).
 */
function answersItsAccount(request: AccountRequest | undefined): boolean {
  if (!request?._sentAs || skipsRefresh(request.url)) return true;
  return isSignedInAs(request._sentAs);
}

// First, so no later step sees it: an answer, a failure included, that arrives
// when its account is no longer signed in in this tab is dropped (IAM-UI-2).
apiClient.interceptors.response.use(
  (response) => (answersItsAccount(response.config) ? response : dropped()),
  (error: AxiosError) =>
    answersItsAccount(error.config) ? Promise.reject(error) : dropped(),
);

// A 2xx the caller cannot read as JSON is an error, never data (issue #1320).
apiClient.interceptors.response.use(rejectUnreadableAnswer);

apiClient.interceptors.response.use(
  (response) => response,
  async (error: AxiosError) => {
    const originalRequest = error.config as AccountRequest | undefined;
    if (!originalRequest) return Promise.reject(error);

    if (
      error.response?.status !== 401 ||
      skipsRefresh(originalRequest.url) ||
      originalRequest._retry
    ) {
      return Promise.reject(error);
    }
    if (!originalRequest._sentAs) {
      // Sent with nobody signed in: no account's token may be put on it now.
      return isSignedInAs(null) ? Promise.reject(error) : dropped();
    }

    originalRequest._retry = true;
    const accessToken = await freshTokenOfSameAccount(originalRequest._sentAs, error);
    originalRequest.headers.Authorization = `Bearer ${accessToken}`;
    return apiClient(originalRequest);
  },
);

export default apiClient;
