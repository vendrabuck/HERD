import { describe, expect, it } from "vitest";
import { REMOVAL_ROUTES } from "./removalRoutes";

/**
 * Every removal the frontend can start has a row in the removal route table
 * (issue #1782), so a new page or component that deletes, revokes, releases,
 * restores, or removes in bulk fails here until its route is read and its
 * row written.
 *
 * How it finds them, reading `src/` as text:
 *
 * 1. In each file under `src/api/`, a top-level function (`function name`
 *    or `const name =`) is a removal request when its text calls
 *    `apiClient.delete`, or names a path ending in `/restore`, `/release`,
 *    or `/bulk-remove`, or calls another removal request by name (repeated
 *    until nothing new is found).
 * 2. A removal hook is such a function whose name starts with `use` and
 *    whose text calls `useMutation`.
 * 3. A caller is any file under `src/` outside `src/api/` and `src/test/`
 *    that calls a removal hook (`useX(`).
 *
 * Every (caller, hook) pair must be a row, and every row must be such a pair.
 *
 * What it does not see: a request built from a variable path or a path
 * split across lines, a removal by another method (a POST that deletes
 * without one of those path endings), a removal hook defined outside
 * `src/api/`, a hook called through an alias, and a fetcher that is not a
 * top-level declaration. A hook with no caller (`useRemoveMember` today)
 * needs no row.
 */

const apiSources = import.meta.glob<string>("/src/api/**/*.ts", { query: "?raw", import: "default", eager: true });
const appSources = import.meta.glob<string>(["/src/**/*.ts", "/src/**/*.tsx", "!/src/api/**", "!/src/test/**"], {
  query: "?raw",
  import: "default",
  eager: true,
});

// The closing quote is matched by its code (a backtick, a double or a single
// quote), so no quote stands in this file outside a string.
const REMOVAL_REQUEST = /apiClient\.delete\s*[<(]|\/(?:restore|release|bulk-remove)[\x60\x22\x27]/;
const DECLARATION = /^(?:export\s+)?(?:async\s+)?(?:function\s+([\w$]+)|const\s+([\w$]+)\s*=)/gm;

/** Each top-level declaration's name and text. */
function declarations(text: string): { name: string; body: string }[] {
  const starts = [...text.matchAll(DECLARATION)].map((m) => ({ name: m[1] ?? m[2], index: m.index ?? 0 }));
  return starts.map((start, i) => ({
    name: start.name,
    body: text.slice(start.index, i + 1 < starts.length ? starts[i + 1].index : text.length),
  }));
}

function removalHooks(): Set<string> {
  const all = Object.values(apiSources).flatMap(declarations);
  const removal = new Set(all.filter((d) => REMOVAL_REQUEST.test(d.body)).map((d) => d.name));
  for (let grew = true; grew; ) {
    grew = false;
    for (const d of all) {
      if (removal.has(d.name)) continue;
      if ([...removal].some((name) => new RegExp(`\\b${name}\\b`).test(d.body))) {
        removal.add(d.name);
        grew = true;
      }
    }
  }
  return new Set(
    all.filter((d) => removal.has(d.name) && d.name.startsWith("use") && /\buseMutation\s*\(/.test(d.body)).map((d) => d.name),
  );
}

describe("the removal route table names every removal (issue #1782)", () => {
  const hooks = removalHooks();

  it("finds the removal hooks it is known to have", () => {
    for (const hook of ["useDeleteConnection", "useBulkReservationAction", "useRestoreForkVersion", "useBulkRemoveMembers", "useBulkDeleteDevices", "useDeleteNotification"]) {
      expect(hooks).toContain(hook);
    }
    expect(hooks).not.toContain("useCreateGrant");
  });

  it("every call of a removal hook outside src/api has a row, and every row is such a call", () => {
    const calls = Object.entries(appSources).flatMap(([path, text]) =>
      [...hooks].filter((hook) => new RegExp(`\\b${hook}\\s*\\(`).test(text)).map((hook) => `${path.replace(/^\/src\//, "")}#${hook}`),
    );
    const rows = REMOVAL_ROUTES.map((row) => `${row.caller}#${row.hook}`);
    expect([...new Set(calls)].sort()).toEqual([...rows].sort());
  });

  it("every row is complete: a rule, a reason, a repeat guard, and a reason for a row left as it was", () => {
    for (const row of REMOVAL_ROUTES) {
      expect(row.why.length, row.caller).toBeGreaterThan(0);
      expect(row.repeatGuard.length, row.caller).toBeGreaterThan(0);
      expect(row.status === "left", row.caller).toBe(row.left !== undefined);
    }
  });
});
