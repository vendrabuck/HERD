import { describe, expect, it } from "vitest";

/**
 * The guard for issue #2152 (CONVENTIONS, Frontend): the first eight characters
 * of an id never stand where a name belongs. Every file under `src/` that is not
 * a test is read as text. In it, each `.slice(0, 8)`, `.substring(0, 8)`, or
 * `.substr(0, 8)` (`?.`, a line break before the dot, and a trailing comma too),
 * and each with a constant in place of the 8 that any of those files declares as
 * `const NAME = 8`, is a cut of the value before the dot: a chain of names,
 * indexes, calls with whatever is nested in them, and brackets. The cuts of each
 * file and value must be exactly as many as the lists below hold: one per entry,
 * unless its reason starts with a count. A new cut fails even where the same
 * value is listed, and so does an entry whose cut is gone.
 *
 * It does not know types. A value counts as a list, and passes, when its last
 * name ends in `s` (not `ss`, `us`, or `is`) or in `list`, when its last call is
 * one of LIST_CALLS, or when it is an array literal that spreads such a value.
 * Every other value is taken for an id, so a list under another name
 * (`page.slice(0, 8)`), a slice of a slice, and a cut written in a comment are
 * refused: rename, or list it.
 *
 * What it misses: a cut of an id in a variable named like a list; a cut of
 * another length, from another start, or by a length computed or passed in; a
 * cut through `split`, `at`, a regular expression, or CSS; and an id printed
 * whole, a fallback such as `name ?? id` included. It cannot tell what stands
 * beside a listed cut, only that it is there. The render tests are what prove the
 * words (`adminPagesNameThings`, `GrantsPage`, `HypervisorsPage`,
 * `DeviceInfoPanel`, `ReservationDetailModal`).
 */
const REFERENCES: Record<string, string> = {
  "/src/lib/nameLabels.ts: id": "Deleted secret <short id>: words, with the id beside them",
  "/src/lib/connectionSharing.ts: id": "a reservation with no purpose, owner, or answer (TOPO-SHARE-15)",
  "/src/pages/InventoryPage.tsx: device.id": "the Inventory list's ID column",
  "/src/pages/ReservationsPage.tsx: reservation.id": "the Reservations list's ID column",
  "/src/components/topology-editor/ForkConflictDialog.tsx: reservationId":
    "an admin's reference beside the holder (RES-FORK-24); alone: issue #2153",
  "/src/components/device-config/ApplyJobsPanel.tsx: j.run_id": "a run has no name",
  "/src/components/device-config/DeviceConfigSection.tsx: result.run_id": "a run has no name",
  "/src/components/reservations/AIApplyConfirmModal.tsx: pendingApply.job_id": "a job has no name",
  "/src/components/reservations/AIAssistantTab.tsx: nextConversationId": "a conversation has no name",
};

const OTHER_ISSUES: Record<string, string> = {
  "/src/pages/ReportingPage.tsx: r.device_id": "issue #2150",
  "/src/pages/ReportingPage.tsx: d.device_id": "2 cuts: issue #2150",
  "/src/pages/ReportingPage.tsx: row.id": "issue #2150",
  "/src/pages/ReportingPage.tsx: r.user_id": "issue #2151",
  "/src/pages/ReportingPage.tsx: u.user_id": "issue #2151",
  "/src/pages/ReservationsPage.tsx: reservation.user_id": "issue #2151",
  "/src/pages/ReservationCalendarPage.tsx: r.user_id": "2 cuts: issue #2151",
  "/src/components/reservations/ReservationDetailModal.tsx: reservation.user_id": "issue #2151",
  "/src/pages/TopologyPage.tsx: topology.created_by": "issue #2151",
  "/src/pages/TopologyTemplatesPage.tsx: t.created_by": "issue #2151",
  "/src/components/device-config/DeviceConfigSection.tsx: v.created_by": "issue #2151",
  "/src/components/device-config/ApplyJobsPanel.tsx: j.created_by": "issue #2151",
  "/src/lib/errors.ts: (r.id as string)": "issue #2153",
  "/src/api/inventory.ts: String(transit[0])": "issue #2153",
  "/src/components/devices/PortsSection.tsx: otherDeviceId": "issue #2154",
  "/src/pages/InventoryPage.tsx: otherDeviceId": "issue #2154",
};

const LIST_CALLS = new Set(
  "Set Map keys values entries map filter flatMap sort toSorted reverse toReversed".split(" "),
);
const CLOSERS: Record<string, string> = { ")": "(", "]": "[" };

/** The value that ends at `end` in `text`: where it starts, and its last call when it ends in one. */
function valueBefore(text: string, end: number): { start: number; lastCall?: string } {
  let at = end;
  let lastCall: string | undefined;
  const back = (pattern: RegExp) => {
    const found = pattern.exec(text.slice(Math.max(0, at - 200), at))?.[0] ?? "";
    at -= found.length;
    return found;
  };
  back(/\s+$/);
  for (;;) {
    back(/!+$/);
    const last = text[at - 1];
    if (last in CLOSERS) {
      const endsHere = at === end || text.slice(at, end).trim() === "";
      let depth = 0;
      do {
        at -= 1;
        if (text[at] === last) depth += 1;
        else if (text[at] === CLOSERS[last]) depth -= 1;
      } while (depth > 0 && at > 0);
      if (last === ")" && endsHere) lastCall = /\w+$/.exec(text.slice(0, at))?.[0];
      if (/[\w)\]!]/.test(text[at - 1] ?? "")) continue;
    } else if (last === "`" || last === '"' || last === "'") {
      at = text.lastIndexOf(last, at - 2);
    } else {
      back(/\w+$/);
    }
    if (back(/\s*\??\.\s*$/) === "" || at === 0) return { start: at, lastCall };
  }
}

function isList(value: string): boolean {
  const spread = /^\[\s*\.\.\.([^]+)\]$/.exec(value)?.[1];
  if (spread !== undefined) return isList(spread.trim());
  const { lastCall } = valueBefore(value, value.length);
  if (value.endsWith(")")) return lastCall !== undefined && LIST_CALLS.has(lastCall);
  return /(?:[^sui]s|[lL]ist)$/.test(value);
}

function lengthNames(texts: string[]): string[] {
  const declared = /\bconst\s+(\w+)\s*(?::\s*number\s*)?=\s*8\s*(?:;|$)/gm;
  return texts.flatMap((text) => [...text.matchAll(declared)].map((m) => m[1]));
}

function cutsIn(file: string, text: string, names: string[] = lengthNames([text])): string[] {
  const cut = new RegExp(
    `\\??\\.(?:slice|substring|substr)\\(\\s*0\\s*,\\s*(?:${["8", ...names].join("|")})\\s*,?\\s*\\)`,
    "g",
  );
  return [...text.matchAll(cut)]
    .map((m) => text.slice(valueBefore(text, m.index).start, m.index).replace(/\s+/g, " ").trim())
    .filter((value) => !isList(value))
    .map((value) => `${file}: ${value}`);
}

/** Each listed place once, or as often as the count its reason starts with. */
function listedCuts(...lists: Record<string, string>[]): string[] {
  return lists
    .flatMap((list) => Object.entries(list))
    .flatMap(([place, reason]) =>
      Array<string>(Number(/^(\d+) cuts: /.exec(reason)?.[1] ?? 1)).fill(place),
    );
}

const sources = import.meta.glob<string>(["/src/**/*.ts", "/src/**/*.tsx", "!/src/test/**"], {
  query: "?raw",
  import: "default",
  eager: true,
});

describe("an id never stands where a name belongs (issue #2152)", () => {
  it("every eight-character cut is a listed reference or belongs to a named open issue", () => {
    const names = lengthNames(Object.values(sources));
    const found = Object.entries(sources).flatMap(([file, text]) => cutsIn(file, text, names));
    expect(found.sort()).toEqual(listedCuts(REFERENCES, OTHER_ISSUES).sort());
  });

  it.each([
    ["a.b_id.slice(0, 8)", "a.b_id"],
    ["x?.id?.slice(0,8)", "x?.id"],
    ["`device ${(d.id).substr(0, 8)}`", "(d.id)"],
    ["String(y[0]).substring(0, 8)", "String(y[0])"],
    ["(id) => id.slice(0, 8,)", "id"],
    ["g(h(id), k[1]).slice( 0 , 8 )", "g(h(id), k[1])"],
    ["row.id!\n  .slice(0, 8)", "row.id!"],
    ["const SHORT = 8;\nid.slice(0, SHORT)", "id"],
    ["const SHORT: number = 8;\nid.slice(0, SHORT)", "id"],
    ["ids[0].slice(0, 8)", "ids[0]"],
    ["[...id].slice(0, 8)", "[...id]"],
    ["ids.join().slice(0, 8)", "ids.join()"],
    ["address.slice(0, 8)", "address"],
  ])("sees the cut in %j", (text, value) => {
    expect(cutsIn("f", text)).toEqual([`f: ${value}`]);
  });

  it("counts a second cut of the same value", () => {
    expect(cutsIn("f", "id.slice(0, 8) + id.slice(0, 8)")).toEqual(["f: id", "f: id"]);
    expect(listedCuts({ a: "2 cuts: why" }, { b: "why" })).toEqual(["a", "a", "b"]);
  });

  it.each([
    "rows.slice(0, 8)",
    "data.items?.slice(0, 8)",
    "deviceList.slice(0, 8)",
    "[...ids].slice(0, 8)",
    "[...new Set(ids)].slice(0, 8)",
    "Object.keys(byId).slice(0, 8)",
    "rows.filter((r) => r.id === id).map((r) => r.id).slice(0, 8)",
    "id.slice(0, 10)",
    "id.slice(1, 8)",
    "const SHORT = 80;\nid.slice(0, SHORT)",
  ])("passes %j: a list, or no eight-character cut", (text) => {
    expect(cutsIn("f", text)).toEqual([]);
  });
});
