import type { AxiosInstance, AxiosRequestConfig } from "axios";
import { withClientTimeout } from "./clientTimeout";

declare module "axios" {
  interface AxiosRequestConfig {
    /**
     * How long this write may take, over `WRITE_LIMIT_MS`; `null` sends it with no
     * limit, which `src/test/lint/writeEnds.test.ts` allows by name only.
     */
    limitMs?: number | null;
  }
}

/**
 * The limit on a write that names none of its own: no route it is sent to answers later
 * than this while the services it asks do answer, and past it the person is told that the
 * outcome is not known instead of waiting on.
 */
export const WRITE_LIMIT_MS = 60_000;

/**
 * A save of a person's own settings or of an account's profile (issues #2272, #2385,
 * #2487): one row of one service, and the page holds the form until it ends.
 */
export const SETTINGS_SAVE_LIMIT_MS = 15_000;

/**
 * A write that pushes to a device, that carries a file, or that reservations answers after
 * its requests to inventory and cabling. The limits of those requests, which no setting
 * changes, add up to 133 s for a create that starts now (AI-COMMIT-12), and to more, but
 * less than this, for one with dynamic devices and for an edit. Inventory waits
 * `EXECUTION_TIMEOUT_SECONDS` and 90 s for a push, so 120 s by default; a setting near 200
 * brings a push that is still running to this limit.
 */
export const LONG_WRITE_LIMIT_MS = 300_000;

/**
 * A request that waits on a language model: above the 1,800 s ai-orchestrator gives one
 * call of its provider.
 */
export const MODEL_LIMIT_MS = 1_900_000;

/** The longest limit any write names. */
export const LONGEST_WRITE_LIMIT_MS = MODEL_LIMIT_MS;

/**
 * Every `post`, `put`, `patch`, and `delete` of `client` ends within its limit
 * (`limitMs` of its config, else `WRITE_LIMIT_MS`), whatever it waits on: the answer, a
 * token refresh after a 401, or the lock on that refresh. Past the limit the request is
 * aborted and rejects as one that got no answer, and it is not sent again when the
 * refresh ends later.
 *
 * It does not cover `request`, the `Form` methods, the client called as a function, or a
 * client made from this one with `create`; `src/test/lint/writeEnds.test.ts` refuses
 * those.
 */
export function boundWrites(client: AxiosInstance): void {
  const within = <T>(
    config: AxiosRequestConfig | undefined,
    send: (config: AxiosRequestConfig | undefined) => Promise<T>,
  ): Promise<T> => {
    const { limitMs = WRITE_LIMIT_MS, ...rest } = config ?? {};
    if (limitMs === null) return send(rest);
    const outer = rest.signal as AbortSignal | undefined;
    return withClientTimeout(limitMs, (signal) => send({ ...rest, signal }), outer);
  };
  for (const method of ["post", "put", "patch"] as const) {
    const send = client[method];
    client[method] = ((url: string, data?: unknown, config?: AxiosRequestConfig) =>
      within(config, (bounded) => send(url, data, bounded))) as AxiosInstance[typeof method];
  }
  const remove = client.delete;
  client.delete = ((url: string, config?: AxiosRequestConfig) =>
    within(config, (bounded) => remove(url, bounded))) as AxiosInstance["delete"];
}
