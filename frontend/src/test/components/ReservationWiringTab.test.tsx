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
vi.mock("@/api/inventory", () => ({
  useAllDeviceNames: () => ({ data: new Map([["sw-1", "leaf-a"]]) }),
}));

import { ReservationWiringTab } from "@/components/reservations/ReservationWiringTab";
import { useAuthStore } from "@/stores/authStore";
import { INHERITED_MEMBER_NAMES } from "../inheritedMemberNames";

const RES_ID = "res-1";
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
    expect(screen.getByText(/Failed to load wiring status/i)).toBeInTheDocument();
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

    expect(forkMock).toHaveBeenCalledWith(RES_ID);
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

    expect(forkMock).toHaveBeenCalledWith(null);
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
    expect(forkMock).toHaveBeenCalledWith(null);
    expect(forkMock).not.toHaveBeenCalledWith(RES_ID);
  });

  it.each(["admin", "superadmin"])("reads the fork for a viewer with role %s who does not own the reservation", (role) => {
    setViewer("someone-else", role);
    setStatus({ data: status() });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive={false} />);
    expect(forkMock).toHaveBeenCalledWith(RES_ID);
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
    expect(screen.queryByText("Failed to load wiring status.")).not.toBeInTheDocument();
  });

  it("a failed first load still shows the load failure", () => {
    setStatus({ data: undefined, isError: true });
    render(<ReservationWiringTab reservation={resv("ACTIVE")} statusLive />);
    expect(screen.getByText("Failed to load wiring status.")).toBeInTheDocument();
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
