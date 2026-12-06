import { QueryClient, type QueryClientConfig } from "@tanstack/react-query";

const hasOwn = Object.prototype.hasOwnProperty;

// The library's own tests for what it may share (`isPlainArray`,
// `isPlainObject`, `@tanstack/query-core` utils), copied because the package
// does not export them.
function isPlainArray(value: unknown): value is unknown[] {
  return Array.isArray(value) && value.length === Object.keys(value).length;
}

function hasObjectPrototype(value: unknown): boolean {
  return Object.prototype.toString.call(value) === "[object Object]";
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  if (!hasObjectPrototype(value)) return false;
  const prototype = Object.getPrototypeOf(value) as { constructor?: unknown } | null;
  const ctor = prototype?.constructor;
  if (ctor === undefined) return true;
  if (typeof ctor !== "function") return false;
  const ctorPrototype: unknown = ctor.prototype;
  if (!hasObjectPrototype(ctorPrototype)) return false;
  if (!hasOwn.call(ctorPrototype, "isPrototypeOf")) return false;
  if (prototype !== Object.prototype) return false;
  return true;
}

/**
 * The query cache's structural sharing (issue #1778): `next` with every part
 * that deep-equals the same part of `previous` replaced by that part of
 * `previous`, so an unchanged subtree keeps its identity across a refetch and
 * a component reading it does not re-render.
 *
 * It is `replaceEqualDeep` from `@tanstack/query-core` with two differences,
 * both about a key named like a member every object inherits:
 *
 * - it writes an entry keyed `__proto__` into a copied object with
 *   `Object.defineProperty` (writable, enumerable, configurable, as an
 *   assigned entry is), not by assignment, so an own `__proto__` entry (which
 *   `JSON.parse` makes from a response) stays an entry; assigning it would
 *   set the copy's prototype and store nothing, and a value saved under a
 *   template field keyed `__proto__` would vanish from the cache on the first
 *   refetch that changed the object. That one key is special because
 *   `__proto__` is the only accessor `Object.prototype` holds: assigning any
 *   other name, the other inherited member names included, to a fresh `{}`
 *   makes an own enumerable data entry, so every other key is assigned as
 *   the library assigns it (`src/test/lib/createQueryClient.test.ts` checks
 *   that on every name the engine's `Object.prototype` holds);
 * - it reads `previous` by own entries only, so a key `previous` does not
 *   hold compares as absent, not as the inherited member (for `__proto__`,
 *   the library compared `Object.prototype`, found it "equal" to an empty
 *   object, and could hand back the whole previous object as unchanged).
 *
 * Everywhere else, arrays, plain and null-prototype objects, other values,
 * the depth bound, and when it returns `previous` itself, it answers as the
 * library does; `src/test/lib/createQueryClient.test.ts` checks the two
 * against each other.
 */
export function shareUnchangedOwnEntries(previous: unknown, next: unknown, depth = 0): unknown {
  if (previous === next) return previous;
  if (depth > 500) return next;
  const array = isPlainArray(previous) && isPlainArray(next);
  if (!array && !(isPlainObject(previous) && isPlainObject(next))) return next;

  const prev = previous as Record<PropertyKey, unknown>;
  const curr = next as Record<PropertyKey, unknown>;
  const prevSize = array ? (previous as unknown[]).length : Object.keys(prev).length;
  const nextKeys: PropertyKey[] = array ? [] : Object.keys(curr);
  const nextSize = array ? (next as unknown[]).length : nextKeys.length;
  const copy: Record<PropertyKey, unknown> = array ? (new Array(nextSize) as unknown as Record<number, unknown>) : {};
  // Only `__proto__` needs defining: it is the one accessor on
  // `Object.prototype`, so it is the one key whose assignment to a fresh `{}`
  // does not make an own entry. Assigning every other key is the library's
  // write and costs no more than it does.
  const put = (key: PropertyKey, value: unknown) => {
    if (key === "__proto__") {
      Object.defineProperty(copy, key, { value, writable: true, enumerable: true, configurable: true });
    } else {
      copy[key] = value;
    }
  };

  let equalItems = 0;
  for (let i = 0; i < nextSize; i++) {
    const key = array ? i : nextKeys[i];
    const held = array ? i < prevSize : hasOwn.call(prev, key);
    const prevItem = held ? prev[key] : undefined;
    const nextItem = curr[key];
    if (prevItem === nextItem) {
      put(key, prevItem);
      if (held) equalItems++;
      continue;
    }
    if (
      prevItem === null ||
      nextItem === null ||
      typeof prevItem !== "object" ||
      typeof nextItem !== "object"
    ) {
      put(key, nextItem);
      continue;
    }
    const shared = shareUnchangedOwnEntries(prevItem, nextItem, depth + 1);
    put(key, shared);
    if (shared === prevItem) equalItems++;
  }
  return prevSize === nextSize && equalItems === prevSize ? previous : copy;
}

/**
 * THE way to make a QueryClient (issue #1778): the app's client
 * (`src/queryClient.ts`) and every test's go through here, so each one shares
 * structure with `shareUnchangedOwnEntries`. A `structuralSharing` the caller
 * passes in the query defaults is replaced, never kept: a client that shares
 * with the library's own function would drop an own `__proto__` entry again.
 * Every other option passes through as given.
 *
 * `src/test/lib/createQueryClient.test.ts` reads every file under `src/` but
 * this one and the test itself as text, comments included, and fails on any
 * of three things:
 * - a construction: the word `new`, then whitespace or `(`, then any dotted
 *   qualifiers, then the whole name `QueryClient` (`new QueryClient(`,
 *   `new QueryClient;`, `new RQ.QueryClient(`, `new (QueryClient)(`);
 * - the word `structuralSharing`;
 * - the whole name `setQueryDefaults` or `setDefaultOptions` right after a
 *   `.`, whatever follows it (`client.setQueryDefaults(`,
 *   `client?.setDefaultOptions(`, `client.setQueryDefaults<Device>(`,
 *   `client.setQueryDefaults.call(`, `const set = client.setDefaultOptions;`).
 *
 * It does not catch an alias of the class (`const C = QueryClient; new C()`),
 * a parenthesized expression that does not start with the name
 * (`new (0, QueryClient)(`), `Reflect.construct`, or a setter reached without
 * a `.` before its name (destructured, or `client["setDefaultOptions"](`).
 */
export function createQueryClient(config: QueryClientConfig = {}): QueryClient {
  return new QueryClient({
    ...config,
    defaultOptions: {
      ...config.defaultOptions,
      queries: { ...config.defaultOptions?.queries, structuralSharing: shareUnchangedOwnEntries },
    },
  });
}
