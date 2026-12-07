import { describe, expect, it } from "vitest";

/**
 * The guard for issue #1799's rule (CONVENTIONS, Frontend): a mutation hook
 * never makes its caller wait for a list read. TanStack Query waits for a
 * promise `mutationFn` returns, and for one `onSuccess`, `onError`, or
 * `onSettled` returns, before `mutateAsync` resolves or rejects, so every
 * file under `src/api/` (where every `useMutation` in the app is) is read as
 * text with its comments, strings, template literals, and regular expression
 * literals blanked, each `mutationFn:`, `onSuccess:`, `onError:`, and
 * `onSettled:` property, its key quoted or not, is taken whole, from its colon to the comma or
 * brace that ends it (line breaks included, a type argument list such as
 * `Map<string, number>` or `<T,>` skipped whole), and the file fails here
 * when one of them:
 *
 * - is an arrow whose expression body holds a call of `invalidateQueries`,
 *   `refetchQueries`, or `resetQueries` outside any function nested in it
 *   (`() => queryClient.invalidateQueries(...)`, the body on the next line or
 *   not, `() => Promise.all([qc.invalidateQueries(a)])`, or
 *   `() => void 0 || qc.invalidateQueries()`), unless the body is `void`
 *   followed by an expression with no operator outside brackets
 *   (`() => void qc.invalidateQueries(...)`);
 * - holds, outside any nested function, a `return` or an `await` whose
 *   expression, up to the `;` that ends it, holds one of those calls outside
 *   any function nested in it (`return Promise.all([qc.invalidateQueries(a)])`,
 *   `await queryClient.invalidateQueries(...)`, and so `mutationFn: async
 *   (id) => { await remove(id); await qc.invalidateQueries(...); }`);
 * - holds one of those calls inside a function nested in such a body or
 *   expression that also names a waiter: `Promise.all`, `Promise.allSettled`,
 *   `Promise.any`, `Promise.race`, or a chained `.then`, `.catch`, or
 *   `.finally` (`() => Promise.all(ids.map((id) => qc.invalidateQueries(...)))`,
 *   `(id) => remove(id).then(() => qc.invalidateQueries(...))`).
 *
 * A read inside a nested function that nothing waits for passes
 * (`(_d, ids) => ids.forEach((id) => qc.invalidateQueries(...))`,
 * `() => setTimeout(() => qc.invalidateQueries(...), 0)`), as does the
 * follow-up read through `readAgainWithoutWaiting`, or as a statement that
 * is not returned or awaited (`void queryClient.invalidateQueries(...)`, or
 * the call as a statement in a block body).
 *
 * What it misses: a callback given by name (`onSuccess: handleSuccess`,
 * `mutationFn: deleteSecret`) or built elsewhere; the read returned through
 * a variable or a helper of another name (`const p = qc.invalidateQueries();
 * return p;`, or a function that returns the promise and is called as an
 * expression body); a `fetchQuery` or `ensureQueryData` returned or awaited;
 * a nested function's read handed to something else that waits for it
 * (`new Promise((done) => done(qc.invalidateQueries()))`, a helper of its
 * own); a type argument list that holds a bracket, an
 * operator, or an arrow (`(): Promise<() => void> =>`), which is read as code
 * and can hide the read; and a callback passed to `mutate` or `mutateAsync`
 * at a call site. What it wrongly reports: a nested function's read that
 * nothing waits for, in an expression body or a returned or awaited
 * expression that also names a waiter for something else
 * (`() => Promise.all(xs).then(() => ids.forEach((id) =>
 * qc.invalidateQueries()))`, or `() => remove().then(() => {
 * qc.invalidateQueries(); })`, whose read is a statement). What it misreads:
 * a string that is exactly a callback's name followed by a colon outside a
 * key (`x ? "onSuccess" : y`), which it judges as a callback; and a `/` that
 * starts a regular
 * expression right after a `)`, a `]`, or a name that is not one of the
 * keywords it lists (`if (x) /'/.test(s)`), which it reads as a division,
 * so a quote inside it blanks what follows as a string would, up to the next
 * quote: a read there is missed. The
 * behavior tests in `refetchWait.test.tsx` and `removalPages.test.tsx` pin
 * the timing for the hooks they drive.
 */

const READ_CALL = /\b(?:invalidateQueries|refetchQueries|resetQueries)\s*\(/g;
// What waits for a promise a nested function returns: the four combinators, and a chained callback.
const WAITER = /\bPromise\s*\.\s*(?:all|allSettled|any|race)\s*\(|\.\s*(?:then|catch|finally)\s*\(/;
const CALLBACK = /\b(?:on(?:Success|Error|Settled)|mutationFn)\s*:/g;
// A string holding exactly a callback's name: as a quoted key it is judged like a bare one.
const QUOTED_KEY = /^(?:on(?:Success|Error|Settled)|mutationFn)$/;
const OPEN = "([{";
const CLOSE = ")]}";
// A `/` after one of these (or at the start) starts a regular expression.
const REGEX_AFTER_CHAR = "(,=:[!&|?{};+-*%<>~^";
const REGEX_AFTER_WORD = /\b(?:return|typeof|void|case|in|of|await|throw|else|yield|delete|new|instanceof|do)$/;

/**
 * The text with every comment, and the inside of every string, template
 * literal, and regular expression literal, blanked to spaces (line breaks
 * kept, so offsets and line numbers still match): a word, a bracket, or a
 * quote there is never read as code. A string or template literal that holds
 * exactly a callback's name (`"onSuccess"`) keeps the name and loses only its
 * quotes, so a quoted key is judged as a bare one.
 */
function blankLiterals(text: string): string {
  const out = text.split("");
  const blank = (from: number, to: number) => {
    for (let k = from; k < to && k < out.length; k += 1) if (out[k] !== "\n") out[k] = " ";
  };
  const startsRegex = (i: number): boolean => {
    let k = i - 1;
    while (k >= 0 && /\s/.test(out[k])) k -= 1;
    if (k < 0) return true;
    if (REGEX_AFTER_CHAR.includes(out[k])) return true;
    return REGEX_AFTER_WORD.test(out.slice(Math.max(0, k - 9), k + 1).join(""));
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
    } else if (c === "/" && startsRegex(i)) {
      let j = i + 1;
      let inClass = false;
      while (j < text.length && text[j] !== "\n" && (inClass || text[j] !== "/")) {
        if (text[j] === "\\") j += 1;
        else if (text[j] === "[") inClass = true;
        else if (text[j] === "]") inClass = false;
        j += 1;
      }
      if (j >= text.length || text[j] === "\n") {
        i += 1; // not a regular expression after all: division
      } else {
        blank(i + 1, j);
        i = j + 1;
      }
    } else if (c === '"' || c === "'" || c === "`") {
      let j = i + 1;
      while (j < text.length && text[j] !== c) j += text[j] === "\\" ? 2 : 1;
      // A quoted callback key (`"onSuccess":`) keeps its name, only the quotes go.
      if (QUOTED_KEY.test(text.slice(i + 1, j))) out[i] = out[j] = " ";
      else blank(i + 1, j);
      i = j + 1;
    } else {
      i += 1;
    }
  }
  return out.join("");
}

/**
 * Where a type argument list that opens at `code[i]` (a `<`) ends, just past
 * its `>`, or -1 when the `<` is an operator. A list opens right after a
 * name with no space between (`Map<`), or after `:`, `(`, `,`, or `=` and
 * spaces (`: <T,>(`), and holds only names, spaces, commas, dots, square
 * brackets, `|`, `&`, `?`, and nested lists.
 */
function typeArgumentsEnd(code: string, i: number): number {
  let k = i - 1;
  const tight = k >= 0 && /[\w$]/.test(code[k]);
  while (k >= 0 && /\s/.test(code[k])) k -= 1;
  if (!tight && !(k < 0 || ":(,=".includes(code[k]))) return -1;
  let depth = 0;
  for (let j = i; j < code.length; j += 1) {
    const c = code[j];
    if (c === "<") depth += 1;
    else if (c === ">") {
      depth -= 1;
      if (depth === 0) return j + 1;
    } else if (!/[\w$\s,.[\]|&?]/.test(c)) return -1;
  }
  return -1;
}

/**
 * The end of the expression that starts at `start` in blanked code: the
 * first character of `stopAt` at its own depth (an opening bracket among
 * them included), or the bracket that closes the construct around it. A type
 * argument list is skipped whole.
 */
function expressionEnd(code: string, start: number, stopAt: string): number {
  let depth = 0;
  for (let i = start; i < code.length; i += 1) {
    const c = code[i];
    if (depth === 0 && stopAt.includes(c)) return i;
    if (c === "<") {
      const end = typeArgumentsEnd(code, i);
      if (end !== -1) i = end - 1;
    } else if (OPEN.includes(c)) depth += 1;
    else if (CLOSE.includes(c)) {
      if (depth === 0) return i;
      depth -= 1;
    }
  }
  return code.length;
}

/** The index just past the bracket that closes the one opening at `open`. */
function closingEnd(code: string, open: number): number {
  return expressionEnd(code, open + 1, "") + 1;
}

/** Where the callback's own body starts, and whether it is an expression (an arrow with no block). */
function ownBody(callback: string): { start: number; expression: boolean } | null {
  const fn = /^\s*(?:async\s+)?function\b/.exec(callback);
  if (fn) {
    const brace = expressionEnd(callback, fn[0].length, "{");
    return callback[brace] === "{" ? { start: brace, expression: false } : null;
  }
  const arrow = expressionEnd(callback, 0, "=");
  if (callback.slice(arrow, arrow + 2) !== "=>") return null;
  let start = arrow + 2;
  while (start < callback.length && /\s/.test(callback[start])) start += 1;
  return { start, expression: callback[start] !== "{" };
}

/** The [start, end) spans of every function nested in `code` from `from` on. */
function nestedSpans(code: string, from: number): [number, number][] {
  const spans: [number, number][] = [];
  const marker = /=>|\bfunction\b/g;
  marker.lastIndex = from;
  for (let m = marker.exec(code); m; m = marker.exec(code)) {
    if (m[0] === "=>") {
      let start = m.index + 2;
      while (start < code.length && /\s/.test(code[start])) start += 1;
      spans.push([m.index, code[start] === "{" ? closingEnd(code, start) : expressionEnd(code, start, ",;")]);
    } else {
      const brace = code.indexOf("{", m.index);
      if (brace !== -1) spans.push([m.index, closingEnd(code, brace)]);
    }
  }
  return spans;
}

/** Whether the code from `from` to `to` waits for a read in it (see the rules above). */
function waitsForRead(code: string, from: number, to: number, spans: [number, number][]): boolean {
  const text = code.slice(from, to);
  READ_CALL.lastIndex = 0;
  for (let m = READ_CALL.exec(text); m; m = READ_CALL.exec(text)) {
    const at = from + m.index;
    const nested = spans.some(([s, e]) => s >= from && at > s && at < e);
    if (!nested || WAITER.test(text)) return true;
  }
  return false;
}

/** `void` followed by an expression with no operator outside brackets. */
function voidStatement(body: string): boolean {
  if (!/^void\b/.test(body)) return false;
  let depth = 0;
  for (const c of body.slice(4)) {
    if (OPEN.includes(c)) depth += 1;
    else if (CLOSE.includes(c)) depth -= 1;
    else if (depth === 0 && "|&?:,+-*/%<>=".includes(c)) return false;
  }
  return true;
}

/** Why the callback makes the caller wait for a read, or null. */
function offence(callback: string): string | null {
  const body = ownBody(callback);
  if (!body) return null;
  const spans = nestedSpans(callback, body.start);
  if (body.expression) {
    const text = callback.slice(body.start);
    if (!voidStatement(text) && waitsForRead(callback, body.start, callback.length, spans)) {
      return "an arrow returns a read";
    }
    return null;
  }
  const token = /\b(?:return|await)\b/g;
  token.lastIndex = body.start;
  for (let m = token.exec(callback); m; m = token.exec(callback)) {
    if (spans.some(([s, e]) => m!.index > s && m!.index < e)) continue;
    const end = expressionEnd(callback, m.index + m[0].length, ";");
    if (waitsForRead(callback, m.index, end, spans)) {
      return m[0] === "await" ? "an await of a read" : "a return holds a read";
    }
  }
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

  it("finds the callbacks it judges: every mutationFn, onSuccess, onError, and onSettled in src/api", () => {
    const count = (re: RegExp) =>
      Object.values(sources).reduce((n, text) => n + (blankLiterals(text).match(re)?.length ?? 0), 0);
    // Every mention in code is a property the scan judges: a callback written
    // another way (a method, `onSuccess(data) {`) fails here.
    expect(count(/\b(?:on(?:Success|Error|Settled)|mutationFn)\b/g)).toBe(
      count(/\b(?:on(?:Success|Error|Settled)|mutationFn)\s*:/g),
    );
    expect(count(/\bon(?:Success|Error|Settled)\s*:/g)).toBeGreaterThan(80);
    expect(count(/\bmutationFn\s*:/g)).toBeGreaterThan(80);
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
    // A read the mutation itself waits for.
    "mutationFn: async (id: string) => {\n    await remove(id);\n    await qc.invalidateQueries({ queryKey: K });\n  },",
    "mutationFn: (id: string) => remove(id).then(() => qc.invalidateQueries({ queryKey: K })),",
    // A type argument list with a comma is skipped whole, not cut at its comma.
    "onSuccess: <T,>(d: T) => qc.invalidateQueries({ queryKey: [d] }),",
    "onSettled: (): Promise<Record<string, void>> => qc.invalidateQueries({ queryKey: K }),",
    "onSuccess: (d): Map<string, number> =>\n    qc.invalidateQueries({ queryKey: [d] }),",
    // A regular expression holding a quote is blanked as a literal, not read as a string's start.
    "onError: (err) => /'/.test(String(err)) || qc.invalidateQueries({ queryKey: K }),",
    "onError: (err) => {\n    if (/[\"']/.test(String(err))) return qc.invalidateQueries({ queryKey: K });\n  },",
    // `void` that does not end the expression: `(void 0) || read` is the read.
    "onSuccess: () => void 0 || qc.invalidateQueries({ queryKey: K }),",
    "onSuccess: () => void qc.removeQueries({ queryKey: D }) ?? qc.invalidateQueries({ queryKey: K }),",
    // A nested function's read that a Promise combinator waits for.
    "onSuccess: (_d, ids) => Promise.all(ids.map((id) => qc.invalidateQueries({ queryKey: [id] }))),",
    "onSettled: async (_d, _e, ids) => {\n    await Promise.allSettled(ids.map((id) => qc.invalidateQueries({ queryKey: [id] })));\n  },",
    "onSuccess: async () => {\n    await Promise.resolve().then(() => qc.invalidateQueries({ queryKey: K }));\n  },",
    "\"onSuccess\": () => {\n    return qc.invalidateQueries({ queryKey: K });\n  },",
    "'onSettled': async () => {\n    await qc.invalidateQueries({ queryKey: K });\n  },",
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
    // A nested function's read that nothing waits for.
    "onSuccess: (_d, ids) => ids.forEach((id) => qc.invalidateQueries({ queryKey: [id] })),",
    "onSuccess: () => setTimeout(() => qc.invalidateQueries({ queryKey: K }), 0),",
    "onSuccess: (_d, ids) => {\n    ids.forEach((id) => {\n      return qc.invalidateQueries({ queryKey: [id] });\n    });\n  },",
    "onSuccess: () => {\n    setTimeout(async () => {\n      await qc.invalidateQueries({ queryKey: K });\n    }, 0);\n  },",
    // A mutationFn that sends its request and nothing else.
    "mutationFn: (id: string) => remove(id),",
    "mutationFn: async (id: string) => {\n    const { data } = await apiClient.delete(`/x/${id}`);\n    return data;\n  },",
    "mutationFn: ({ ids }: { ids: string[] }) => Promise.allSettled(ids.map((id) => remove(id))),",
    // Types with commas, and a regular expression with a quote, that hold no read.
    "onSuccess: <T,>(d: T): Map<string, T> => new Map([[\"k\", d]]),",
    "onError: (err) => toast.error(/'/.test(String(err)) ? \"quoted\" : \"plain\"),",
    "onSuccess: () => void qc.invalidateQueries({ queryKey: K }).then(() => undefined),",
  ])("lets %s through", (callback) => {
    expect(offences(wrap(callback))).toEqual([]);
  });

  // The limits the docstring states, pinned so it stays exactly true.
  it.each([
    ["a callback given by name", "onSuccess: handleSuccess,"],
    ["a read through a variable", "onSuccess: () => {\n    const p = qc.invalidateQueries({ queryKey: K });\n    return p;\n  },"],
    ["a returned fetchQuery", "onSuccess: () => qc.fetchQuery({ queryKey: K, queryFn: f }),"],
    [
      "a nested read handed to something else that waits for it",
      "onSuccess: () => new Promise((done) => done(qc.invalidateQueries({ queryKey: K }))),",
    ],
    ["a type argument list holding an arrow", "onSuccess: (): Promise<() => void> => qc.invalidateQueries({ queryKey: K }),"],
    [
      "a regular expression with a quote after a `)`",
      "onSuccess: () => {\n    if (x) /'/.test(s);\n    return qc.invalidateQueries({ queryKey: K }); // '\n  },",
    ],
  ])("misses %s, as the docstring says", (_what, callback) => {
    expect(offences(wrap(callback))).toEqual([]);
  });

  it.each([
    "onSuccess: () => Promise.all(xs).then(() => ids.forEach((id) => qc.invalidateQueries({ queryKey: [id] }))),",
    "onSuccess: () => remove().then(() => {\n    qc.invalidateQueries({ queryKey: K });\n  }),",
  ])("wrongly reports a nested read nothing waits for beside a waiter, as the docstring says: %s", (callback) => {
    expect(offences(wrap(callback))).toHaveLength(1);
  });

  it("misreads a string that is exactly a callback's name before a colon outside a key, as the docstring says", () => {
    const callback = 'onError: (e) => void (e ? "onSuccess" : () => qc.invalidateQueries({ queryKey: K })),';
    // Reported as the string's "callback", not as the onError that holds it.
    expect(offences(wrap(callback))).toEqual(['3: an arrow returns a read: onSuccess" : () => qc.invalidateQueries({ queryKey: K })']);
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
