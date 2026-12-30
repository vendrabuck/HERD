// @vitest-environment node
import * as ts from "typescript";
import { beforeAll, describe, expect, it } from "vitest";
import { LONGEST_WRITE_LIMIT_MS } from "@/api/boundWrites";
import { writeEnds, type WriteEnd } from "./writeEndScan";

/**
 * Every write ends in one of three ways, within a limit, and the page says which
 * (CONVENTIONS, "How a write ends"): it was done, the server refused it, or it is not
 * known whether it was done. A failure worded with one sentence for every cause calls a
 * lost answer "failed", and the next press stores the thing twice (issues #2574, #2489);
 * a write with no limit keeps "Saving..." for good (#2487). The fix for the first is
 * `toastWriteFailure` or `writeFailureText`; for the second, sending through `apiClient`
 * with no `limitMs`, or with one of the limits of `boundWrites.ts`.
 *
 * `writeEndScan.ts` says exactly what a write, a handler, words, and a judgment are. It
 * reads every file under `src/` but `src/test/`, with the project's own types. `ALLOWED`
 * names the places that may do otherwise, each with its reason; a place not in it fails,
 * and so does a second place under an entry's name, which is named with "#2". An entry whose place is gone fails too. The
 * list may only shrink (`ALLOWED_AT_MOST`). No test can tell a change that raises the
 * number together with the list: both are the reviewer's to watch.
 *
 * What it does not see:
 * - a failure nobody handles or a handler that says nothing: `mutate(x)` with no
 *   `onError`, `catch {}`, an error put in state and worded where the page is drawn;
 * - a failure worded anywhere but in a handler as defined there: in `finally`, in
 *   `onSettled`, in `toast.promise`, in a `MutationCache`, by a mutation's `status` or
 *   `failureReason` or its `isError` taken out by name, in options built outside the call,
 *   or in a call of `useMutation` under another name;
 * - a handler that is not written there or named: one that a call makes, a condition
 *   picks, or a ref holds;
 * - words whose type is not one fixed text of two words or more: one word, a text out of a
 *   table typed as `string`, joined words, a `let`;
 * - a write behind a name the scan does not follow: a promise kept in a variable, or a send
 *   taken by name out of what a hook of ours answers;
 * - what a handler that judges says: a wrong sentence, a judgment made for one branch and
 *   a fixed sentence for the rest, the wrong rule for its route. Only a text for a lost
 *   answer that says "fail" is refused, where it is written in the call or a constant;
 * - a page that takes a done write for refused by its answer (a 2xx of the wrong shape
 *   that is not judged by `usableAnswer`), and `Promise.allSettled` over writes;
 * - whether the page reads again before the same write can be sent again, and whether the
 *   end of a write changes a dialog opened since (`useOneSend`);
 * - a write sent with `fetch` (`requestSenders.test.ts` lists them), a client under a
 *   type without `interceptors`, a method taken off its client or named by a text
 *   (`client["post"]`), a config that is not written in the call, a limit that is a number
 *   only when it runs, any limit handed to a function called `withClientTimeout`, and a
 *   write to a route that ends like one of `READS_BY_POST`.
 *
 * It refuses some honest code too: a `catch` around a write judged inside it and a read
 * after it, a refusal known by its status and every other failure thrown on, and a limit
 * that is one of two good numbers. Write it apart, or allow it by name.
 */
const FORK_WRITES = "the live editor judges its own fork writes; one sender for them is issues #2428, #2472, #2511, #2524, and #2525";
const ASKS_ONLY = "asks a model for a draft and stores nothing, so a second press repeats nothing";
const SAVE_IS_JUDGED = "`updateTopology` judges a lost Save before anyone hears of it (TOPO-UI-42), so only a refusal or its own words get here";
const READS_ONLY = "a read sent as a mutation or a prop: nothing is changed";

const ALLOWED: Record<string, string> = {
  '/src/api/client.ts | revokeQuietly: axios.post("/api/auth/logout")': "nobody waits for it and nothing is said of it",
  "/src/api/client.ts | the module: apiClient(...)":
    "the one replay after a token refresh, inside the limit of the send it repeats",
  "/src/api/reservations.ts | putForkCanvas: apiClient.put(`/reservations/${reservationId}/fork/canvas`)": FORK_WRITES,
  "/src/api/reservations.ts | saveReservationFork: apiClient.post(`/reservations/${reservationId}/fork/save`)": FORK_WRITES,
  "/src/hooks/useLiveEditCommit.tsx | addDevices: catch": FORK_WRITES,
  "/src/hooks/useLiveEditCommit.tsx | addDevices: catch #2": FORK_WRITES,
  "/src/hooks/useLiveEditCommit.tsx | saveCanvas: catch": FORK_WRITES,
  "/src/hooks/useLiveEditCommit.tsx | removeDevices: catch": FORK_WRITES,
  "/src/api/topologies.ts | useUpdateTopology: onError": SAVE_IS_JUDGED,
  "/src/pages/TopologyEditorPage.tsx | saveNaming: catch": SAVE_IS_JUDGED,
  "/src/pages/TopologyEditorPage.tsx | handleCloneToReserve: catch":
    "says that the copy was made and its canvas was not confirmed, which holds for every cause",
  "/src/pages/TopologyEditorPage.tsx | TopologyEditorInner: catch":
    "Save as template still calls a lost answer failed; to be fixed with the editor's other writes",
  "/src/pages/InventoryPage.tsx | handleCopy: catch":
    "Duplicate's summary still counts a port with no usable answer as failed to copy; its reason says that the server did not answer",
  "/src/components/reservations/AIAssistantTab.tsx | handleSubmit: catch":
    "a turn whose stream was lost still reads as failed, though a tool of it may have acted",
  "/src/components/admin/RecipeDraftPanel.tsx | handleDraft: catch": ASKS_ONLY,
  "/src/components/admin/RecipeDraftPanel.tsx | handleRefine: catch": ASKS_ONLY,
  "/src/components/topology-editor/AIDialog.tsx | handleSubmit: catch": ASKS_ONLY,
  "/src/pages/TemplateEditorPage.tsx | handleSuggestIdentity: catch": ASKS_ONLY,
  "/src/components/ui/BulkImportExport.tsx | handleExport: catch": READS_ONLY,
  "/src/pages/admin/DriversPage.tsx | handleDownload: catch": READS_ONLY,
  "/src/pages/LoginPage.tsx | handleSubmit: catch":
    "a sign-in stores nothing a second one repeats, and a lost answer has its own words (`loginErrorText`)",
};
const ALLOWED_AT_MOST = 21;
const SAY_WHICH =
  "a write's end is not said for what it is: word a failure with toastWriteFailure or writeFailureText, and send through apiClient with a limit (CONVENTIONS, How a write ends), or add an entry to ALLOWED with its reason";
const ONLY_FEWER = "ALLOWED may only shrink: lower ALLOWED_AT_MOST with an entry taken out, and raise it only if a review agrees to the new entry";

/** The two clients `boundWrites` puts a limit on. */
const BOUNDED_CLIENTS = ["/src/api/client.ts#apiClient", "/src/api/config.ts#configClient"];
const OPTIONS = { boundedClients: BOUNDED_CLIENTS, longestMs: LONGEST_WRITE_LIMIT_MS };

// A variable base keeps Vite from rewriting `new URL(..., import.meta.url)`
// into an asset import (the same trick as apiTypeDrift.test.ts).
const HERE = import.meta.url;
const ROOT = decodeURIComponent(new URL("../../../", HERE).pathname).replace(/\/$/, "");

function projectOptions(): ts.CompilerOptions {
  const config = ts.readConfigFile(ROOT + "/tsconfig.json", (path) => ts.sys.readFile(path));
  if (config.error) throw new Error(ts.flattenDiagnosticMessageText(config.error.messageText, "\n"));
  return ts.parseJsonConfigFileContent(config.config, ts.sys, ROOT).options;
}

/** Each place's name; a second one of the same name in a file is "... #2". */
function namesOf(found: readonly WriteEnd[]): string[] {
  const seen = new Map<string, number>();
  return found.map(({ file, place }) => {
    const name = `${file} | ${place}`;
    const nth = (seen.get(name) ?? 0) + 1;
    seen.set(name, nth);
    return nth === 1 ? name : `${name} #${nth}`;
  });
}

describe("every write's end is said for what it is", () => {
  it("every place judges the failure and sends with a limit, or is allowed by name", () => {
    const files = ts.sys
      .readDirectory(ROOT + "/src", [".ts", ".tsx"])
      .filter((file) => !file.startsWith(ROOT + "/src/test/") && !file.endsWith(".d.ts"));
    expect(files.length).toBeGreaterThan(200);
    const program = ts.createProgram([...files, ROOT + "/src/vite-env.d.ts"], projectOptions());
    const found = writeEnds(program, ROOT, files, OPTIONS);
    const names = namesOf(found);
    const unlisted = found
      .filter((_at, i) => !(names[i] in ALLOWED))
      .map((at) => `${at.file}:${at.line} ${at.place}: ${at.problem}`);
    expect(unlisted, SAY_WHICH).toEqual([]);
    expect(names.sort(), "an entry of ALLOWED has no such place any more: take it out and lower ALLOWED_AT_MOST").toEqual(
      Object.keys(ALLOWED).sort(),
    );
  }, 120_000);

  it("the allowed places may only become fewer, and each says why", () => {
    expect(Object.keys(ALLOWED), ONLY_FEWER).toHaveLength(ALLOWED_AT_MOST);
    for (const reason of Object.values(ALLOWED)) expect(reason.trim()).not.toBe("");
  });
});

/** What each snippet is written into: the real types, the real owner, and one send of each kind. */
const PRELUDE = `
import { useCallback, useRef, useState, type ReactNode } from "react";
import toast from "react-hot-toast";
import axios from "axios";
import { useMutation } from "@tanstack/react-query";
import apiClient from "@/api/client";
import { useOneSend } from "@/hooks/useOneSend";
import { errorDetail } from "@/lib/errors";
import { REFUSES_WITH_4XX_ONLY, REFUSES_WITH_4XX_OR_503, answerLostText, toastWriteFailure, writeFailureText } from "@/lib/removalOutcome";
const LOST = answerLostText("the thing may have been stored");
const FAILED = "Failed to store the thing";
const send = async (body: string) => (await apiClient.post<{ id: string }>("/things", { body })).data;
const read = async () => (await apiClient.get<string[]>("/things")).data;
const useSend = () => useMutation({ mutationFn: send });
declare function show(value: unknown): null;
void [useCallback, useRef, useState, axios, read, REFUSES_WITH_4XX_ONLY, REFUSES_WITH_4XX_OR_503, writeFailureText, toastWriteFailure, FAILED, LOST, errorDetail, toast, useOneSend];
export type Node = ReactNode;
`;
const WORDED = "one sentence for every cause";

/** [what it is, the snippet, the problems it is reported for]. */
const REPORTED: [string, string, WriteEnd["problem"][]][] = [
  ["a constant in a catch", "export function C() { const m = useSend(); return async () => { try { await m.mutateAsync('a'); } catch { toast.error(FAILED); } }; }", [WORDED]],
  ["a fallback in a catch", "export async function f() { try { await send('a'); } catch (err) { toast.error(errorDetail(err, 'Failed to store')); } }", [WORDED]],
  ["a fallback in onError of the hook", "export const useX = () => useMutation({ mutationFn: send, onError: (err) => toast.error(errorDetail(err, FAILED)) });", [WORDED]],
  ["an onError written as a method", "export const useX = () => useMutation({ mutationFn: send, onError(err) { toast.error(errorDetail(err, FAILED)); } });", [WORDED]],
  ["onError of one mutate", "export function C() { const m = useSend(); return () => m.mutate('a', { onError: () => { toast.error('Not stored, try again'); } }); }", [WORDED]],
  ["a handler with a name", "const say = (err: unknown) => { toast.error(errorDetail(err, FAILED)); }; export const useX = () => useMutation({ mutationFn: send, onError: say });", [WORDED]],
  ["a helper that words it, two calls down", "const text = (err: unknown) => errorDetail(err, FAILED); const say = (err: unknown) => toast.error(text(err)); export async function f() { try { await send('a'); } catch (err) { say(err); } }", [WORDED]],
  ["a handler kept in useCallback", "export function C() { const fail = useCallback(() => { toast.error(FAILED); }, []); return () => send('a').catch(fail); }", [WORDED]],
  ["a .catch on the promise", "export const f = () => send('a').catch(() => toast.error(FAILED));", [WORDED]],
  ["the second callback of a .then", "export const f = () => send('a').then(show, () => toast.error(FAILED));", [WORDED]],
  ["a text kept in state", "export function C() { const [text, setText] = useState(''); const m = useSend(); show(text); return async () => { try { await m.mutateAsync('a'); } catch { setText(FAILED); } }; }", [WORDED]],
  ["a template with the thing's name", "export async function f(name: string) { try { await send(name); } catch { toast.error(`Failed to store ${name}`); } }", [WORDED]],
  ["a send handed in as a prop", "export function C({ onSubmit }: { onSubmit: (body: string) => Promise<void> }) { return async () => { try { await onSubmit('a'); } catch { toast.error(FAILED); } }; }", [WORDED]],
  ["a mutate taken out of its hook under another name", "export function C() { const { mutateAsync: store } = useSend(); return async () => { try { await store('a'); } catch { toast.error(FAILED); } }; }", [WORDED]],
  ["a mutation's isError drawn", "export function C() { const m = useSend(); return <p>{m.isError && 'Failed to store'}</p>; }", [WORDED]],
  ["several sends at once", "export async function f(all: string[]) { try { await Promise.all(all.map((one) => send(one))); } catch { toast.error(FAILED); } }", [WORDED]],
  ["a judge of its own by the status", "export async function f() { try { await send('a'); } catch (err) { const s = (err as { response?: { status: number } }).response?.status; toast.error(s === 500 ? 'It may be stored' : FAILED); } }", [WORDED]],
  ["a judge that does not get the error", "const lost = (err: unknown) => REFUSES_WITH_4XX_ONLY(err); export async function f() { try { await send('a'); } catch { show(lost(null)); toast.error(FAILED); } }", [WORDED]],
  ["a constant beside a judge in another function", "export const g = (err: unknown) => toastWriteFailure(err, LOST, FAILED); export async function f() { try { await send('a'); } catch { toast.error(FAILED); } }", [WORDED]],
  ["a lost answer called failed", "export async function f() { try { await send('a'); } catch (err) { toastWriteFailure(err, FAILED, FAILED); } }", ["a lost answer called failed"]],
  ["a lost answer called failed, in state", "export async function f() { try { await send('a'); } catch (err) { show(writeFailureText(err, 'The save has failed', FAILED)); } }", ["a lost answer called failed"]],
  ["a write with its limit taken off", "export const f = () => apiClient.put('/things', {}, { limitMs: null });", ["no limit"]],
  ["a limit of forever", "export const f = () => apiClient.put('/things', {}, { limitMs: Infinity });", ["no limit"]],
  ["a limit past the longest", "export const f = () => apiClient.delete('/things', { limitMs: 99_000_000 });", ["no limit"]],
  ["a limit of zero", "export const f = () => apiClient.delete('/things', { limitMs: 0 });", ["no limit"]],
  ["a limit that may be none", "export const f = (limitMs: number | null) => apiClient.delete('/things', { limitMs });", ["no limit"]],
  ["another client", "const other = axios.create(); export const f = () => other.post('/things');", ["no limit"]],
  ["axios itself", "export const f = () => axios.post('/api/things');", ["no limit"]],
  ["the client called as a function", "export const f = () => apiClient({ method: 'post', url: '/things' });", ["no limit"]],
  ["request, a form method, and a derived client", "export const f = () => [apiClient.request({ method: 'post' }), apiClient.postForm('/things', {}), apiClient.create()];", ["no limit", "no limit", "no limit"]],
];

const PASSED: [string, string][] = [
  ["the owner's toast", "export async function f() { try { await send('a'); } catch (err) { toastWriteFailure(err, LOST, FAILED); } }"],
  ["the owner's text in state", "export function C() { const [text, setText] = useState(''); const m = useSend(); show(text); return async () => { try { await m.mutateAsync('a'); } catch (err) { setText(writeFailureText(err, LOST, FAILED)); } }; }"],
  ["the owner two calls down", "const say = (err: unknown) => toastWriteFailure(err, LOST, (e) => errorDetail(e, FAILED)); export const useX = () => useMutation({ mutationFn: send, onError: (err) => say(err) });"],
  ["the rule itself, and words for each side", "export async function f() { try { await send('a'); } catch (err) { if (REFUSES_WITH_4XX_ONLY(err)) toast.error(LOST); else toast.error(errorDetail(err, FAILED)); } }"],
  ["the rule under a second name", "const mayBeStored = REFUSES_WITH_4XX_OR_503; export async function f() { try { await send('a'); } catch (err) { toast.error(mayBeStored(err) ? LOST : FAILED); } }"],
  ["a refusal handled by itself first", "export async function f() { try { await send('a'); } catch (err) { if (errorDetail(err, '') === 'the name is taken') toast.error('That name is taken'); else toastWriteFailure(err, LOST, FAILED); } }"],
  ["a handler that hands the failure on", "export async function f() { try { await send('a'); } catch (err) { console.warn('could not store', err); throw err; } }"],
  ["a handler that only reads again", "export const useX = () => useMutation({ mutationFn: send, onError: () => { void read(); } });"],
  ["a read that failed", "export async function f() { try { await read(); } catch { toast.error('Could not load the things'); } }"],
  ["a read sent as a post", "export async function f() { try { await apiClient.post('/reservations/availability', {}); } catch { toast.error('Could not check the window'); } }"],
  ["words in the try, for its own check", "export async function f(name: string) { try { if (!name) { toast.error('A name is needed'); return; } await send(name); } catch (err) { toastWriteFailure(err, LOST, FAILED); } }"],
  ["a write with the limit of its kind", "const LONG = 300_000; export const f = () => apiClient.post('/things', {}, { limitMs: LONG });"],
  ["a write judged by itself, and a read after it in a try of its own", "export async function f() { try { await send('a'); } catch (err) { toastWriteFailure(err, LOST, FAILED); return; } try { await read(); } catch { toast.error('Could not load the things'); } }"],
  ["the owner inside one dialog's send", "export function C() { const oneSend = useOneSend(); const m = useSend(); return () => oneSend(async (isShown) => { try { await m.mutateAsync('a'); toast.success('It was stored'); } catch (err) { toastWriteFailure(err, LOST, FAILED); if (isShown()) show(err); } }); }"],
  ["words about something else in finally", "export async function f() { try { await send('a'); } catch (err) { toastWriteFailure(err, LOST, FAILED); } finally { show('The form is free again'); } }"],
  ["a mutation's isError that only disables", "export function C() { const m = useSend(); return <button disabled={m.isError}>Store the thing</button>; }"],
  ["the owner with a text chosen by a count", "export const f = (many: boolean) => send('a').catch((err: unknown) => toastWriteFailure(err, many ? LOST : answerLostText('one thing may have been stored'), FAILED));"],
  ["a write whose config names no limit", "export const f = () => apiClient.post('/things', {}, { params: { dry: true } });"],
];

/** What the header says the scan does not see. */
const NOT_SEEN: [string, string][] = [
  ["a failure nobody handles", "export function C() { const m = useSend(); return () => m.mutate('a'); }"],
  ["a handler that says nothing", "export async function f() { try { await send('a'); } catch { show(null); } }"],
  ["a judgment for one branch and one sentence for the rest", "export async function f() { try { await send('a'); } catch (err) { if (REFUSES_WITH_4XX_ONLY(err) && show(err)) return; toast.error(FAILED); } }"],
  ["Promise.allSettled over writes", "export async function f(all: string[]) { const ends = await Promise.allSettled(all.map(send)); if (ends.some((end) => end.status === 'rejected')) toast.error(FAILED); }"],
  ["a failure worded in onSettled", "export const useX = () => useMutation({ mutationFn: send, onSettled: (_done: unknown, err: unknown) => { if (err) toast.error(FAILED); } });"],
  ["a failure worded in finally", "export async function f() { let done = false; try { await send('a'); done = true; } finally { if (!done) toast.error(FAILED); } }"],
  ["toast.promise", "export const f = () => toast.promise(send('a'), { loading: 'Storing the thing', success: 'It was stored', error: FAILED });"],
  ["a mutation's isError taken out by name", "export function C() { const { isError } = useSend(); return <p>{isError ? 'Failed to store' : ''}</p>; }"],
  ["a promise kept in a variable", "export async function f() { const sent = send('a'); try { await sent; } catch { toast.error(FAILED); } }"],
  ["a send taken by name out of a hook of ours", "const useStore = () => { const m = useSend(); return { store: (b: string) => m.mutateAsync(b) }; }; export function C() { const { store } = useStore(); return async () => { try { await store('a'); } catch { toast.error(FAILED); } }; }"],
  ["a handler a call makes", "const failWith = (text: string) => () => { toast.error(text); }; export const useX = () => useMutation({ mutationFn: send, onError: failWith(FAILED) });"],
  ["a handler a condition picks", "export const useX = (quiet: boolean) => useMutation({ mutationFn: send, onError: quiet ? undefined : () => { toast.error(FAILED); } });"],
  ["a handler a ref holds", "export function C() { const fail = useRef(() => { toast.error(FAILED); }); return () => send('a').catch(fail.current); }"],
  ["useMutation under another name", "const useWrite = useMutation; export const useX = () => useWrite({ mutationFn: send, onError: () => { toast.error(FAILED); } });"],
  ["a mutation's failureReason", "export function C() { const m = useSend(); return <p>{m.failureReason ? 'Failed to store' : ''}</p>; }"],
  ["words out of a table of texts", "const TEXTS: Record<string, string> = { a: FAILED }; export async function f() { try { await send('a'); } catch { toast.error(TEXTS.a); } }"],
  ["a client's method named by a text", "export const f = () => apiClient['post']('/things', {}, { limitMs: null });"],
  ["a write to a route that ends like a read's", "export async function f() { try { await apiClient.post('/things/validate', {}); } catch { toast.error(FAILED); } }"],
  ["a config that is not written in the call", "const config = { limitMs: null }; export const f = () => apiClient.post('/things', {}, config);"],
  ["an error kept in state and worded where it is drawn", "export function C() { const [error, setError] = useState<unknown>(null); const m = useSend(); show(async () => { try { await m.mutateAsync('a'); } catch (err) { setError(err); } }); return <p>{error ? 'Failed to store' : ''}</p>; }"],
];

describe("the scan", () => {
  let problems: Map<string, string[]>;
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
    const wrong = files.flatMap((file) =>
      program
        .getSemanticDiagnostics(program.getSourceFile(file))
        .map((d) => `${file}: ${ts.flattenDiagnosticMessageText(d.messageText, " ")}`),
    );
    expect(wrong).toEqual([]);
    problems = new Map(files.map((file) => [file, []]));
    for (const at of writeEnds(program, ROOT, files, OPTIONS)) problems.get(ROOT + at.file)?.push(at.problem);
  }, 120_000);

  it.each(REPORTED.map(([what, , expected], i) => [what, i, expected] as const))(
    "reports %s",
    (_what, i, expected) => {
      expect(problems.get(pathOf("reported", i))).toEqual(expected);
    },
  );

  it.each(PASSED.map(([what], i) => [what, i] as const))("passes %s", (_what, i) => {
    expect(problems.get(pathOf("passed", i))).toEqual([]);
  });

  it.each(NOT_SEEN.map(([what], i) => [what, i] as const))("does not see %s", (_what, i) => {
    expect(problems.get(pathOf("notSeen", i))).toEqual([]);
  });
});
