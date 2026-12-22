import { describe, expect, it } from "vitest";

/**
 * The guard for issue #2152 (CONVENTIONS, Frontend): the first characters of an
 * id never stand where a name belongs. Every file under `src/` that is not a
 * test is read as text, and each `<receiver>.slice(0, 8)`, `.substring(0, 8)`,
 * or `.substr(0, 8)` (`?.` too) in it must be listed below with its reason; a
 * listed one that is gone fails too, so a reason never outlives its line. The
 * receiver is the run of word characters, dots, and brackets before the cut.
 *
 * What it misses: a cut of another length, a cut through `split` or a regular
 * expression, and an id printed whole. The render tests are what prove the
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
  "/src/pages/ReportingPage.tsx: d.device_id": "issue #2150",
  "/src/pages/ReportingPage.tsx: row.id": "issue #2150",
  "/src/pages/ReportingPage.tsx: r.user_id": "issue #2151",
  "/src/pages/ReportingPage.tsx: u.user_id": "issue #2151",
  "/src/pages/ReservationsPage.tsx: reservation.user_id": "issue #2151",
  "/src/pages/ReservationCalendarPage.tsx: r.user_id": "issue #2151",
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

const CUT = /((?:\w*\([^()]*\)|[\w.[\]!])+?)\??\.(?:slice|substring|substr)\(\s*0\s*,\s*8\s*\)/g;

function cutsIn(file: string, text: string): string[] {
  return [...text.matchAll(CUT)].map((m) => `${file}: ${m[1]}`);
}

const sources = import.meta.glob<string>(["/src/**/*.ts", "/src/**/*.tsx", "!/src/test/**"], {
  query: "?raw",
  import: "default",
  eager: true,
});

describe("an id never stands where a name belongs (issue #2152)", () => {
  it("every eight-character cut is a listed reference or belongs to a named open issue", () => {
    const found = new Set(Object.entries(sources).flatMap(([file, text]) => cutsIn(file, text)));
    expect([...found].sort()).toEqual(
      [...Object.keys(REFERENCES), ...Object.keys(OTHER_ISSUES)].sort(),
    );
  });

  it("reads the forms a cut is written in, and no list slice", () => {
    expect(
      cutsIn("f", "a.b_id.slice(0, 8) x?.id?.slice(0,8) String(y[0]).substring(0, 8) l.slice(0, 10) l.slice(1, 8)"),
    ).toEqual(["f: a.b_id", "f: .id", "f: String(y[0])"]);
  });
});
