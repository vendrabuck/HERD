import { AxiosHeaders, type AxiosInstance, type AxiosRequestConfig } from "axios";

/**
 * Every HERD JSON client (`apiClient`, the config client) sends a request body
 * exactly as the caller built it: every own enumerable key, its value, and the
 * object's own key order, as `JSON.stringify` writes them.
 *
 * axios deep-copies a plain-object body when it merges a request's config
 * (once in the method alias, once in `request`), and that copy leaves out every
 * key named `__proto__`, `constructor`, or `prototype` in every plain object it
 * reaches from the body without passing through an array. A body whose keys a
 * user chose (a secret's entries, a device's template field data, a device's config)
 * could therefore arrive at the server with entries missing and no error.
 * `sendBodiesAsBuilt` writes such a body to JSON text before axios sees it;
 * axios does not copy a string, and its default request transform sends JSON
 * text under a JSON content type unchanged (it parses it to check it, then
 * trims it, and `JSON.stringify` output has no surrounding whitespace). The
 * bytes on the wire are the ones axios itself would have written from the
 * object, so no other caller sees a change.
 *
 * Every other body passes through untouched: `FormData`, `Blob`, `File`,
 * `URLSearchParams`, an `ArrayBuffer` or typed array, a string, an array (axios
 * copies only the array itself, never the objects in it), `undefined`, and a
 * plain object sent under a content type that is not JSON (axios form-encodes
 * that one, and does it from the object).
 *
 * What it covers, and what it does not. `sendBodiesAsBuilt` wraps `post`,
 * `put`, `patch`, and `query` (the body argument), and `delete` and `request`
 * (the config's `data`). It does NOT cover:
 * - calling the client as a function (`apiClient(config)`), which goes
 *   straight to axios's own `request`. The only such call is the token-refresh
 *   replay in `client.ts`, which sends the config of the failed attempt, whose
 *   body is what that attempt sent: JSON text for a JSON body (this wrapper or
 *   axios wrote it), the same `FormData` for an upload;
 * - `postForm`, `putForm`, and `patchForm`;
 * - `get`, `head`, and `options` given a body in their config;
 * - a client derived from a wrapped one with `.create()`, which is a new,
 *   unwrapped axios instance.
 * The content-type test reads only the request's own config and matches
 * `application/json` case-sensitively, anywhere in the value: a body sent
 * under another JSON media type (`application/merge-patch+json`) or a
 * differently cased one (`Application/JSON`) is left to axios as before. A
 * caller that needs one of those forms with a body keyed by user input must
 * write the body to JSON text itself. No repository check enforces any of
 * this, and none guards against axios used directly: the only direct requests
 * are the refresh and logout calls in `client.ts`, through axios's default
 * instance, each with a body of the one fixed key `refresh_token`.
 */

/**
 * Whether axios deep-copies `data` when it merges a config: exactly the
 * objects axios's own `isPlainObject` accepts (its prototype is
 * `Object.prototype`, `null`, or an object whose prototype is `null`, and it
 * has no own `Symbol.toStringTag` or `Symbol.iterator`).
 */
export function copiedByAxios(data: unknown): data is object {
  if (data === null || typeof data !== "object") return false;
  const prototype = Object.getPrototypeOf(data) as object | null;
  if (!(prototype === null || prototype === Object.prototype || Object.getPrototypeOf(prototype) === null)) {
    return false;
  }
  const own = (key: symbol) => Object.prototype.hasOwnProperty.call(data, key);
  return !own(Symbol.toStringTag) && !own(Symbol.iterator);
}

/** Whether the request's own config names a content type other than JSON. */
function namesOtherContentType(config: AxiosRequestConfig | undefined): boolean {
  if (!config?.headers) return false;
  const named: unknown = AxiosHeaders.from(config.headers as AxiosHeaders).get("Content-Type");
  return typeof named === "string" && named !== "" && !named.includes("application/json");
}

/**
 * The body to hand axios for `data`: its JSON text when axios would copy it
 * and send it as JSON, else `data` itself.
 */
export function bodyAsBuilt(data: unknown, config?: AxiosRequestConfig): unknown {
  if (!copiedByAxios(data) || namesOtherContentType(config)) return data;
  const text = JSON.stringify(data);
  return text === undefined ? data : text;
}

function configWithBodyAsBuilt<C extends AxiosRequestConfig>(config: C | undefined): C | undefined {
  if (!config || !copiedByAxios(config.data)) return config;
  return { ...config, data: bodyAsBuilt(config.data, config) };
}

/**
 * Route every body-carrying call of `client` through `bodyAsBuilt`: `post`,
 * `put`, `patch`, and `query` (the body argument), `delete` and `request` (the
 * config's `data`). Each wrapper returns the method's promise, so a body that
 * cannot be written as JSON (a cycle) rejects as before rather than throwing.
 */
export function sendBodiesAsBuilt(client: AxiosInstance): void {
  for (const method of ["post", "put", "patch", "query"] as const) {
    const send = client[method];
    client[method] = (async (url: string, data?: unknown, config?: AxiosRequestConfig) =>
      send(url, bodyAsBuilt(data, config), config)) as AxiosInstance[typeof method];
  }
  const remove = client.delete;
  client.delete = (async (url: string, config?: AxiosRequestConfig) =>
    remove(url, configWithBodyAsBuilt(config))) as AxiosInstance["delete"];
  const request = client.request;
  client.request = (async (config: AxiosRequestConfig) =>
    request(configWithBodyAsBuilt(config) as AxiosRequestConfig)) as AxiosInstance["request"];
}
