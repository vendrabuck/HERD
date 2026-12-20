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
 *   cut of an expression that names a device: `.slice(`, `.substring(`, or
 *   `.substr(` on a receiver whose text holds `device` or `Device` (`device_id`,
 *   `deviceId`, `otherDeviceId`, `hop.device_id`) or is a bare `id`, `peer`,
 *   `hop`, `sourceId`, or `targetId`. A new screen added under
 *   `src/components/reservations/` is scanned without being listed.
 *
 * What it misses: a cut through a variable of another name (`const x =
 * dev.uuid; x.slice(0, 8)`), a template literal or `split` that keeps part of
 * an id, an id printed whole, and a screen outside the listed places. What it
 * wrongly reports: a cut of an expression that merely mentions a device but is
 * not its id (none today). The render tests of each place
 * (`ReservationInventoryTab`, `ReservationRoutesTab`, `ReservationCalendarPage`,
 * `EditDevicesModal`, `ReservationStatusTab`, `CreateReservationModal`,
 * `ActivitySection`, `ForkConflictDialog`, `ReservationWiringTab`) are what
 * prove the words; this scan only keeps the next screen from slipping past them.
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
// A receiver that names a device, then a cut. The receiver is a chain of
// names, `?.`, `.`, `!`, and bracketed keys ending right before the cut.
const DEVICE_CUT =
  /([A-Za-z_$][\w$]*(?:(?:\?\.|\.|!\.?)[A-Za-z_$][\w$]*|\[[^\]]*\])*)!?\s*\.(slice|substring|substr)\s*\(/g;
const DEVICE_RECEIVER = /device|Device|^(id|peer|hop|sourceId|targetId)$/;

function rawReads(text: string): string[] {
  return [...withoutComments(text).matchAll(RAW_READ)].map((m) => m[1]);
}

function deviceCuts(text: string): string[] {
  return [...withoutComments(text).matchAll(DEVICE_CUT)]
    .map((m) => m[1])
    .filter((receiver) => DEVICE_RECEIVER.test(receiver));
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
      .flatMap(([path, text]) => deviceCuts(text).map((receiver) => `${path}: ${receiver}`));
    expect(offenders).toEqual([]);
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
  ])("reports a cut of a device id: %s", (code) => {
    expect(deviceCuts(code)).toHaveLength(1);
  });

  it.each([
    "reservation.user_id.slice(0, 8)",
    "g.templateId.slice(0, 8)",
    "items.slice(0, -1)",
    "ports.slice(0, LIMIT)",
    "// hop.device_id.slice(0, 8)",
  ])("passes what is not a device id: %s", (code) => {
    expect(deviceCuts(code)).toEqual([]);
  });
});
