// @vitest-environment node
import * as ts from "typescript";
import { beforeAll, describe, expect, it } from "vitest";
import { droppedFailures, type DroppedFailure } from "./failedReadScan";

/**
 * No screen drops whether a read failed (CONVENTIONS, "Load failures"): a place
 * that takes what a query answered also takes whether it failed, or hands the
 * whole query on to something that does. A read whose failure is dropped shows
 * "none", "0", or a wait that never ends (issues #2398, #2399, #2400). The fix is
 * `loadState` with `LoadError` and `LoadErrorNotice`, or `ReadFailure`, which is
 * both for one part of a screen.
 *
 * `failedReadScan.ts` says exactly what a read, a place, and a failure are. It
 * reads every file under `src/` but `src/test/`, with the project's own types.
 * `ALLOWED` names the places that may drop it, each with its reason; a place not
 * in it fails, a second place under an entry's name fails, and an entry whose place
 * is gone fails. The list may only shrink (`ALLOWED_AT_MOST`). No test can tell a
 * change that raises the number together with the list: both are the reviewer's to
 * watch.
 *
 * What it does not see:
 * - what a place DOES with the failure it takes: `isError` read and then ignored,
 *   shown without a Retry, or judged before the data that is still there;
 * - a read under other names: a hook that answers `{ ports, loadError }` is
 *   checked inside, where it reads its queries, and its callers are not, and a
 *   value a query filled and a store or a prop then carries (the signed-in
 *   account of `authStore`, a map of names) is no read any more;
 * - a read cast to `any`, or to a type without `isError`, or handed whole to a part
 *   whose type has none, where nothing else is taken from it;
 * - a request sent without a query (an effect, a click, `fetchQuery`), and an
 *   answer taken from the query cache (`getQueryData`);
 * - an answer of the wrong shape that is not judged (`isValid` of `loadState`).
 */
const ALLOWED: Record<string, string> = {
  "/src/pages/LoginPage.tsx: useConfigStatus()":
    "the form is closed only by an answer that says HERD is not configured (IAM-UI-9); a failed read must not keep anyone from signing in",
  "/src/components/devices/EmptyLabNote.tsx: devices":
    "the note shows only when both lists answered empty, so a failure shows nothing and claims nothing; the page's own list says when it failed",
  "/src/components/devices/EmptyLabNote.tsx: templates": "the same note",
  "/src/components/reservations/CreateReservationModal.tsx: useAIStatus()":
    "only whether a category is suggested, which never disturbs a create (AI-UI-15)",
  "/src/components/topology-editor/AIDialog.tsx: useAIStatus()":
    "the dialog opens only from the Use AI button, which an answered status draws; without the bounds the service judges the window itself",
  "/src/components/reservations/ReservationWiringTab.tsx: useAllDeviceNames()":
    "names a switch only where the row has none, and says the name is unavailable otherwise (WIRE-STATUS-13)",
  "/src/pages/ReservationsPage.tsx: useAllDeviceNames()":
    "handed to the reservation dialog, whose useDeviceNames asks for each name the map lacks and says when it cannot be had",
  "/src/components/admin/connections/SharingDialog.tsx: reservationQueries":
    "a reservation that could not be read is named by its short id, by decision (TOPO-SHARE-15)",
  "/src/components/admin/connections/MultiConnectDialog.tsx: useDeviceConnections(deviceA?.id)":
    "the read usePortAvailability makes too, whose failure closes the dialog's columns and Confirm (connectionsUnknown)",
};
const ALLOWED_AT_MOST = 9;
const SHOW_IT =
  "a read's failure is dropped: show it with ReadFailure, or loadState with LoadError and LoadErrorNotice (CONVENTIONS, Load failures), or add an entry to ALLOWED with its reason";
const ONLY_FEWER = "ALLOWED may only shrink: lower ALLOWED_AT_MOST with an entry taken out, and raise it only if a review agrees to the new entry";

// A variable base keeps Vite from rewriting `new URL(..., import.meta.url)`
// into an asset import (the same trick as apiTypeDrift.test.ts).
const HERE = import.meta.url;
const ROOT = decodeURIComponent(new URL("../../../", HERE).pathname).replace(/\/$/, "");

function projectOptions(): ts.CompilerOptions {
  const config = ts.readConfigFile(ROOT + "/tsconfig.json", (path) => ts.sys.readFile(path));
  if (config.error) throw new Error(ts.flattenDiagnosticMessageText(config.error.messageText, "\n"));
  return ts.parseJsonConfigFileContent(config.config, ts.sys, ROOT).options;
}

const place = ({ file, read }: DroppedFailure) => `${file}: ${read}`;

describe("a read's failure is never dropped", () => {
  it("every place takes it, hands the read on, or is allowed by name", () => {
    const files = ts.sys
      .readDirectory(ROOT + "/src", [".ts", ".tsx"])
      .filter((file) => !file.startsWith(ROOT + "/src/test/") && !file.endsWith(".d.ts"));
    expect(files.length).toBeGreaterThan(200);
    const program = ts.createProgram(
      [...files, ROOT + "/src/vite-env.d.ts"],
      projectOptions(),
    );
    const found = droppedFailures(program, ROOT, files);
    const names = found.map(place);
    // An entry allows one place: a second one of the same name is reported too.
    const unlisted = found
      .filter((_at, i) => !(names[i] in ALLOWED) || names.indexOf(names[i]) !== i)
      .map((at) => `${at.file}:${at.line} takes ${at.takes.join(", ")} of ${at.read} and not whether it failed`);
    expect(unlisted, SHOW_IT).toEqual([]);
    expect(names.sort(), "an entry of ALLOWED has no such place any more: take it out and lower ALLOWED_AT_MOST").toEqual(
      Object.keys(ALLOWED).sort(),
    );
  }, 120_000);

  it("the allowed places may only become fewer, and each says why", () => {
    expect(Object.keys(ALLOWED), ONLY_FEWER).toHaveLength(ALLOWED_AT_MOST);
    for (const reason of Object.values(ALLOWED)) expect(reason.trim()).not.toBe("");
  });
});

/** What each snippet is written into: the real hooks' types, one helper that sees a failure, one that cannot. */
const PRELUDE = `
import { useMemo, useEffect } from "react";
import { useQuery, useQueries, useMutation, type UseQueryResult } from "@tanstack/react-query";
import { loadState } from "@/lib/loadState";
const useList = () => useQuery({ queryKey: ["l"], queryFn: async () => ["a"] });
const useLists = () => useQueries({ queries: [1, 2].map((n) => ({ queryKey: [n], queryFn: async () => ["a"] })) });
const useSend = () => useMutation({ mutationFn: async () => ["a"] });
declare function show(value: unknown): null;
declare function Rows(props: { query: UseQueryResult<string[]> }): null;
declare function Blind(props: { query: { data: string[] | undefined } }): null;
`;

/** [what it is, the snippet, the reads it is reported for]. */
const REPORTED: [string, string, string[]][] = [
  ["the data alone", "function C() { const { data } = useList(); return show(data); }", ["useList()"]],
  ["the data renamed", "function C() { const { data: rows = [] } = useList(); return show(rows); }", ["useList()"]],
  ["the data and the wait", "function C() { const { data, isLoading } = useList(); return show([data, isLoading]); }", ["useList()"]],
  ["isSuccess, one value for loading and failed", "function C() { const { data, isSuccess } = useList(); return show([data, isSuccess]); }", ["useList()"]],
  ["the wait alone", "function C() { const { isPending } = useList(); return show(isPending); }", ["useList()"]],
  ["a named query read for its data", "function C() { const q = useList(); return show(q.data); }", ["q"]],
  ["a member under a string key", 'function C() { const q = useList(); return show(q["data"]); }', ["q"]],
  ["a named query destructured", "function C() { const q = useList(); const { data } = q; return show(data); }", ["q"]],
  ["a query with no name", "function C() { return show(useList().data); }", ["useList()"]],
  ["a query in a dependency list", "function C() { const q = useList(); useEffect(() => { show(q.data); }, [q]); return null; }", ["q"]],
  ["a query tested for being there", "function C() { const q = useList(); return q ? show(q.data) : null; }", ["q"]],
  ["a query negated", "function C() { const q = useList(); return !q ? null : show(q.data); }", ["q"]],
  ["a query in an if", "function C() { const q = useList(); if (q) return show(q.data); return null; }", ["q"]],
  ["a query voided", "function C() { const q = useList(); void q; return show(q.data); }", ["q"]],
  ["a query before an &&", "function C() { const q = useList(); return q && show(q.data); }", ["q"]],
  ["a whole query logged", "function C() { const q = useList(); console.log(q); return show(q.data); }", ["q"]],
  ["a query handed to a part that cannot see a failure, beside its data", "function C() { const q = useList(); return <><Blind query={q} />{q.data}</>; }", ["q"]],
  ["a prop that is a query", "function C({ query }: { query: UseQueryResult<string[]> }) { return show(query.data); }", ["query"]],
  ["a helper's slice of a query", "function f(read: { data?: string[]; isError: boolean }) { return read.data ?? []; } show(f);", ["read"]],
  ["a list of queries mapped to its data", "function C() { const qs = useLists(); return show(qs.map((q) => q.data)); }", ["qs"]],
  ["a list of queries, destructured in the callback", "function C() { const qs = useLists(); return show(qs.map(({ data }) => data)); }", ["qs"]],
  ["one query of a list", "function C() { const qs = useLists(); return show(qs[0]?.data); }", ["qs"]],
  ["a wrapper that keeps the data alone", "function useNames() { const q = useList(); return { names: q.data ?? [] }; } show(useNames);", ["q"]],
  ["a wrapper that hands the query on, at its caller", "const useWrapped = () => { const q = useList(); return { ...q, extra: 1 }; }; function C() { const { data } = useWrapped(); return show(data); }", ["useWrapped()"]],
  ["a query whose type is a parameter", "function f<Q extends UseQueryResult<string[]>>(query: Q) { return query.data; } show(f);", ["query"]],
  ["queries combined to their data", "function C() { return show(useQueries({ queries: [{ queryKey: [1], queryFn: async () => 1 }], combine: (results) => results.map((r) => r.data) })); }", ["results"]],
  ["a query kept in an object and read there", "function C() { const all = { q: useList() }; return show(all.q.data); }", ["all.q"]],
  ["a query under a second name", "function C() { const q = useList(); const again = q; return show(again.data); }", ["again"]],
  ["one of two queries, chosen", "function C({ first }: { first: boolean }) { const a = useList(); const b = useList(); const { data } = first ? a : b; return show(data); }", ["first ? a : b"]],
  ["a failed refresh alone", "function C() { const { data, isRefetchError } = useList(); return show([data, isRefetchError]); }", ["useList()"]],
  ["a query taken apart where a prop is", "function C({ q: { data } }: { q: UseQueryResult<string[]> }) { return show(data); }", ["{ data }"]],
  ["one of two queries", "function C() { const a = useList(); const b = useList(); return show([a.data, a.isError, b.data]); }", ["b"]],
  ["the failure of a query of the same name elsewhere", "function A() { const q = useList(); return show(q.isError); } function C() { const q = useList(); return show([A, q.data]); }", ["q"]],
];

const PASSED: [string, string][] = [
  ["isError beside the data", "function C() { const { data, isError } = useList(); return show([data, isError]); }"],
  ["the reason", "function C() { const q = useList(); return show([q.data, q.error]); }"],
  ["the status", 'function C() { const q = useList(); return show([q.data, q.status === "error"]); }'],
  ["a first read that failed", "function C() { const { data, isLoadingError } = useList(); return show([data, isLoadingError]); }"],
  ["a query whose type is a parameter, handed on", "function f<Q extends UseQueryResult<string[]>>(query: Q) { return [query.data, loadState(query)]; } show(f);"],
  ["loadState", "function C() { const q = useList(); return show([q.data, loadState(q)]); }"],
  ["the whole query to a part that sees a failure", "function C() { const q = useList(); return <><Rows query={q} />{q.data}</>; }"],
  ["the query destructured in one place and judged in another", "function C() { const q = useList(); const { data } = q; return show([data, loadState(q)]); }"],
  ["a rest that holds it", "function C() { const { data, ...rest } = useList(); return show([data, rest.isError]); }"],
  ["a wrapper that returns the query", "function useOne() { const q = useList(); show(q.data); return q; } show(useOne);"],
  ["a wrapper that spreads the query", "function useOne() { const q = useList(); return { ...q, first: q.data?.[0] }; } show(useOne);"],
  ["Retry alone", "function C() { const { refetch, isFetching } = useList(); return show([refetch, isFetching]); }"],
  ["a list whose failures another callback takes", "function C() { const qs = useLists(); return show([qs.map((q) => q.data), qs.some((q) => q.isError)]); }"],
  ["a mutation", "function C() { const { data, isPending } = useSend(); return show([data, isPending]); }"],
  ["a query kept through a memo", "function C() { const q = useList(); return useMemo(() => show([q.data, q.isError]), [q]); }"],
  ["a value that is no read", "function f(page: { data: string[] }) { return page.data; } show(f);"],
];

/** What the header says the scan does not see. */
const NOT_SEEN: [string, string][] = [
  ["a query handed whole to a part that cannot see a failure", "function C() { const q = useList(); return <Blind query={q} />; }"],
];

describe("the scan", () => {
  let reads: Map<string, string[]>;
  const pathOf = (kind: string, i: number) => `${ROOT}/src/__scan__/${kind}${i}.tsx`;

  beforeAll(() => {
    const snippets = new Map<string, string>();
    REPORTED.forEach(([, text], i) => snippets.set(pathOf("reported", i), PRELUDE + text));
    PASSED.forEach(([, text], i) => snippets.set(pathOf("passed", i), PRELUDE + text));
    NOT_SEEN.forEach(([, text], i) => snippets.set(pathOf("notSeen", i), PRELUDE + text));
    const options = { ...projectOptions(), noUnusedLocals: false, noUnusedParameters: false };
    const host = ts.createCompilerHost(options);
    const { getSourceFile, fileExists, readFile } = host;
    host.fileExists = (path) => snippets.has(path) || fileExists(path);
    host.readFile = (path) => snippets.get(path) ?? readFile(path);
    host.getSourceFile = (path, version, ...rest) => {
      const text = snippets.get(path);
      return text === undefined
        ? getSourceFile(path, version, ...rest)
        : ts.createSourceFile(path, text, version, true, ts.ScriptKind.TSX);
    };
    const files = [...snippets.keys()];
    const program = ts.createProgram(files, options, host);
    // A snippet whose types do not resolve would pass for the wrong reason.
    const problems = files.flatMap((file) =>
      program
        .getSemanticDiagnostics(program.getSourceFile(file))
        .map((d) => `${file}: ${ts.flattenDiagnosticMessageText(d.messageText, " ")}`),
    );
    expect(problems).toEqual([]);
    reads = new Map(files.map((file) => [file, []]));
    for (const at of droppedFailures(program, ROOT, files)) reads.get(ROOT + at.file)?.push(at.read);
  }, 120_000);

  it.each(REPORTED.map(([what, , expected], i) => [what, i, expected] as const))(
    "reports %s",
    (_what, i, expected) => {
      expect(reads.get(pathOf("reported", i))).toEqual(expected);
    },
  );

  it.each(PASSED.map(([what], i) => [what, i] as const))("passes %s", (_what, i) => {
    expect(reads.get(pathOf("passed", i))).toEqual([]);
  });

  it.each(NOT_SEEN.map(([what], i) => [what, i] as const))("does not see %s", (_what, i) => {
    expect(reads.get(pathOf("notSeen", i))).toEqual([]);
  });
});
