import { screen, within } from "@testing-library/react";
import type { QueryClient } from "@tanstack/react-query";
import { createElement, Fragment } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { vi } from "vitest";
import { renderedToast } from "./toastText";

/**
 * The leak check for a value the server returns exactly once (issue #1330:
 * the raw API token, a webhook's signing key), and for a value an admin types
 * that the server never returns (a secret's value), shared by the admin pages
 * that handle one. `startLeakWatch` runs in `beforeEach` (it spies on the console and
 * notes the global names present), `stopLeakWatch` in `afterEach`, and
 * `placesHoldingSecret` lists every place below that holds the secret, read
 * now. The caches, the stores, a new global, a toast call, a console call,
 * and the document's markup hold it when they hold the secret as written or
 * as the markup serializer writes it inside text or inside an attribute value
 * (it escapes `&`, `<`, `>`, and U+00A0 in both, and `"` in an attribute
 * value, so a secret holding one would otherwise be missed); every other
 * place is read for the secret as written.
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

// The secret as written, and as the markup serializer writes it inside text
// and inside an attribute value, read from the serializer itself.
function secretForms(secret: string): string[] {
  const probe = document.createElement("i");
  probe.setAttribute("title", secret);
  probe.textContent = secret;
  const markup = probe.outerHTML;
  const inAttribute = markup.slice('<i title="'.length, markup.indexOf('">'));
  const inText = markup.slice(markup.indexOf('">') + 2, -"</i>".length);
  return [...new Set([secret, inText, inAttribute])].filter((form) => form !== "");
}

// Every toast call's arguments, a message given as a render function replaced
// by the markup it renders, so the text inside it is scanned.
function renderedToastArgs(calls: unknown[]): unknown[] {
  return calls.map((args) =>
    Array.isArray(args)
      ? args.map((arg) =>
          typeof arg === "function" ? renderToStaticMarkup(createElement(Fragment, null, renderedToast(arg))) : arg,
        )
      : args,
  );
}

// The whole document as markup: the html element's own attributes, the head,
// and the body, every element and attribute of it included, except the value
// of the one field that holds the secret while it is on screen. That field is
// the input or textarea named `shownField` inside an open dialog: the textbox
// of `OneTimeSecretPanel`, or the field a secret's value is typed into (a
// password input, which has no textbox role, or a textarea). Only its `value`
// attribute, and a textarea's text (its default value, which React keeps in
// step with what is typed), are left out, so its other attributes are
// scanned. Two such fields are an error; with none, nothing is left out.
function documentOutsideTheShownField(shownField: string): string {
  const fields = [
    ...new Set(
      [...document.querySelectorAll("dialog[open]")].flatMap((dialog) =>
        within(dialog as HTMLElement)
          .queryAllByLabelText(shownField, { exact: true })
          .filter((element) => element instanceof HTMLInputElement || element instanceof HTMLTextAreaElement),
      ),
    ),
  ];
  if (fields.length > 1) {
    throw new Error(`${fields.length} fields named "${shownField}" in the open dialogs; the panel shows exactly one`);
  }
  const copy = document.documentElement.cloneNode(true) as HTMLElement;
  if (fields.length === 1) {
    const index = [...document.documentElement.querySelectorAll("*")].indexOf(fields[0]);
    const field = copy.querySelectorAll("*")[index];
    field.removeAttribute("value");
    if (field instanceof HTMLTextAreaElement) field.textContent = "";
  }
  return copy.outerHTML;
}

/**
 * Every place the secret rules forbid the secret (IAM-APITOK-13, INTEG-UI-8,
 * OPS-SECRET-27) that a test can read, read now: the query and mutation caches,
 * every store's state, local and session storage, the window location, the
 * history state, `window.name`, the cookie, a global added since
 * `startLeakWatch`, the router location the test renders in a
 * `data-testid="location"` element (its path, search, hash, and state, as the
 * page tests' location probes render them), the document's markup with only
 * the `value` attribute (and a textarea's text) of the one field that holds
 * the secret left out (the field's other attributes, the html element's attributes, such as its
 * `dataset`, and the head included), every toast call the test passes in (a
 * message given as a render function is scanned as the markup it renders),
 * every console call, and the document title. What it cannot see: a value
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
    shownField,
  }: {
    client: QueryClient;
    /** Every argument list a toast was called with. */
    toastCalls: unknown[];
    watch: LeakWatch;
    /**
     * The accessible name of the one field that holds the secret: the panel's
     * ("Signing key"), or the field it was typed into ("Entry 1 value").
     */
    shownField: string;
  },
): string[] {
  const found: string[] = [];
  const forms = secretForms(secret);
  const hasSecret = (s: string) => forms.some((form) => s.includes(form));
  const holds = (v: unknown) => stringsIn(v).some(hasSecret);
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
  if (holds(renderedToastArgs(toastCalls))) found.push("toast");
  if (holds(watch.consoleSpies.map((s) => s.mock.calls))) found.push("console");
  if (document.title.includes(secret)) found.push("document title");
  if (hasSecret(documentOutsideTheShownField(shownField))) found.push("document");
  return found;
}
