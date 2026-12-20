import { describe, expect, it } from "vitest";

/**
 * The guard for issue #2141's rule (CONVENTIONS, Frontend; RES-VIEW-5): a
 * reservation screen names a set of devices through THE shared name source,
 * `useDeviceNames`, and never prints any part of a device's id in a name's
 * place.
 *
 * Every file under `src/` that is not a test is read as text, comments blanked.
 * It fails when:
 *
 * - a file other than `src/hooks/useDeviceNames.ts` calls one of the two raw
 *   name reads, `useAllDeviceNames(` or `useDevicesByIds(`, and is not in
 *   `RAW_NAME_READERS` below with its reason. A new screen that walks the
 *   listing or sends the batch read by hand fails here until it uses the hook
 *   (or is listed, by decision);
 * - a reservation screen (`RESERVATION_SCREENS`: every file under
 *   `src/components/reservations/`, the calendar and reservations pages, and the
 *   port conflict dialog), or the label helpers it names devices with, holds a
 *   cut of an id: `.slice(`, `.substring(`, `.substr(`, or `.split(` on a
 *   receiver that is one id, and the line is not in `HONEST_CUTS` below with its
 *   reason. The receiver is the chain of names, `.`, `?.`, `!`, and bracketed
 *   keys right before the cut; for a call result (`String(conn.deviceId)`) each
 *   comma-separated argument of the call, and for a template literal each
 *   `${...}` in it. A receiver is one id when its last name holds `device` or
 *   `Device` (`device_id`, `deviceId`, `otherDeviceId`), is `id`, `peer`, or
 *   `hop`, or ends in `Id` (`d.id`, `sourceId`, `conn.deviceId`); or when it
 *   indexes a list whose name holds `device` or `Device` or ends in `Ids`
 *   (`r.device_ids[0]`, `peerIds[i]`). A list itself is not one id: a last name
 *   ending in `Ids`, `_ids`, `Names`, `_names`, or `devices` (unindexed) is a
 *   list slice (`selectedDeviceIds.slice(0, 10)`) and passes. A new screen added
 *   under `src/components/reservations/` is scanned without being listed.
 *
 * What it misses: a cut through a variable of another name (`const x =
 * dev.uuid; x.slice(0, 8)`, `peers[i].slice(0, 8)`), an id whose last name ends
 * in `_id` but does not hold `device` (`user_id`, `job_id`), a call nested in
 * the call before the cut (`f(g(x)).slice`), an id printed whole, and a screen
 * outside the listed places. What it wrongly reports: a cut of an id that is
 * not a device's but ends in `Id` (`reservationId`, `templateId`), or of a
 * name that holds `device` but is not an id (`deviceName.slice(0, 40)`); none
 * today beyond `HONEST_CUTS`. The render tests of each place (`ReservationInventoryTab`,
 * `ReservationRoutesTab`, `ReservationCalendarPage`, `EditDevicesModal`,
 * `ReservationStatusTab`, `CreateReservationModal`, `ActivitySection`,
 * `ForkConflictDialog`, `ReservationWiringTab`) are what prove the words; this
 * scan only keeps the next screen from slipping past them.
 */

const sources = import.meta.glob<string>(["/src/**/*.ts", "/src/**/*.tsx", "!/src/test/**"], {
  query: "?raw",
  import: "default",
  eager: true,
});

/** The ONE source of names for a set of ids on a reservation screen. */
const THE_SOURCE = "/src/hooks/useDeviceNames.ts";

/**
 * Files that may call a raw name read, each with its reason. Reservation
 * screens are here only where the read is not their name source.
 */
const RAW_NAME_READERS: Record<string, string> = {
  "/src/api/inventory.ts": "defines the two reads",
  "/src/pages/ReservationsPage.tsx":
    "walks the listing once for the page and passes it to the detail dialog, which completes it through useDeviceNames (RES-VIEW-5)",
  "/src/components/reservations/ReservationWiringTab.tsx":
    "the row's switch_name is the Wiring tab's name source; the listing is only its fallback (WIRE-STATUS-13); the refusal's ports go through useDeviceNames",
  "/src/components/devices/PortsSection.tsx": "the device page, outside a reservation (not issue #2141)",
  "/src/pages/InventoryPage.tsx": "the Inventory list, outside a reservation (not issue #2141)",
  "/src/pages/admin/ConnectionsPage.tsx": "an admin page; an admin's listing holds every device",
  "/src/pages/ReportingPage.tsx": "an admin report, outside a reservation screen",
};

const RESERVATION_SCREEN_FILES = [
  "/src/pages/ReservationCalendarPage.tsx",
  "/src/pages/ReservationsPage.tsx",
  "/src/components/topology-editor/ForkConflictDialog.tsx",
  "/src/lib/deviceLabels.ts",
  "/src/lib/wiringRefusal.ts",
  THE_SOURCE,
];

function isReservationScreen(path: string): boolean {
  return path.startsWith("/src/components/reservations/") || RESERVATION_SCREEN_FILES.includes(path);
}

/** The text with its comments blanked (strings kept: a cut is code, not text). */
function withoutComments(text: string): string {
  return text.replace(/\/\*[\s\S]*?\*\//g, (m) => m.replace(/[^\n]/g, " ")).replace(/(^|[^:])\/\/.*$/gm, "$1");
}

const RAW_READ = /\b(useAllDeviceNames|useDevicesByIds)\s*\(/g;
const CUT_METHOD = String.raw`\.(?:slice|substring|substr|split)\s*\(`;
// A chain of names, `?.`, `.`, `!`, and bracketed keys ending right before a cut.
const CHAIN = String.raw`[A-Za-z_$][\w$]*(?:(?:\?\.|\.|!\.?)[A-Za-z_$][\w$]*|\[[^\]]*\])*`;
const CHAIN_CUT = new RegExp(String.raw`(${CHAIN})!?\??\s*${CUT_METHOD}`, "g");
// A call result right before a cut: the call's arguments, with no call nested in them.
const CALL_CUT = new RegExp(String.raw`\(([^()]*)\)!?\??\s*${CUT_METHOD}`, "g");
// A template literal right before a cut.
const TEMPLATE_CUT = new RegExp(String.raw`\x60([^\x60]*)\x60\??\s*${CUT_METHOD}`, "g");
const WHOLE_CHAIN = new RegExp(String.raw`^${CHAIN}!?$`);

/**
 * Lines that cut an id the scan reads as a device's but that are not one, each
 * with its reason, keyed `path: receiver`. Each still matches (the stale check
 * below), so an entry never outlives its line.
 */
const HONEST_CUTS: Record<string, string> = {
  "/src/pages/ReservationsPage.tsx: reservation.id":
    "the reservation's own short id, the list's label for the reservation, not a device",
  "/src/components/topology-editor/ForkConflictDialog.tsx: reservationId":
    "the reservation's own short id, not a device",
  "/src/components/reservations/AIAssistantTab.tsx: nextConversationId":
    "an assistant conversation's id, shown as such, not a device",
  "/src/components/reservations/ReservationDetailModal.tsx: g.templateId":
    "a dynamic template's id where its name is not known, outside issue #2141 (devices only)",
};

function rawReads(text: string): string[] {
  return [...withoutComments(text).matchAll(RAW_READ)].map((m) => m[1]);
}

/** Whether a receiver chain is one id (see the module comment). */
function isOneId(receiver: string): boolean {
  const m = /([A-Za-z_$][\w$]*)((?:\[[^\]]*\])*)!?$/.exec(receiver);
  if (!m) return false;
  const [, last, index] = m;
  if (index) return /device|Device|Ids$/.test(last);
  if (/(Ids|_ids|Names|_names|[Dd]evices)$|^(ids|names)$/.test(last)) return false;
  return /device|Device/.test(last) || /^(id|peer|hop)$/.test(last) || /Id$/.test(last);
}

/** The receivers of every cut in the text that are one id. */
function deviceCuts(text: string): string[] {
  const code = withoutComments(text);
  const chains = [...code.matchAll(CHAIN_CUT)].map((m) => m[1]);
  const callArgs = [...code.matchAll(CALL_CUT)].flatMap((m) => m[1].split(","));
  const templateParts = [...code.matchAll(TEMPLATE_CUT)].flatMap((m) =>
    [...m[1].matchAll(/\$\{([^}]*)\}/g)].map((p) => p[1]),
  );
  const inner = [...callArgs, ...templateParts].map((t) => t.trim()).filter((t) => WHOLE_CHAIN.test(t));
  return [...chains, ...inner].filter(isOneId);
}

function cutOffenders(path: string, text: string): string[] {
  return deviceCuts(text)
    .map((receiver) => `${path}: ${receiver}`)
    .filter((key) => !(key in HONEST_CUTS));
}

describe("reservation screens name devices through one source, never by id (issue #2141)", () => {
  it("finds the files it is meant to read", () => {
    expect(sources[THE_SOURCE]).toBeDefined();
    for (const path of RESERVATION_SCREEN_FILES) expect(sources[path], path).toBeDefined();
    for (const path of Object.keys(RAW_NAME_READERS)) expect(sources[path], path).toBeDefined();
    const screens = Object.keys(sources).filter(isReservationScreen);
    expect(screens).toContain("/src/components/reservations/ReservationInventoryTab.tsx");
    expect(screens).toContain("/src/components/reservations/ReservationRoutesTab.tsx");
  });

  it("no file but the shared source and the listed ones calls a raw name read", () => {
    const offenders = Object.entries(sources)
      .filter(([path]) => path !== THE_SOURCE && !(path in RAW_NAME_READERS))
      .filter(([, text]) => rawReads(text).length > 0)
      .map(([path, text]) => `${path}: ${rawReads(text).join(", ")}`);
    expect(offenders).toEqual([]);
  });

  it("every listed raw reader still calls one, so the list never outlives its reason", () => {
    const stale = Object.keys(RAW_NAME_READERS).filter((path) => rawReads(sources[path]).length === 0);
    expect(stale).toEqual([]);
  });

  it("no reservation screen cuts a device's id", () => {
    const offenders = Object.entries(sources)
      .filter(([path]) => isReservationScreen(path))
      .flatMap(([path, text]) => cutOffenders(path, text));
    expect(offenders).toEqual([]);
  });

  it("every honest cut still matches its line, so the list never outlives its reason", () => {
    const found = new Set(
      Object.entries(sources)
        .filter(([path]) => isReservationScreen(path))
        .flatMap(([path, text]) => deviceCuts(text).map((receiver) => `${path}: ${receiver}`)),
    );
    expect(Object.keys(HONEST_CUTS).filter((key) => !found.has(key))).toEqual([]);
  });
});

describe("the scan itself", () => {
  it("reports a raw read, and not one in a comment", () => {
    expect(rawReads("const { data } = useAllDeviceNames();")).toEqual(["useAllDeviceNames"]);
    expect(rawReads("const q = useDevicesByIds (ids);")).toEqual(["useDevicesByIds"]);
    expect(rawReads("// useAllDeviceNames() was here\n/* useDevicesByIds(x) */")).toEqual([]);
    expect(rawReads("import { useAllDeviceNames } from '@/api/inventory';")).toEqual([]);
  });

  it.each([
    "hop.device_id.slice(0, 8)",
    "deviceId.slice(0, 8)",
    "otherDeviceId.slice(0, 8) + '...'",
    "conn.deviceId.substring(0, 8)",
    "p.device_id!.slice(0, 8)",
    "r.device_ids[0].slice(0, 8)",
    "id.slice(0, 8)",
    "sourceId.substr(0, 8)",
    "devices.map((d) => d.id.slice(0, 8))",
    "dev.id.slice(0,8)",
    "String(conn.deviceId).slice(0, 8)",
    "`${hop.device_id}`.slice(0,8)",
    "conn.deviceId.split('-')[0]",
    "peerIds[i].slice(0, 8)",
    "peer.slice(0, 8)",
    "hop.device_id?.slice(0, 8)",
    "String(conn.deviceId)?.slice(0, 8)",
  ])("reports a cut of a device id: %s", (code) => {
    expect(deviceCuts(code)).toHaveLength(1);
  });

  it.each([
    "reservation.user_id.slice(0, 8)",
    "items.slice(0, -1)",
    "items?.slice(0, -1)",
    "ports.slice(0, LIMIT)",
    "// hop.device_id.slice(0, 8)",
    "selectedDeviceIds.slice(0, 10)",
    "deviceNames.slice(0, 5)",
    "devices.slice(0, 3)",
    "idsKey.split(\"\\n\")",
    "Math.random().toString(36).slice(2, 8)",
    "local.toISOString().slice(0, 16)",
    "e.target.value.slice(0, MAX)",
  ])("passes what is not one device id: %s", (code) => {
    expect(deviceCuts(code)).toEqual([]);
  });

  it("reports a cut of another id it cannot tell from a device's, unless the line is listed", () => {
    expect(deviceCuts("g.templateId.slice(0, 8)")).toEqual(["g.templateId"]);
    expect(cutOffenders("/src/components/reservations/X.tsx", "g.templateId.slice(0, 8)")).toEqual([
      "/src/components/reservations/X.tsx: g.templateId",
    ]);
    expect(
      cutOffenders("/src/components/reservations/ReservationDetailModal.tsx", "g.templateId.slice(0, 8)"),
    ).toEqual([]);
    // A listed line passes only in its own file and only for its own receiver.
    expect(
      cutOffenders("/src/components/reservations/ReservationDetailModal.tsx", "d.id.slice(0, 8)"),
    ).toEqual(["/src/components/reservations/ReservationDetailModal.tsx: d.id"]);
  });
});
