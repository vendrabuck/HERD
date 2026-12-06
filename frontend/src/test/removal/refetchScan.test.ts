import { describe, expect, it } from "vitest";

/**
 * The guard for issue #1799's rule (CONVENTIONS, Frontend): a mutation hook
 * never makes its caller wait for a list read. TanStack Query waits for a
 * promise `onSuccess`, `onError`, or `onSettled` returns before `mutateAsync`
 * resolves or rejects, so every file under `src/api/` is read as text and
 * fails here when it holds:
 *
 * - an arrow function whose expression body is a call of
 *   `invalidateQueries`, `refetchQueries`, or `resetQueries` on any receiver
 *   (`onSuccess: () => queryClient.invalidateQueries(...)`);
 * - a `return` whose expression calls one of the three, on the same line
 *   (`return queryClient.invalidateQueries(...)`,
 *   `return Promise.all([qc.invalidateQueries(...)])`);
 * - an `await` of one of the three (an async callback that awaits the read
 *   returns a promise that waits for it).
 *
 * The follow-up read goes through `readAgainWithoutWaiting`, or a statement
 * that does not return it (`void queryClient.invalidateQueries(...)`, or the
 * call as a statement in a block body).
 *
 * What it does not see: the read returned through a variable or a helper of
 * another name (`const p = qc.invalidateQueries(); return p;`, a function
 * that returns the promise and is called as an expression body), a `return`
 * whose call starts on a later line, a `fetchQuery` or `ensureQueryData`
 * returned or awaited from a callback, and files outside `src/api/` (a hook
 * under `src/hooks/` or a component that calls `useMutation` itself). The
 * behavior tests in `refetchWait.test.tsx` and `removalPages.test.tsx` pin
 * the timing for the hooks they drive.
 */

const READ = "(?:invalidateQueries|refetchQueries|resetQueries)";
const RULES: { name: string; pattern: RegExp }[] = [
  { name: "an arrow returns a read", pattern: new RegExp(`=>\\s*(?:[\\w$]+\\s*\\.\\s*)+${READ}\\s*\\(`) },
  { name: "a return holds a read", pattern: new RegExp(`\\breturn\\b[^;\\n]*\\b${READ}\\s*\\(`) },
  { name: "an await of a read", pattern: new RegExp(`\\bawait\\s+(?:[\\w$]+\\s*\\.\\s*)+${READ}\\s*\\(`) },
];

function offences(text: string): string[] {
  return RULES.filter((rule) => rule.pattern.test(text)).map((rule) => rule.name);
}

const sources = import.meta.glob<string>("/src/api/**/*.ts", {
  query: "?raw",
  import: "default",
  eager: true,
});

describe("no mutation hook returns or awaits its list read (issue #1799)", () => {
  it("reads every api file", () => {
    expect(Object.keys(sources)).toContain("/src/api/reservations.ts");
    expect(Object.keys(sources).length).toBeGreaterThan(20);
  });

  it("no file under src/api returns or awaits invalidateQueries, refetchQueries, or resetQueries", () => {
    const found = Object.entries(sources).flatMap(([path, text]) =>
      text.split("\n").flatMap((line, i) => offences(line).map((name) => `${path}:${i + 1}: ${name}: ${line.trim()}`)),
    );
    expect(found).toEqual([]);
  });

  it.each([
    "onSuccess: () => queryClient.invalidateQueries({ queryKey: [\"x\"] }),",
    "onSettled: () => qc.refetchQueries({ queryKey: K }),",
    "onError: (_e, id) =>queryClient . invalidateQueries({ queryKey: [id] }),",
    "onSuccess: () => this.client.resetQueries(),",
    "return queryClient.invalidateQueries({ queryKey: K });",
    "return Promise.all([qc.invalidateQueries(a), qc.invalidateQueries(b)]);",
    "await queryClient.invalidateQueries({ queryKey: K });",
  ])("catches %s", (line) => {
    expect(offences(line)).not.toEqual([]);
  });

  it.each([
    "onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: K }),",
    "void queryClient.invalidateQueries({ queryKey: K });",
    "      queryClient.invalidateQueries({ queryKey: K });",
    "onSuccess: () => { queryClient.invalidateQueries({ queryKey: K }); },",
    "return resp.data;",
    "// return queryClient-free text about invalidateQueries",
  ])("lets %s through", (line) => {
    expect(offences(line)).toEqual([]);
  });
});
