import { describe, expect, it } from "vitest";

/**
 * The guard for issue #1799's rule (CONVENTIONS, Frontend): a mutation hook
 * never makes its caller wait for a list read. TanStack Query waits for a
 * promise `onSuccess`, `onError`, or `onSettled` returns before `mutateAsync`
 * resolves or rejects, so every file under `src/api/` (where every
 * `useMutation` in the app is) is read as text, each `onSuccess:`,
 * `onError:`, and `onSettled:` property is taken whole, from its colon to
 * the comma or brace that ends it, line breaks included, and the file fails
 * here when one of them:
 *
 * - is an arrow whose expression body holds a call of `invalidateQueries`,
 *   `refetchQueries`, or `resetQueries` anywhere in it
 *   (`onSuccess: () => queryClient.invalidateQueries(...)`, the body on the
 *   next line or not, or `() => Promise.all([qc.invalidateQueries(a)])`),
 *   unless the body starts with `void`;
 * - holds a `return` whose expression, up to the `;` that ends it, holds one
 *   of those calls anywhere (`return Promise.all([qc.invalidateQueries(a)])`);
 * - holds an `await` whose expression holds one of those calls anywhere (an
 *   async callback that awaits the read returns a promise that waits for it:
 *   `await Promise.all([queryClient.invalidateQueries(...)])`).
 *
 * The follow-up read goes through `readAgainWithoutWaiting`, or a statement
 * that does not return or await it (`void queryClient.invalidateQueries(...)`,
 * or the call as a statement in a block body).
 *
 * What it does not see: a callback given by name (`onSuccess: handleSuccess`)
 * or built elsewhere, the read returned through a variable or a helper of
 * another name (`const p = qc.invalidateQueries(); return p;`, or a function
 * that returns the promise and is called as an expression body), a
 * `fetchQuery` or `ensureQueryData` returned or awaited from a callback, and
 * a callback passed to `mutate` or `mutateAsync` at a call site. A `return`
 * or `await` of a read inside a function nested in a block body is reported
 * too, though the callback itself does not return it. The behavior tests in
 * `refetchWait.test.tsx` and `removalPages.test.tsx` pin the timing for the
 * hooks they drive.
 */

const READ_CALL = /\b(?:invalidateQueries|refetchQueries|resetQueries)\s*\(/;
const CALLBACK = /\bon(?:Success|Error|Settled)\s*:/g;
const OPEN = "([{";
const CLOSE = ")]}";

/**
 * The text with every comment and the inside of every string and template
 * literal blanked to spaces (line breaks kept, so offsets and line numbers
 * still match): a word or a bracket there is never read as code.
 */
function blankLiterals(text: string): string {
  const out = text.split("");
  const blank = (from: number, to: number) => {
    for (let k = from; k < to && k < out.length; k += 1) if (out[k] !== "\n") out[k] = " ";
  };
  let i = 0;
  while (i < text.length) {
    const c = text[i];
    if (c === "/" && text[i + 1] === "/") {
      const end = text.indexOf("\n", i);
      const stop = end === -1 ? text.length : end;
      blank(i, stop);
      i = stop;
    } else if (c === "/" && text[i + 1] === "*") {
      const end = text.indexOf("*/", i + 2);
      const stop = end === -1 ? text.length : end + 2;
      blank(i, stop);
      i = stop;
    } else if (c === '"' || c === "'" || c === "`") {
      let j = i + 1;
      while (j < text.length && text[j] !== c) j += text[j] === "\\" ? 2 : 1;
      blank(i + 1, j);
      i = j + 1;
    } else {
      i += 1;
    }
  }
  return out.join("");
}

/**
 * The end of the expression that starts at `start` in blanked code: the
 * first character of `stopAt` at its own depth, or the bracket that closes
 * the construct around it.
 */
function expressionEnd(code: string, start: number, stopAt: string): number {
  let depth = 0;
  for (let i = start; i < code.length; i += 1) {
    const c = code[i];
    if (OPEN.includes(c)) depth += 1;
    else if (CLOSE.includes(c)) {
      if (depth === 0) return i;
      depth -= 1;
    } else if (depth === 0 && stopAt.includes(c)) return i;
  }
  return code.length;
}

/** The arrow's expression body, or null when the callback is not an expression-bodied arrow. */
function expressionBody(callback: string): string | null {
  const arrow = callback.indexOf("=>");
  if (arrow === -1) return null;
  const body = callback.slice(arrow + 2).trim();
  return body.startsWith("{") ? null : body;
}

/** Each `return` and `await` in the callback, with its expression up to the `;` that ends it. */
function returnedOrAwaited(callback: string): string[] {
  const found: string[] = [];
  const token = /\b(?:return|await)\b/g;
  for (let m = token.exec(callback); m; m = token.exec(callback)) {
    const start = m.index + m[0].length;
    found.push(callback.slice(m.index, expressionEnd(callback, start, ";")));
  }
  return found;
}

/** Why the callback makes the caller wait for a read, or null. */
function offence(callback: string): string | null {
  const body = expressionBody(callback);
  if (body !== null && !body.startsWith("void ") && READ_CALL.test(body)) return "an arrow returns a read";
  const held = returnedOrAwaited(callback).find((statement) => READ_CALL.test(statement));
  if (held) return held.startsWith("await") ? "an await of a read" : "a return holds a read";
  return null;
}

/** Every offending callback in a file's text, as `line: why: the callback's first line`. */
export function offences(text: string): string[] {
  const code = blankLiterals(text);
  const found: string[] = [];
  CALLBACK.lastIndex = 0;
  for (let m = CALLBACK.exec(code); m; m = CALLBACK.exec(code)) {
    const start = m.index + m[0].length;
    const end = expressionEnd(code, start, ",;");
    const why = offence(code.slice(start, end).trim());
    if (why) {
      const line = code.slice(0, m.index).split("\n").length;
      found.push(`${line}: ${why}: ${text.slice(m.index, end).trim().split("\n")[0]}`);
    }
  }
  return found;
}

const sources = import.meta.glob<string>("/src/api/**/*.ts", {
  query: "?raw",
  import: "default",
  eager: true,
});

const wrap = (callback: string) => `return useMutation({\n  mutationFn: f,\n  ${callback}\n});`;

describe("no mutation hook returns or awaits its list read (issue #1799)", () => {
  it("reads every api file", () => {
    expect(Object.keys(sources)).toContain("/src/api/reservations.ts");
    expect(Object.keys(sources).length).toBeGreaterThan(20);
  });

  it("finds the callbacks it judges: every onSuccess, onError, and onSettled in src/api", () => {
    const count = (re: RegExp) =>
      Object.values(sources).reduce((n, text) => n + (blankLiterals(text).match(re)?.length ?? 0), 0);
    // Every mention in code is a property the scan judges: a callback written
    // another way (a method, `onSuccess(data) {`) fails here.
    expect(count(/\bon(?:Success|Error|Settled)\b/g)).toBe(count(/\bon(?:Success|Error|Settled)\s*:/g));
    expect(count(/\bon(?:Success|Error|Settled)\s*:/g)).toBeGreaterThan(80);
  });

  it("no file under src/api returns or awaits invalidateQueries, refetchQueries, or resetQueries", () => {
    const found = Object.entries(sources).flatMap(([path, text]) => offences(text).map((o) => `${path}:${o}`));
    expect(found).toEqual([]);
  });

  it.each([
    "onSuccess: () => queryClient.invalidateQueries({ queryKey: [\"x\"] }),",
    "onSettled: () => qc.refetchQueries({ queryKey: K }),",
    "onError: (_e, id) =>queryClient . invalidateQueries({ queryKey: [id] }),",
    "onSuccess: () => this.client.resetQueries(),",
    "onSuccess: () =>\n    queryClient.invalidateQueries({ queryKey: [\"x\"] }),",
    "onSuccess: () =>\n    Promise.all([\n      queryClient.invalidateQueries({ queryKey: A }),\n      queryClient.invalidateQueries({ queryKey: B }),\n    ]),",
    "onSuccess: async () => {\n    await queryClient.invalidateQueries({ queryKey: K });\n  },",
    "onSettled: async () => {\n    await Promise.all([queryClient.invalidateQueries({ queryKey: K })]);\n  },",
    "onSettled: async () => { await Promise.all([queryClient.invalidateQueries(...)]); }",
    "onSuccess: () => {\n    queryClient.removeQueries({ queryKey: D });\n    return queryClient.invalidateQueries({ queryKey: K });\n  },",
    "onSuccess: () => {\n    return Promise.all([qc.invalidateQueries(a), qc.invalidateQueries(b)]);\n  },",
    "onSuccess: () => {\n    return (\n      queryClient\n        .invalidateQueries({ queryKey: K })\n    );\n  },",
    "onSuccess: async function () {\n    await qc.invalidateQueries({ queryKey: K });\n  },",
  ])("catches %s", (callback) => {
    expect(offences(wrap(callback))).toHaveLength(1);
  });

  it.each([
    "onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: K }),",
    "onSettled: () =>\n    readAgainWithoutWaiting(queryClient, { queryKey: K }),",
    "onSuccess: () => void queryClient.invalidateQueries({ queryKey: K }),",
    "onSuccess: () => {\n    void queryClient.invalidateQueries({ queryKey: K });\n  },",
    "onSuccess: () => {\n    queryClient.invalidateQueries({ queryKey: K });\n  },",
    "onSuccess: () => { queryClient.invalidateQueries({ queryKey: K }); },",
    "onSettled: async () => {\n    await Promise.all([fetchSomething()]);\n    queryClient.invalidateQueries({ queryKey: K });\n  },",
    "onSuccess: (data) => {\n    queryClient.setQueryData(K, data);\n    return data;\n  },",
    "onError: (err) => toast.error(errorDetail(err, \"Failed to invalidateQueries\")),",
    "onSuccess: () => {\n    // return queryClient.invalidateQueries() was the old shape\n    readAgainWithoutWaiting(queryClient, { queryKey: K });\n  },",
  ])("lets %s through", (callback) => {
    expect(offences(wrap(callback))).toEqual([]);
  });

  it("reports each offending callback once, at its own line, and only that one", () => {
    const text = [
      "export function useA() {",
      "  return useMutation({",
      "    mutationFn: a,",
      "    onSuccess: () => readAgainWithoutWaiting(queryClient, { queryKey: K }),",
      "    onSettled: async () => {",
      "      await Promise.all([queryClient.invalidateQueries({ queryKey: K })]);",
      "    },",
      "  });",
      "}",
    ].join("\n");
    expect(offences(text)).toEqual([`5: an await of a read: onSettled: async () => {`]);
  });
});
