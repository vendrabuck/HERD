import { screen } from "@testing-library/react";
import type { QueryClient } from "@tanstack/react-query";
import { vi } from "vitest";

/**
 * The leak check for a value the server returns exactly once (issue #1330:
 * the raw API token, a webhook's signing key), shared by the admin pages that
 * show one. `startLeakWatch` runs in `beforeEach` (it spies on the console and
 * notes the global names present), `stopLeakWatch` in `afterEach`, and
 * `placesHoldingSecret` lists every place below that holds the secret, read
 * now.
 */

const consoleMethods = ["log", "info", "warn", "error", "debug"] as const;

export interface LeakWatch {
  consoleSpies: ReturnType<typeof vi.spyOn>[];
  /** The global names present when the test began; a name added later is scanned. */
  globalsAtStart: Set<string>;
}

export function startLeakWatch(): LeakWatch {
  return {
    consoleSpies: consoleMethods.map((m) => vi.spyOn(console, m)),
    globalsAtStart: new Set([...Object.getOwnPropertyNames(window), ...Object.getOwnPropertyNames(globalThis)]),
  };
}

export function stopLeakWatch(watch: LeakWatch): void {
  watch.consoleSpies.forEach((s) => s.mockRestore());
}

// Every string reachable from a value, objects, arrays, Maps and Sets
// included, without tripping on cycles or on a getter that throws.
function stringsIn(value: unknown, seen = new Set<unknown>()): string[] {
  if (typeof value === "string") return [value];
  if (value === null || typeof value !== "object" || seen.has(value)) return [];
  seen.add(value);
  let parts: unknown[] = [];
  try {
    parts =
      value instanceof Map
        ? [...value.keys(), ...value.values()]
        : value instanceof Set
          ? [...value]
          : Object.values(value as Record<string, unknown>);
  } catch {
    // A getter that throws holds nothing this scan can read.
  }
  return parts.flatMap((part) => stringsIn(part, seen));
}

// The values of global names added since the test began, on window and on
// globalThis (in this environment they are not the same object).
function newGlobals(watch: LeakWatch): unknown[] {
  const values: unknown[] = [];
  for (const target of [window, globalThis] as unknown as Record<string, unknown>[]) {
    for (const name of Object.getOwnPropertyNames(target)) {
      if (watch.globalsAtStart.has(name)) continue;
      try {
        values.push(name, target[name]);
      } catch {
        // An accessor that throws holds nothing this scan can read.
      }
    }
  }
  return values;
}

const storeModules = import.meta.glob<Record<string, unknown>>("/src/stores/*.ts", { eager: true });

// The whole document as markup, except the read-only fields that show the
// secret itself (`OneTimeSecretPanel`'s field, while it is on screen): the
// html element's own attributes, the head, and every other element of the body.
function documentOutsideTheShownField(secret: string): string {
  const copy = document.documentElement.cloneNode(true) as HTMLElement;
  for (const field of copy.querySelectorAll("input[readonly]")) {
    if ((field as HTMLInputElement).value === secret) field.remove();
  }
  return copy.outerHTML;
}

/**
 * Every place the one-time secret rules forbid the secret (IAM-APITOK-13,
 * INTEG-UI-8) that a test can read, read now: the query and mutation caches,
 * every store's state, local and session storage, the window location, the
 * history state, `window.name`, the cookie, a global added since
 * `startLeakWatch`, the router location the test renders in a
 * `data-testid="location"` element (its path, search, hash, and state, as the
 * page tests' location probes render them), the document's markup outside the
 * read-only field that shows the secret (the html element's attributes, such
 * as its `dataset`, and the head included), every toast call the test passes
 * in, every console call, and the document title. What it cannot see: a value
 * held in a ref or a closure of a mounted component, in a module-scope
 * variable that is not exported, or in a property set on an object that
 * already existed when the test began (`navigator`, `document`, an element's
 * own JavaScript property that is not an attribute); those are covered only
 * by reading the code.
 */
export function placesHoldingSecret(
  secret: string,
  {
    client,
    toastCalls,
    watch,
  }: {
    client: QueryClient;
    /** Every argument list a toast was called with. */
    toastCalls: unknown[];
    watch: LeakWatch;
  },
): string[] {
  const found: string[] = [];
  const holds = (v: unknown) => stringsIn(v).some((s) => s.includes(secret));
  if (holds(client.getQueryCache().getAll().map((q) => q.state))) found.push("query cache");
  if (holds(client.getMutationCache().getAll().map((m) => m.state))) found.push("mutation cache");
  for (const [file, mod] of Object.entries(storeModules)) {
    for (const [name, exported] of Object.entries(mod)) {
      const getState = (exported as { getState?: () => unknown })?.getState;
      if (typeof getState === "function" && holds(getState())) found.push(`${file} ${name}`);
    }
  }
  for (const storage of [window.localStorage, window.sessionStorage]) {
    for (let i = 0; i < storage.length; i++) {
      const key = storage.key(i) ?? "";
      if (key.includes(secret) || (storage.getItem(key) ?? "").includes(secret)) found.push("storage");
    }
  }
  if (window.location.href.includes(secret)) found.push("window location");
  if (JSON.stringify(window.history.state ?? null).includes(secret)) found.push("history state");
  if (window.name.includes(secret)) found.push("window name");
  if (document.cookie.includes(secret)) found.push("cookie");
  if (holds(newGlobals(watch))) found.push("new global");
  if (screen.queryByTestId("location")?.textContent?.includes(secret)) found.push("router location");
  if (holds(toastCalls)) found.push("toast");
  if (holds(watch.consoleSpies.map((s) => s.mock.calls))) found.push("console");
  if (document.title.includes(secret)) found.push("document title");
  if (documentOutsideTheShownField(secret).includes(secret)) found.push("document");
  return found;
}
