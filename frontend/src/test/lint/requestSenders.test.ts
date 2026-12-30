import { describe, expect, it } from "vitest";

/**
 * Every request the app sends goes through the one rule of `src/api/client.ts`
 * (IAM-UI-2), or is in the short table below with the reason it needs none or
 * how it applies the rule itself. A new sender fails here until it is read.
 *
 * It reads `src/` as text, comments left out, and finds:
 *
 * 1. a request sent by other means than `apiClient`: `fetch(` (also on `window`,
 *    `globalThis`, or `self`), `axios(` and `axios.` with any member but the
 *    three that send nothing (`SENDS_NOTHING`), `XMLHttpRequest`, `EventSource`,
 *    and `WebSocket` after `new`, and `sendBeacon(`;
 * 2. an import of axios, by any name or at run time, in a file that is not
 *    listed for it;
 * 3. a wait on the query cache, which ends when the account changes:
 *    `.fetchQuery(`, `.fetchInfiniteQuery(`, and `.ensureQueryData(` anywhere,
 *    and an awaited or handed on `.refetch(`. Each stands inside
 *    `forTheAccountSignedIn(`, whose text opens at most three lines above it.
 *
 * What it does not see: `fetch` kept under another name; a client derived with
 * `apiClient.create()`; a page opened with `window.open` or a link; an awaited
 * `invalidateQueries` or `refetchQueries`; and a wait of another kind that
 * outlives a dropped request (a time limit raced with it).
 */
const sources = import.meta.glob<string>(["/src/**/*.ts", "/src/**/*.tsx", "!/src/test/**"], {
  query: "?raw",
  import: "default",
  eager: true,
});

const withoutComments = (text: string) =>
  text
    .replace(/\/\*[\s\S]*?\*\//g, (comment) => comment.replace(/[^\n]/g, " "))
    .replace(/(^|\s)\/\/.*$/gm, "$1");

const SENDS_NOTHING = "isAxiosError|isCancel|CanceledError";
const SENDER = new RegExp(
  [
    "(?:(?<![\\w.])|\\b(?:window|globalThis|self)\\.)fetch\\(",
    "(?<![\\w.])axios(?:\\(|\\.(?!(?:" + SENDS_NOTHING + ")\\b))",
    "\\bnew (?:(?:window|globalThis|self)\\.)?(?:XMLHttpRequest|EventSource|WebSocket)\\b",
    "\\bsendBeacon\\(",
  ].join("|"),
  "g",
);
const AXIOS_IMPORT = /\bfrom [\x22\x27]axios[\x22\x27]|\bimport\(\s*[\x22\x27]axios[\x22\x27]/;
/** The files that import axios: the two clients, and those that take only its error class or types. */
const AXIOS_IMPORTERS: readonly string[] = [
  "/src/api/answerGuard.ts",
  "/src/api/boundWrites.ts",
  "/src/api/client.ts",
  "/src/api/clientTimeout.ts",
  "/src/api/config.ts",
  "/src/api/reservations.ts",
  "/src/api/sendAsBuilt.ts",
  "/src/api/topologies.ts",
  "/src/components/reservations/ReservationInventoryTab.tsx",
  "/src/components/topology-editor/AIDialog.tsx",
  "/src/hooks/useForkVersionPreview.ts",
  "/src/lib/errors.ts",
  "/src/pages/DevicePage.tsx",
  "/src/pages/TemplateEditorPage.tsx",
  "/src/pages/TopologyEditorPage.tsx",
];

/** Each file with a sender of its own, how many, and how the rule holds there. */
const SENDERS: Record<string, { count: number; why: string }> = {
  "/src/api/client.ts": {
    count: 3,
    why: "the client itself; the refresh and the revocation, which carry a refresh token and no access token",
  },
  "/src/api/config.ts": { count: 1, why: "the config service's own token, which is no account's" },
  "/src/api/ai.ts": { count: 1, why: "the assistant's stream, which applies the rule itself" },
};

const code = Object.entries(sources).map(([path, text]) => ({ path, text: withoutComments(text) }));

describe("every sender of a request is known", () => {
  it("only the listed files send a request by other means than apiClient", () => {
    const found = Object.fromEntries(
      code
        .map(({ path, text }) => [path, [...text.matchAll(SENDER)].length] as const)
        .filter(([, count]) => count > 0),
    );
    expect(found).toEqual(
      Object.fromEntries(Object.entries(SENDERS).map(([path, { count }]) => [path, count])),
    );
  });

  it("only the listed files import axios", () => {
    expect(code.filter(({ text }) => AXIOS_IMPORT.test(text)).map(({ path }) => path).sort()).toEqual(
      AXIOS_IMPORTERS,
    );
  });

  it("every wait on a read through the query cache belongs to the account that began it", () => {
    const waits = code.flatMap(({ path, text }) => {
      const lines = text.split("\n");
      return lines.flatMap((line, i) =>
        /\.(?:fetchQuery|fetchInfiniteQuery|ensureQueryData)\(|(?:await|return|=>)\s[^;]*\.refetch\(/.test(line) && !/void [\w.]*refetch\(/.test(line)
          ? [{ at: `${path}: ${line.trim()}`, bound: lines.slice(Math.max(0, i - 3), i + 1).join("\n").includes("forTheAccountSignedIn(") }]
          : [],
      );
    });
    expect(waits.length).toBeGreaterThanOrEqual(4);
    expect(waits.filter((wait) => !wait.bound)).toEqual([]);
  });

  it("the patterns find each kind of sender", () => {
    for (const line of [
      'await fetch("/x")',
      'axios.post("/x")',
      "axios.create({})",
      "new EventSource(url)",
      "new XMLHttpRequest()",
      "new WebSocket(url)",
      "navigator.sendBeacon(url)",
      'window.fetch("/x")',
      'axios({ url: "/x" })',
      'axios.postForm("/x", {})',
    ]) {
      expect([...line.matchAll(SENDER)], line).toHaveLength(1);
    }
    for (const line of ["listQuery.refetch()", "apiClient.get(url)", "query.fetch()", "prefetch(x)", "axios.isAxiosError(e)"]) {
      expect([...line.matchAll(SENDER)], line).toHaveLength(0);
    }
  });
});
