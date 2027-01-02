import { render, screen, fireEvent } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import type {
  Reservation,
  WiringConnectionStatus,
  WiringStatusResponse,
} from "@/types/reservation.types";

// The tab is a thin projection of the two wiring hooks plus the device-name map;
// mock all three so the test drives the rendering matrix directly.
const wiringStatusMock = vi.fn();
const forkMock = vi.fn();
const retryMutate = vi.fn();
let retryPending = false;
vi.mock("@/api/reservations", () => ({
  useReservationWiringStatus: (...args: unknown[]) => wiringStatusMock(...args),
  useReservationFork: (...args: unknown[]) => forkMock(...args),
  useRetryReservationWiring: () => ({ mutate: retryMutate, isPending: retryPending }),
}));
// The viewer's device-name map. Set per test: the default holds the switch, as an
// admin's does; a non-admin's (`NON_ADMIN_NAMES`) holds no switch (issue #2139).
const ADMIN_NAMES = new Map([
  ["sw-1", "leaf-a"],
  ["dev-aaaaaaaa-1", "fw-01"],
]);
const NON_ADMIN_NAMES = new Map([["dev-aaaaaaaa-1", "fw-01"]]);
let deviceNameMap: Map<string, string> | undefined = ADMIN_NAMES;
// What the batch read answers for the ids the listing lacks (the shared name
// source's second read, issue #2141): the devices of `batchNames` it is asked for.
let batchNames = new Map<string, string>();
const batchAsked: string[][] = [];
vi.mock("@/api/inventory", () => ({
  useAllDeviceNames: () => ({ data: deviceNameMap, isSuccess: deviceNameMap !== undefined, isError: false }),
  useDevicesByIds: (ids: string[]) => {
    if (ids.length > 0) batchAsked.push([...ids]);
    return {
      isSuccess: ids.length > 0,
      isError: false,
      data: ids.filter((id) => batchNames.has(id)).map((id) => ({ id, name: batchNames.get(id) })),
    };
  },
}));

import { ReservationWiringTab } from "@/components/reservations/ReservationWiringTab";
import { SWITCH_NAME_UNAVAILABLE_LABEL } from "@/lib/deviceLabels";
import { useAuthStore } from "@/stores/authStore";
import { INHERITED_MEMBER_NAMES } from "../inheritedMemberNames";

// What a refusal the server retries says next, spelled out here so the test pins
// the words (issue #2135).
const RETRYING =
  "HERD keeps trying in the background. When the ports this wiring needs are free, " +
  "HERD starts setting it up by itself and this notice goes away. You have nothing to do.";

const RES_ID = "res-1";
// The fork read's options when the reservation shows no wiring refusal.
const NOT_REFUSED = { whileRefused: false };
const OWNER_ID = "owner-1";
// The reservation's latest write, which dates a PENDING_PROVISION's work.
const UPDATED_AT = "2026-07-01T00:00:00Z";

// The viewer. The default is the reservation's owner, a plain user.
function setViewer(id: string, role = "user") {
  useAuthStore.setState({
    user: { id, role, username: "someone", email: "someone@example.com" },
  } as never);
}

// The reservation the tab shows: ACTIVE (or another status) with a topology,
// inside its window, so only its status decides whether it is in flight.
function resv(status: Reservation["status"], overrides: Partial<Reservation> = {}) {
  return {
    id: RES_ID,
    user_id: OWNER_ID,
    status,
    start_time: "2026-01-01T00:00:00Z",
    end_time: "2999-01-01T00:00:00Z",
    updated_at: UPDATED_AT,
    topology_id: "topo-1",
    ...overrides,
  };
}

function conn(overrides: Partial<WiringConnectionStatus> = {}): WiringConnectionStatus {
  return {
    id: "c-1",
    switch_device_id: "sw-1",
    layer: "l1",
    port_a: "et1",
    port_b: "et2",
    physical_connection_id: "p-1",
    status: "ACTIVE",
    intended: "ACTIVE",
    attempts: 1,
    last_error: null,
    retryable: false,
    created_at: "2026-07-01T00:00:00Z",
    released_at: null,
    ...overrides,
  };
}

function l2Conn(overrides: Partial<WiringConnectionStatus> = {}): WiringConnectionStatus {
  return conn({
    id: "m-1",
    layer: "l2",
    port_a: null,
    port_b: null,
    physical_connection_id: null,
    port: "p3",
    vlan_assignment_id: "va-1",
    vlan: 101,
    ...overrides,
  });
}

function l3Conn(overrides: Partial<WiringConnectionStatus> = {}): WiringConnectionStatus {
  return conn({
    id: "r-1",
    layer: "l3",
    port_a: null,
    port_b: null,
    physical_connection_id: null,
    route_count: 2,
    ...overrides,
  });
}

function status(overrides: Partial<WiringStatusResponse> = {}): WiringStatusResponse {
  return {
    reservation_id: RES_ID,
    last_applied_fork_version: 2,
    frozen: false,
    connections: [],
    ...overrides,
  };
}

function setStatus(resp: Partial<ReturnType<typeof wiringStatusMock>>) {
  wiringStatusMock.mockReturnValue({ data: undefined, isLoading: false, isError: false, ...resp });
}

beforeEach(() => {
  retryMutate.mockReset();
  retryPending = false;
  wiringStatusMock.mockReset();
  forkMock.mockReset();
  forkMock.mockReturnValue({ data: undefined });
  setViewer(OWNER_ID);
  deviceNameMap = ADMIN_NAMES;
});

describe("ReservationWiringTab", () => {
  it("shows a loading state", () => {
    setStatus({ isLoading: true });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText(/Loading wiring status/i)).toBeInTheDocument();
  });

  it("shows an error state", () => {
    setStatus({ isError: true });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByRole("alert")).toHaveTextContent("Could not load wiring status.");
  });

  it("shows a clean empty state for a reservation with no wiring rows", () => {
    setStatus({ data: status({ connections: [], last_applied_fork_version: null }) });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText(/No per-connection wiring/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Retry failed/i })).not.toBeInTheDocument();
  });

  it("renders rows with switch name, port pair, status, and the applied version", () => {
    setStatus({ data: status({ connections: [conn()] }) });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText("leaf-a")).toBeInTheDocument();
    expect(screen.getByText("et1 to et2")).toBeInTheDocument();
    expect(screen.getByText("ACTIVE")).toBeInTheDocument();
    expect(screen.getByText("2")).toBeInTheDocument(); // applied fork version
  });

  it("ACTIVE reservation with a retryable FAILED row shows the Retry button and last_error", () => {
    setStatus({
      data: status({
        connections: [conn({ id: "c-f", status: "FAILED", retryable: true, last_error: "driver timeout", attempts: 3 })],
      }),
    });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByRole("button", { name: /Retry failed/i })).toBeInTheDocument();
    expect(screen.getByText("driver timeout")).toBeInTheDocument();
  });

  it("a not_retryable FAILED row shows the re-save recovery hint and no retry button", () => {
    setStatus({
      data: status({
        connections: [conn({ id: "c-nr", status: "FAILED", retryable: false, last_error: "recorded hop unresolvable", attempts: 1 })],
      }),
    });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText(/re-save the fork wiring/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Retry failed/i })).not.toBeInTheDocument();
  });

  it("a retryable failed row of a live reservation shows no re-save hint", () => {
    const failed = l2Conn({ status: "FAILED", last_error: "boom", retryable: true });
    setStatus({ data: status({ frozen: false, connections: [failed] }) });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText("boom")).toBeInTheDocument();
    expect(screen.queryByText(/re-save/i)).not.toBeInTheDocument();
  });

  describe("a FAILED row of an ended reservation (issues #2177 and #2191)", () => {
    const SETTLE =
      /still failed once HERD has finished releasing the wiring, .* an admin can settle it after checking the switch by hand/;
    const show = (row: WiringConnectionStatus, frozen = true) => {
      setStatus({ data: status({ frozen, connections: [conn({ id: "c-ok" }), row] }) });
      render(<ReservationWiringTab reservation={resv("COMPLETED")} statusLive />);
    };

    it.each([
      ["a pinned removal", { intended: "RELEASED", retryable: false }],
      ["a pinned pending join", { intended: "ACTIVE", retryable: false }],
      ["a pending join with a retryable reason", { intended: "ACTIVE", retryable: true }],
    ] as const)("%s names the admin's step and not a re-save", (_what, row) => {
      show(l2Conn({ status: "FAILED", last_error: "boom", ...row }));
      expect(screen.getAllByText(SETTLE)).toHaveLength(1);
      expect(screen.getByText(/^This reservation has ended, so its wiring cannot be saved again\./)).toBeInTheDocument();
      expect(screen.queryByText(/re-save/i)).not.toBeInTheDocument();
      // The re-drive only removes: a pending build is not offered it.
      expect(screen.queryAllByText(/can be driven again by an admin once that is fixed/)).toHaveLength(
        row.intended === "RELEASED" ? 1 : 0,
      );
    });

    it.each([3, 12])("a removal with a retryable reason shows no hint, whatever its attempts", (attempts) => {
      const owed = { intended: "RELEASED", retryable: true, attempts } as const;
      show(l2Conn({ status: "FAILED", last_error: "boom", ...owed }));
      expect(screen.getByText("boom")).toBeInTheDocument();
      expect(screen.queryByText(SETTLE)).not.toBeInTheDocument();
      expect(screen.queryByText(/re-save/i)).not.toBeInTheDocument();
    });

    it("a port a switch is still being asked for reads as connecting, with no hint", () => {
      show(l2Conn({ status: "FAILED", intended: "ACTIVE", retryable: true, in_progress: true }));
      expect(screen.getByText("CONNECTING")).toBeInTheDocument();
      expect(screen.queryByText(SETTLE)).not.toBeInTheDocument();
    });

    it("a row settled by hand says so, with its text shown as text", () => {
      const reason = "settled by an admin, HERD drove no removal; reason: <b>checked</b>";
      show(l2Conn({ status: "RELEASED", intended: "RELEASED", settled_by_hand: true, last_error: reason }));
      expect(screen.getAllByText("settled by hand")).toHaveLength(1);
      expect(screen.getByText(reason)).toBeInTheDocument();
      expect(document.querySelector("b")).toBeNull();
      expect(screen.queryByText(SETTLE)).not.toBeInTheDocument();
    });

    it("a removed row that keeps a reason shows neither", () => {
      show(l2Conn({ status: "RELEASED", intended: "RELEASED", last_error: "settled by migration" }));
      expect(screen.queryByText("settled by hand")).not.toBeInTheDocument();
      expect(screen.queryByText("settled by migration")).not.toBeInTheDocument();
    });
  });

  it("a failed row's reason leaves out the switch's id, which the heading names (issue #2152)", () => {
    const id = "3f2b9c1e-1111-4222-8333-444455556666";
    setStatus({
      data: status({
        connections: [
          conn({
            switch_device_id: id,
            switch_name: "core-1",
            status: "FAILED",
            last_error: `recorded hop unresolvable: L2 switch ${id} not found`,
          }),
        ],
      }),
    });
    const { container } = render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText("recorded hop unresolvable: L2 switch not found")).toBeInTheDocument();
    expect(container.textContent).not.toContain("3f2b");
  });

  it("an ended reservation renders read-only (no retry button) even with a retryable FAILED row", () => {
    setStatus({
      data: status({
        connections: [conn({ id: "c-f", status: "FAILED", retryable: true, last_error: "driver timeout" })],
      }),
    });
    render(<ReservationWiringTab reservation={resv("COMPLETED")} statusLive />);
    expect(screen.queryByRole("button", { name: /Retry failed/i })).not.toBeInTheDocument();
    // The failure detail is still shown read-only.
    expect(screen.getByText("driver timeout")).toBeInTheDocument();
  });

  it("shows the frozen marker when the wiring state is frozen", () => {
    setStatus({ data: status({ frozen: true, connections: [conn()] }) });
    render(<ReservationWiringTab reservation={resv("COMPLETED")} statusLive />);
    expect(screen.getByText("Frozen")).toBeInTheDocument();
  });

  it("groups layered rows into L1/L2/L3 sections with layer-specific detail", () => {
    setStatus({
      data: status({
        connections: [conn(), l2Conn(), l3Conn()],
      }),
    });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText("L1 cross-connects")).toBeInTheDocument();
    expect(screen.getByText("L2 VLAN memberships")).toBeInTheDocument();
    expect(screen.getByText("L3 route pins")).toBeInTheDocument();
    expect(screen.getByText("et1 to et2")).toBeInTheDocument();
    expect(screen.getByText("port p3 VLAN 101")).toBeInTheDocument();
    expect(screen.getByText("2 routes")).toBeInTheDocument();
  });

  it("renders only nonempty layer sections", () => {
    setStatus({ data: status({ connections: [conn()] }) });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText("L1 cross-connects")).toBeInTheDocument();
    expect(screen.queryByText("L2 VLAN memberships")).not.toBeInTheDocument();
    expect(screen.queryByText("L3 route pins")).not.toBeInTheDocument();
  });

  it("treats a row without a layer tag as L1 (pre-phase-8 backend tolerance)", () => {
    setStatus({ data: status({ connections: [conn({ layer: undefined })] }) });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText("L1 cross-connects")).toBeInTheDocument();
    expect(screen.getByText("et1 to et2")).toBeInTheDocument();
  });

  it("an L2 row with a parked allocation shows VLAN unassigned", () => {
    setStatus({
      data: status({
        connections: [
          l2Conn({ vlan: null, status: "FAILED", retryable: true, last_error: "no allocation" }),
        ],
      }),
    });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText("port p3 VLAN unassigned")).toBeInTheDocument();
  });

  it("a retryable FAILED L2 membership row enables the Retry button", () => {
    setStatus({
      data: status({
        connections: [
          conn(),
          l2Conn({ status: "FAILED", retryable: true, last_error: "add_to_vlan boom" }),
        ],
      }),
    });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByRole("button", { name: /Retry failed/i })).toBeInTheDocument();
    expect(screen.getByText("add_to_vlan boom")).toBeInTheDocument();
    expect(screen.getByText("1 failed")).toBeInTheDocument();
  });

  it("a port holding an owed removal beside its new join shows both rows (issue #2132)", () => {
    setStatus({
      data: status({
        connections: [
          l2Conn({
            id: "m-old",
            vlan_assignment_id: "va-old",
            vlan: 101,
            status: "FAILED",
            intended: "RELEASED",
            retryable: true,
            last_error: "remove_from_vlan boom",
          }),
          l2Conn({ id: "m-new", vlan_assignment_id: "va-new", vlan: 102 }),
        ],
      }),
    });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText("port p3 VLAN 101")).toBeInTheDocument();
    expect(screen.getByText("port p3 VLAN 102")).toBeInTheDocument();
    expect(screen.getAllByText("release pending")).toHaveLength(1);
    expect(screen.getByText("remove_from_vlan boom")).toBeInTheDocument();
    expect(screen.getByText("1 failed")).toBeInTheDocument();
  });

  it("a FAILED row intended RELEASED shows the release-pending marker", () => {
    setStatus({
      data: status({
        connections: [
          l3Conn({
            status: "FAILED",
            intended: "RELEASED",
            retryable: true,
            last_error: "remove_route boom",
          }),
        ],
      }),
    });
    render(<ReservationWiringTab reservation={resv("COMPLETED")} statusLive />);
    expect(screen.getByText("release pending")).toBeInTheDocument();
  });

  it("clicking Retry failed calls the retry mutation with the reservation id", () => {
    setStatus({
      data: status({
        connections: [conn({ id: "c-f", status: "FAILED", retryable: true, last_error: "driver timeout" })],
      }),
    });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    fireEvent.click(screen.getByRole("button", { name: /Retry failed/i }));
    expect(retryMutate).toHaveBeenCalledTimes(1);
    expect(retryMutate).toHaveBeenCalledWith(RES_ID);
  });

  it("disables the Retry button while a retry is pending", () => {
    retryPending = true;
    setStatus({
      data: status({
        connections: [conn({ id: "c-f", status: "FAILED", retryable: true })],
      }),
    });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByRole("button", { name: /Retrying/i })).toBeDisabled();
  });
});

describe("ReservationWiringTab polling context (issue #1331)", () => {
  // Version n was saved on day n of July.
  function savedAt(n: number) {
    return `2026-07-0${n}T00:00:00Z`;
  }
  function fork(versionNumbers: number[]) {
    return {
      data: {
        versions: versionNumbers.map((n) => ({ id: `v-${n}`, version_number: n, created_at: savedAt(n) })),
      },
    };
  }

  it("reads the fork of an ACTIVE reservation with a topology and passes its newest version", () => {
    setStatus({ data: status() });
    forkMock.mockReturnValue(fork([1, 3, 2]));
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);

    expect(forkMock).toHaveBeenCalledWith(RES_ID, NOT_REFUSED);
    // The newest version's save dates a pending apply (the slow rate).
    expect(wiringStatusMock).toHaveBeenLastCalledWith(RES_ID, {
      reservationInFlightSince: null,
      latestForkVersion: 3,
      latestForkVersionSavedAt: Date.parse(savedAt(3)),
    });
  });

  it.each([
    ["a PENDING_PROVISION reservation", resv("PENDING_PROVISION"), Date.parse(UPDATED_AT)],
    ["an ACTIVE reservation without a topology", resv("ACTIVE", { topology_id: null }), null],
    ["a COMPLETED reservation", resv("COMPLETED"), null],
  ])("reads no fork for %s and says whether it is in flight", (_label, reservation, since) => {
    setStatus({ data: status() });
    render(<ReservationWiringTab reservation={reservation} statusLive />);

    expect(forkMock).toHaveBeenCalledWith(null, NOT_REFUSED);
    expect(wiringStatusMock).toHaveBeenLastCalledWith(RES_ID, {
      reservationInFlightSince: since,
      latestForkVersion: null,
      latestForkVersionSavedAt: null,
    });
  });

  it("a status that does not refresh never counts the reservation in flight", () => {
    // The modal passes the clicked row when its by-id read is not made (a
    // viewer who does not own it): that copy is frozen, so a PENDING_PROVISION
    // it shows must not keep the rows polling after provisioning ended.
    setStatus({ data: status() });
    render(<ReservationWiringTab reservation={resv("PENDING_PROVISION")} statusLive={false} />);
    expect(wiringStatusMock).toHaveBeenLastCalledWith(RES_ID, {
      reservationInFlightSince: null,
      latestForkVersion: null,
      latestForkVersionSavedAt: null,
    });
  });

  it("reads no fork for a viewer who neither owns the reservation nor is an admin", () => {
    setViewer("someone-else", "user");
    setStatus({ data: status() });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive={false} />);
    expect(forkMock).toHaveBeenCalledWith(null, NOT_REFUSED);
    expect(forkMock).not.toHaveBeenCalledWith(RES_ID, NOT_REFUSED);
  });

  it.each(["admin", "superadmin"])("reads the fork for a viewer with role %s who does not own the reservation", (role) => {
    setViewer("someone-else", role);
    setStatus({ data: status() });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive={false} />);
    expect(forkMock).toHaveBeenCalledWith(RES_ID, NOT_REFUSED);
  });

  it("an ACTIVE reservation past its end is in flight (the sweep owes it completion)", () => {
    setStatus({ data: status() });
    render(<ReservationWiringTab reservation={resv("ACTIVE", { end_time: "2001-01-01T00:00:00Z" })} statusLive />);
    // In flight since the end, the instant the sweep came to owe it a transition.
    expect(wiringStatusMock).toHaveBeenLastCalledWith(
      RES_ID,
      expect.objectContaining({ reservationInFlightSince: Date.parse("2001-01-01T00:00:00Z") }),
    );
  });

  it("a failed refresh keeps the rows and says the refresh failed", () => {
    setStatus({
      data: status({ connections: [conn()] }),
      isError: true,
      error: new Error("boom"),
      isFetching: false,
      refetch: vi.fn(),
    });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);

    expect(screen.getByText("leaf-a")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Could not refresh wiring status.");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("a failed first load still shows the load failure", () => {
    setStatus({ data: undefined, isError: true });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByRole("alert")).toHaveTextContent("Could not load wiring status.");
  });
});

// Issue #1772: a wiring row whose status the color table does not list takes
// the neutral pill, including a status named like an inherited object member.
describe("ReservationWiringTab status pill for a status named like an inherited member", () => {
  it.each(INHERITED_MEMBER_NAMES)("status %s takes the unlisted status's pill classes", (name) => {
    setStatus({
      data: status({
        connections: [
          conn({ id: "c-member", status: name as never, port_a: "et1", port_b: "et2" }),
          conn({ id: "c-other", status: "UNLISTED_STATUS" as never, port_a: "et3", port_b: "et4" }),
        ],
      }),
    });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    const pill = (text: string) => screen.getByText(text, { exact: true }).className;
    expect(pill("UNLISTED_STATUS")).toContain("bg-gray-100 text-gray-600");
    expect(pill(name)).toBe(pill("UNLISTED_STATUS"));
  });
});

// RES-FORK-21: an ACTIVE reservation whose wiring cabling refused says why in
// place of the empty line, and reads no fork while it does.
describe("ReservationWiringTab wiring refusal", () => {
  function refusal(overrides: Record<string, unknown> = {}) {
    return {
      reason: "port_claimed",
      retrying: true,
      ports: [{ device_id: "dev-aaaaaaaa-1", port: "eth1" }],
      other_ports: 0,
      refused_at: "2026-07-01T00:00:00Z",
      ...overrides,
    } as never;
  }

  function renderRefused(wiring_refusal: unknown, status: Reservation["status"] = "ACTIVE") {
    setStatus({ data: statusEmpty() });
    return render(
      <ReservationWiringTab
        reservation={resv(status, { wiring_refusal: wiring_refusal as never })}
        statusLive
      />,
    );
  }

  function statusEmpty() {
    return status({ connections: [], last_applied_fork_version: null });
  }

  function detail() {
    return screen.getByTestId("wiring-refusal-detail").textContent;
  }

  it("names the held port and says HERD tries again", () => {
    renderRefused(refusal());
    const notice = screen.getByRole("status");
    expect(notice).toHaveTextContent("Wiring was not set up.");
    expect(detail()).toBe(
      `Port eth1 on fw-01 is in use by another active booking. ${RETRYING}`,
    );
    expect(screen.queryByText(/No per-connection wiring/i)).not.toBeInTheDocument();
  });

  it("names a held port's device the listing lacks through the batch read, and one it answered without in words, never the id (issue #2141)", () => {
    batchNames = new Map([["0123456789abcdef", "inst-vm-1"]]);
    batchAsked.length = 0;
    renderRefused(
      refusal({
        ports: [
          { device_id: "0123456789abcdef", port: "eth9" },
          { device_id: "fedcba9876543210", port: "eth8" },
        ],
      }),
    );
    expect(detail()).toContain(
      "Ports eth9 on inst-vm-1 and eth8 on Hidden device are in use by other active bookings.",
    );
    expect(detail()).not.toContain("01234567");
    expect(detail()).not.toContain("fedcba98");
    // Only the ids the listing lacks are asked.
    expect(batchAsked.at(-1)?.sort()).toEqual(["0123456789abcdef", "fedcba9876543210"]);
    batchNames = new Map();
  });

  it.each([
    [1, "1 port this wiring needs is in use by another active booking."],
    [4, "4 ports this wiring needs are in use by other active bookings."],
  ])("counts %i held port(s) it does not name", (other_ports, sentence) => {
    renderRefused(refusal({ ports: [], other_ports }));
    expect(detail()).toBe(`${sentence} ${RETRYING}`);
  });

  it.each([
    [1, "1 other port this wiring needs is in use by another active booking."],
    [4, "4 other ports this wiring needs are in use by other active bookings."],
  ])("counts %i held port(s) it does not name after the ports it names", (other_ports, sentence) => {
    renderRefused(refusal({ other_ports }));
    expect(detail()).toBe(
      `Port eth1 on fw-01 is in use by another active booking. ${sentence} ${RETRYING}`,
    );
  });

  it("says the topology uses a device outside the reservation, and the recovery", () => {
    renderRefused(refusal({ reason: "device_not_in_reservation", retrying: false, ports: [] }));
    expect(detail()).toBe(
      "The topology uses a device that is not in this reservation. HERD does not keep trying by itself. " +
        "To fix it, add the missing device with Edit Resources, then open this reservation's Wiring tab again. " +
        "Or release this reservation and book again with every device the topology uses.",
    );
  });

  it.each(["other", "a_reason_from_a_later_server"])("reads the reason %s as could not be wired as drawn", (reason) => {
    renderRefused(refusal({ reason, retrying: false, ports: [] }));
    expect(detail()).toBe(
      "The topology could not be wired as drawn. HERD does not keep trying by itself. " +
        "To fix it, correct the topology and save it, then open this reservation's Wiring tab again. " +
        "If this notice stays, release this reservation and book again.",
    );
  });

  it("says the topology it was booked from was deleted, and to book from another", () => {
    renderRefused(refusal({ reason: "topology_gone", retrying: false, ports: [] }));
    expect(detail()).toBe(
      "The topology this reservation was booked from was deleted. HERD does not keep trying by itself. " +
        "Release this reservation and book again from another topology.",
    );
  });

  it("says HERD does not keep trying when a port claim is not retried", () => {
    renderRefused(refusal({ retrying: false }));
    expect(detail()).toBe(
      "Port eth1 on fw-01 is in use by another active booking. HERD does not keep trying by itself. " +
        "To try again, release this reservation and book again.",
    );
    expect(detail()).not.toContain("keeps trying");
  });

  it("still says wiring was refused, without details, for a refusal it cannot read", () => {
    renderRefused(refusal({ ports: [{ device_id: "d", port: { html: "<b>x</b>" } }] }));
    expect(screen.getByRole("status")).toHaveTextContent("Wiring was not set up.");
    expect(screen.queryByTestId("wiring-refusal-detail")).not.toBeInTheDocument();
    expect(screen.queryByText(/No per-connection wiring/i)).not.toBeInTheDocument();
  });

  it.each([
    ["null", null],
    ["missing", undefined],
  ])("shows the plain empty line when the refusal is %s", (_label, value) => {
    renderRefused(value);
    expect(screen.queryByTestId("wiring-refusal-notice")).not.toBeInTheDocument();
    expect(screen.getByText(/No per-connection wiring/i)).toBeInTheDocument();
  });

  it.each(["PENDING", "COMPLETED", "CANCELLED", "FAILED"] as const)(
    "shows nothing of a refusal on a %s reservation",
    (status) => {
      renderRefused(refusal(), status);
      expect(screen.queryByTestId("wiring-refusal-notice")).not.toBeInTheDocument();
      expect(screen.getByText(/No per-connection wiring/i)).toBeInTheDocument();
    },
  );

  it("renders markup in a port name as text", () => {
    const port = '<img src=x onerror="alert(1)">';
    const { container } = renderRefused(refusal({ ports: [{ device_id: "dev-aaaaaaaa-1", port }] }));
    expect(detail()).toContain(`Port ${port} on fw-01`);
    expect(container.querySelector("img")).toBeNull();
  });

  it("reads no fork while the server retries, and reads it once the refusal clears", () => {
    const { rerender } = renderRefused(refusal());
    expect(forkMock).toHaveBeenCalledWith(null, { whileRefused: true });
    expect(forkMock).not.toHaveBeenCalledWith(RES_ID, expect.anything());

    rerender(<ReservationWiringTab reservation={resv("ACTIVE", { wiring_refusal: null })} statusLive />);
    expect(forkMock).toHaveBeenLastCalledWith(RES_ID, NOT_REFUSED);
    expect(screen.queryByTestId("wiring-refusal-notice")).not.toBeInTheDocument();
  });

  it.each([
    ["a refusal the server does not retry", { reason: "device_not_in_reservation", retrying: false }],
    ["a refusal it cannot read", { retrying: "no", ports: null }],
  ])("reads the fork once, as a refused read, for %s", (_label, overrides) => {
    renderRefused(refusal(overrides));
    expect(forkMock).toHaveBeenCalledWith(RES_ID, { whileRefused: true });
    expect(forkMock).not.toHaveBeenCalledWith(null, expect.anything());
  });

  it("shows the notice above rows an earlier wiring left", () => {
    setStatus({ data: status({ connections: [conn()] }) });
    render(<ReservationWiringTab reservation={resv("ACTIVE", { wiring_refusal: refusal() })} statusLive />);
    expect(screen.getByTestId("wiring-refusal-notice")).toBeInTheDocument();
    expect(screen.getByText("et1 to et2")).toBeInTheDocument();
  });
});

// Issue #2139: a row is headed by its switch's name, never by any part of its id.
describe("ReservationWiringTab switch names", () => {
  // An id whose first 8 characters the old heading showed.
  const UNNAMED_ID = "7171ba23-0000-4000-8000-000000000001";

  function rowsOnEveryLayer(overrides: Partial<WiringConnectionStatus>) {
    return [
      conn({ id: "c-1", ...overrides }),
      l2Conn({ id: "m-1", port: "eth3", vlan: 1952, ...overrides }),
      l3Conn({ id: "r-1", ...overrides }),
    ];
  }

  it("a non-admin owner reads the row's switch name on every layer", () => {
    deviceNameMap = NON_ADMIN_NAMES;
    setStatus({ data: status({ connections: rowsOnEveryLayer({ switch_name: "core-sw-01" }) }) });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getAllByText("core-sw-01")).toHaveLength(3);
    expect(screen.queryByText(SWITCH_NAME_UNAVAILABLE_LABEL)).not.toBeInTheDocument();
    expect(screen.getByText("port eth3 VLAN 1952")).toBeInTheDocument();
  });

  it("the row's name is shown over the viewer's name map", () => {
    setStatus({ data: status({ connections: [conn({ switch_name: "core-sw-01" })] }) });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText("core-sw-01")).toBeInTheDocument();
    expect(screen.queryByText("leaf-a")).not.toBeInTheDocument();
  });

  it("an admin whose row came without a name reads it from the name map", () => {
    setViewer("admin-1", "admin");
    setStatus({ data: status({ connections: rowsOnEveryLayer({ switch_name: null }) }) });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getAllByText("leaf-a")).toHaveLength(3);
  });

  it("with no name anywhere every layer's row says so in words, and the id is only in its tooltip", () => {
    deviceNameMap = NON_ADMIN_NAMES;
    setStatus({
      data: status({
        connections: rowsOnEveryLayer({ switch_device_id: UNNAMED_ID, switch_name: null }),
      }),
    });
    const { container } = render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    const labels = screen.getAllByText(SWITCH_NAME_UNAVAILABLE_LABEL);
    expect(labels).toHaveLength(3);
    for (const label of labels) {
      expect(label).toHaveAttribute("title", `Switch id ${UNNAMED_ID}`);
    }
    // No part of the id is text a reader sees.
    expect(container.textContent).not.toContain(UNNAMED_ID.slice(0, 8));
  });

  it("a server older than the field, with no map entry, says the name is unavailable", () => {
    deviceNameMap = undefined;
    setStatus({ data: status({ connections: [conn({ switch_device_id: UNNAMED_ID })] }) });
    const { container } = render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText(SWITCH_NAME_UNAVAILABLE_LABEL)).toBeInTheDocument();
    expect(container.textContent).not.toContain(UNNAMED_ID.slice(0, 8));
  });

  it("a named row carries no id tooltip", () => {
    setStatus({ data: status({ connections: [conn({ switch_name: "core-sw-01" })] }) });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText("core-sw-01")).not.toHaveAttribute("title");
  });

  it("shows no part of the cable's id", () => {
    const cableId = "c0ffee12-0000-4000-8000-000000000002";
    setStatus({
      data: status({ connections: [conn({ switch_name: "core-sw-01", physical_connection_id: cableId })] }),
    });
    const { container } = render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(container.textContent).not.toContain(cableId.slice(0, 8));
    expect(container.textContent).not.toMatch(/cable/i);
  });

  describe("a port that is being joined", () => {
    const joining = (overrides: Partial<WiringConnectionStatus> = {}) =>
      l2Conn({
        status: "FAILED",
        intended: "ACTIVE",
        attempts: 0,
        last_error: "join started; its result is not recorded yet",
        retryable: true,
        in_progress: true,
        ...overrides,
      });

    const show = (...connections: WiringConnectionStatus[]) => {
      setStatus({ data: status({ connections }) });
      render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    };

    it("reads as connecting, with its VLAN, and not as failed", () => {
      show(joining());
      expect(screen.getByText("CONNECTING")).toHaveClass("bg-amber-100", "text-amber-800");
      expect(screen.getByText("Adding this port to the VLAN on the switch.")).toBeInTheDocument();
      expect(screen.getByText(/VLAN 101/)).toBeInTheDocument();
      expect(screen.queryByText("FAILED")).not.toBeInTheDocument();
      expect(screen.queryByText(/failed/i)).not.toBeInTheDocument();
      expect(screen.queryByText(/join started/)).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Retry failed" })).not.toBeInTheDocument();
    });

    it.each([
      ["l1", "ACTIVE", "CONNECTING", "Connecting these ports on the switch."],
      ["l1", "RELEASED", "DISCONNECTING", "Disconnecting these ports on the switch."],
      ["l2", "RELEASED", "DISCONNECTING", "Removing this port from the VLAN on the switch."],
      ["l3", "ACTIVE", "CONNECTING", "Configuring the routes on the switch."],
      ["l3", "RELEASED", "DISCONNECTING", "Removing the routes from the switch."],
    ] as const)("a change in progress on %s, intended %s, reads %s", (layer, intended, label, text) => {
      const make = { l1: conn, l2: l2Conn, l3: l3Conn }[layer];
      show(make({ status: "FAILED", intended, last_error: "started", retryable: true, in_progress: true }));
      expect(screen.getByText(label)).toHaveClass("bg-amber-100", "text-amber-800");
      expect(screen.getByText(text)).toBeInTheDocument();
      expect(screen.queryByText(/failed|release pending|started/i)).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Retry failed" })).not.toBeInTheDocument();
    });

    it("counts and offers to retry only the row that did fail", () => {
      show(joining(), joining({ id: "m-2", port: "et9", in_progress: false }));
      expect(screen.getByText("1 failed")).toBeInTheDocument();
      expect(screen.getByText("FAILED")).toBeInTheDocument();
      expect(screen.getByText(/join started/)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Retry failed" })).toBeInTheDocument();
    });
  });

  // WIRE-STATUS-15: a switch on the path, on which no port of the reservation waits.
  describe("a switch that does not have the VLAN yet", () => {
    const HINT = "on the path between the reservation's ports, and its VLAN is not there yet";
    const owed = (overrides: Partial<WiringConnectionStatus> = {}) =>
      l2Conn({
        id: "d-1",
        port: null,
        status: "FAILED",
        intended: "ACTIVE",
        attempts: 3,
        last_error: "create_vlan failed: driver login failed",
        retryable: true,
        in_progress: false,
        ...overrides,
      });

    const show = (...connections: WiringConnectionStatus[]) => {
      setStatus({ data: status({ connections }) });
      render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    };

    it("is failed beside joined ports, says what that means, and is retried", () => {
      show(l2Conn({ status: "ACTIVE" }), owed());
      expect(screen.getByText("VLAN 101 on this switch")).toBeInTheDocument();
      expect(screen.getByText("FAILED")).toBeInTheDocument();
      expect(screen.getByText("1 failed")).toBeInTheDocument();
      expect(screen.getByText("create_vlan failed: driver login failed")).toBeInTheDocument();
      expect(screen.getByText(HINT, { exact: false })).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Retry failed" }));
      expect(retryMutate).toHaveBeenCalledWith(RES_ID);
    });

    it("reads as connecting while the VLAN is created, and not as failed", () => {
      show(owed({ in_progress: true, attempts: 0, last_error: null }));
      expect(screen.getByText("CONNECTING")).toBeInTheDocument();
      expect(screen.getByText("Creating the VLAN on the switch.")).toBeInTheDocument();
      expect(screen.queryByText(/failed/i)).not.toBeInTheDocument();
      expect(screen.queryByText(HINT, { exact: false })).not.toBeInTheDocument();
    });

    it("says to save again when a retry does not help", () => {
      show(owed({ retryable: false, last_error: "recorded hop unresolvable" }));
      expect(screen.getByText(/Recovery is to re-save/)).toBeInTheDocument();
      expect(screen.queryByText(HINT, { exact: false })).not.toBeInTheDocument();
    });

    it("a port that failed keeps its own line and no such hint", () => {
      show(owed({ port: "p3" }));
      expect(screen.getByText("port p3 VLAN 101")).toBeInTheDocument();
      expect(screen.queryByText(HINT, { exact: false })).not.toBeInTheDocument();
    });
  });
});
