import { http, HttpResponse } from "msw";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter } from "react-router-dom";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, it, expect } from "vitest";
import { useAuthStore } from "@/stores/authStore";

import { server } from "../mocks/server";
import { ReservationRoutesTab } from "@/components/reservations/ReservationRoutesTab";

function renderWithProviders(node: ReactNode) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{node}</MemoryRouter>
    </QueryClientProvider>,
  );
}

const DEVICE_A = "aaaaaaaa-0000-0000-0000-000000000000";
const DEVICE_B = "bbbbbbbb-0000-0000-0000-000000000000";
const DEVICE_C = "cccccccc-0000-0000-0000-000000000000";

// Stand-in for /api/inventory/devices used by useAllDeviceNames. The hook walks
// pages until it sees a short page, so a single page under the limit suffices.
function deviceNamesHandler(items: { id: string; name: string }[]) {
  return http.get("/api/inventory/devices", () =>
    HttpResponse.json({ items, total: items.length, skip: 0, limit: 500 }),
  );
}

// Build a /api/cabling/pathfind/batch handler keyed on each pair in the body.
// Unmatched pairs come back unreachable, mirroring the real endpoint's no-path
// shape; results preserve request order.
function pathfindHandler(
  routes: Record<
    string,
    { reachable: boolean; hop_count: number; paths: unknown[] }
  >,
) {
  return http.post("/api/cabling/pathfind/batch", async ({ request }) => {
    const body = (await request.json()) as {
      pairs: { source_device_id: string; target_device_id: string }[];
    };
    const results = body.pairs.map((pair) => {
      const key = `${pair.source_device_id}::${pair.target_device_id}`;
      const match = routes[key] ?? { reachable: false, hop_count: 0, paths: [] };
      return {
        source_device_id: pair.source_device_id,
        target_device_id: pair.target_device_id,
        ...match,
      };
    });
    return HttpResponse.json({ results });
  });
}

describe("ReservationRoutesTab", () => {
  it("shows a hint when fewer than two devices are given", () => {
    renderWithProviders(<ReservationRoutesTab deviceIds={[DEVICE_A]} />);
    expect(
      screen.getByText("Routes require at least 2 devices."),
    ).toBeInTheDocument();
  });

  it("shows the discovering state while routes are loading", () => {
    server.use(
      deviceNamesHandler([]),
      http.post("/api/cabling/pathfind/batch", async () => {
        await new Promise(() => {});
        return HttpResponse.json({});
      }),
    );
    renderWithProviders(
      <ReservationRoutesTab deviceIds={[DEVICE_A, DEVICE_B]} />,
    );
    expect(screen.getByText("Discovering routes...")).toBeInTheDocument();
  });

  it("renders a reachable route card with device names and hop count", async () => {
    server.use(
      deviceNamesHandler([
        { id: DEVICE_A, name: "spine-1" },
        { id: DEVICE_B, name: "leaf-1" },
      ]),
      pathfindHandler({
        [`${DEVICE_A}::${DEVICE_B}`]: {
          reachable: true,
          hop_count: 2,
          paths: [
            [
              { device_id: DEVICE_A, port_in: null, port_out: "eth0" },
              { device_id: DEVICE_C, port_in: "eth1", port_out: "eth2" },
              { device_id: DEVICE_B, port_in: "eth3", port_out: null },
            ],
          ],
        },
      }),
    );
    renderWithProviders(
      <ReservationRoutesTab deviceIds={[DEVICE_A, DEVICE_B]} />,
    );

    // Header uses resolved device names from the device listing. The endpoint
    // names also appear in the hop chain, so each resolved name shows up twice
    // (card header plus its hop tile).
    await waitFor(() =>
      expect(screen.getAllByText("spine-1").length).toBeGreaterThan(0),
    );
    expect(screen.getAllByText("spine-1").length).toBe(2);
    expect(screen.getAllByText("leaf-1").length).toBe(2);
    // 2 hops -> plural label.
    expect(screen.getByText("2 hops")).toBeInTheDocument();
    // An intermediate hop the listing does not name is asked in the batch read;
    // unscripted here, it fails, and the hop reads words, never its id.
    await waitFor(() => expect(screen.getByText("Unknown device")).toBeInTheDocument());
    expect(document.body.textContent).not.toContain(DEVICE_C.slice(0, 8));
  });

  it("says what it shows: possible routes, one per device sequence, with the wiring on the Wiring tab, and asks pathfind with no port", async () => {
    let sentPairs: Record<string, unknown>[] = [];
    server.use(
      deviceNamesHandler([
        { id: DEVICE_A, name: "spine-1" },
        { id: DEVICE_B, name: "leaf-1" },
      ]),
      http.post("/api/cabling/pathfind/batch", async ({ request }) => {
        sentPairs = ((await request.json()) as { pairs: Record<string, unknown>[] }).pairs;
        return HttpResponse.json({
          results: [
            {
              source_device_id: DEVICE_A,
              target_device_id: DEVICE_B,
              reachable: true,
              hop_count: 2,
              paths: [
                [
                  { device_id: DEVICE_A, port_in: null, port_out: "eth6" },
                  { device_id: DEVICE_B, port_in: "eth6", port_out: null },
                ],
              ],
            },
          ],
        });
      }),
    );
    renderWithProviders(<ReservationRoutesTab deviceIds={[DEVICE_A, DEVICE_B]} />);

    expect(
      await screen.findByRole("heading", { level: 3, name: "Possible routes between these devices" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "The shortest chains of lab cables between each pair of booked devices: one route for each sequence of devices passed through, shown on the ports of the first such chain found, at most 256 routes per pair. What HERD wired for this reservation, and on which ports, is on the Wiring tab.",
      ),
    ).toBeInTheDocument();
    // The note's ports are the pathfind's own because the tab names no port.
    expect(sentPairs).toEqual([{ source_device_id: DEVICE_A, target_device_id: DEVICE_B }]);
  });

  it("renders an unreachable badge when no physical path exists", async () => {
    server.use(
      deviceNamesHandler([
        { id: DEVICE_A, name: "spine-1" },
        { id: DEVICE_B, name: "leaf-1" },
      ]),
      pathfindHandler({
        [`${DEVICE_A}::${DEVICE_B}`]: {
          reachable: false,
          hop_count: 0,
          paths: [],
        },
      }),
    );
    renderWithProviders(
      <ReservationRoutesTab deviceIds={[DEVICE_A, DEVICE_B]} />,
    );

    await waitFor(() =>
      expect(screen.getByText("Unreachable")).toBeInTheDocument(),
    );
    expect(
      screen.getByText("No physical path found between these devices."),
    ).toBeInTheDocument();
  });

  it("renders a redacted transit hop anonymously and never shows an id (issue #763)", async () => {
    server.use(
      deviceNamesHandler([
        { id: DEVICE_A, name: "spine-1" },
        { id: DEVICE_B, name: "leaf-1" },
      ]),
      pathfindHandler({
        [`${DEVICE_A}::${DEVICE_B}`]: {
          reachable: true,
          hop_count: 3,
          paths: [
            [
              { device_id: DEVICE_A, port_in: null, port_out: "eth0" },
              // What the server sends a non-admin for a transit device outside
              // their visibility: no id, no ports, hidden true.
              { device_id: null, port_in: null, port_out: null, hidden: true },
              { device_id: DEVICE_B, port_in: "eth3", port_out: null },
            ],
          ],
        },
      }),
    );
    renderWithProviders(
      <ReservationRoutesTab deviceIds={[DEVICE_A, DEVICE_B]} />,
    );

    // The card renders (a null device_id used to throw inside the hop label)
    // and the hidden hop still occupies its place in the chain.
    await waitFor(() =>
      expect(screen.getByText("Hidden device")).toBeInTheDocument(),
    );
    expect(screen.getByText("3 hops")).toBeInTheDocument();
    expect(screen.getAllByText("spine-1").length).toBe(2);
    expect(screen.queryByText("null")).not.toBeInTheDocument();
  });

  it("renders the error state when the batch pathfind request fails", async () => {
    server.use(
      deviceNamesHandler([]),
      http.post("/api/cabling/pathfind/batch", () =>
        HttpResponse.json({ detail: "boom" }, { status: 500 }),
      ),
    );
    renderWithProviders(
      <ReservationRoutesTab deviceIds={[DEVICE_A, DEVICE_B]} />,
    );

    // With one batch request, a request failure means no routes at all were
    // resolved; the tab surfaces its error state instead of guessing per pair.
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("Could not load routes. boom"),
    );
  });
});

// Issue #2141: a regular user's device listing holds only DUTs (INV-VIS-4), so
// their own instance devices and a switch granted to their group are named
// through one batch read for the ids it lacks; an id never stands in a name's
// place.
describe("ReservationRoutesTab names every device the viewer may read (issue #2141)", () => {
  const INSTANCE = "dddddddd-0000-0000-0000-000000000000";
  const GRANTED_SWITCH = "eeeeeeee-0000-0000-0000-000000000000";
  const GONE = "ffffffff-0000-0000-0000-000000000000";
  let batchBodies: string[][];

  function setRole(role: string) {
    useAuthStore.setState({
      user: { id: "me", role, username: "u", email: "u@example.com" },
      accessToken: "t",
      isAuthenticated: true,
    } as never);
  }

  function batchHandler(answer: Record<string, string> | "fail" | "hold", held?: Promise<void>) {
    return http.post("/api/inventory/devices/batch", async ({ request }) => {
      const { device_ids } = (await request.json()) as { device_ids: string[] };
      batchBodies.push([...device_ids].sort());
      if (answer === "fail") return HttpResponse.json({ detail: "x" }, { status: 503 });
      if (answer === "hold") {
        await held;
        return HttpResponse.json({ items: [] });
      }
      return HttpResponse.json({
        items: device_ids
          .filter((id) => id in answer)
          .map((id) => ({ id, name: answer[id], template_name: "t" })),
      });
    });
  }

  // A route from the user's DUT to their own instance device through a granted
  // switch, and a second pair through a device that no longer exists.
  const ROUTES = {
    [`${DEVICE_A}::${INSTANCE}`]: {
      reachable: true,
      hop_count: 2,
      paths: [
        [
          { device_id: DEVICE_A, port_in: null, port_out: "eth1" },
          { device_id: GRANTED_SWITCH, port_in: "Ethernet1", port_out: "Ethernet2" },
          { device_id: INSTANCE, port_in: "eth0", port_out: null },
        ],
      ],
    },
    [`${DEVICE_A}::${GONE}`]: {
      reachable: true,
      hop_count: 1,
      paths: [
        [
          { device_id: DEVICE_A, port_in: null, port_out: "eth2" },
          { device_id: GONE, port_in: "eth9", port_out: null },
        ],
      ],
    },
  };

  beforeEach(() => {
    batchBodies = [];
    setRole("user");
  });

  afterEach(() => setRole("user"));

  function hopTexts() {
    return Array.from(document.querySelectorAll(".bg-gray-50.text-center span")).map(
      (el) => el.textContent,
    );
  }

  it("names the instance device and the granted switch from one batch read, for the ids the listing lacks only", async () => {
    server.use(
      deviceNamesHandler([{ id: DEVICE_A, name: "dut-1" }]),
      pathfindHandler(ROUTES),
      batchHandler({ [INSTANCE]: "client-vm-584e356a-1", [GRANTED_SWITCH]: "core-sw-2" }),
    );
    renderWithProviders(<ReservationRoutesTab deviceIds={[DEVICE_A, INSTANCE, GONE]} />);
    await waitFor(() => expect(screen.getAllByText("core-sw-2")).toHaveLength(1));
    // The instance device heads its card with the DUT and the unreachable card
    // with the gone device, and ends its hop chain.
    expect(screen.getAllByText("client-vm-584e356a-1")).toHaveLength(3);
    expect(batchBodies).toEqual([[GRANTED_SWITCH, INSTANCE, GONE].sort()]);
    // The device the batch answered without is one a regular user may not see,
    // or one that no longer exists: Hidden device, in both cards and the hop.
    expect(screen.getAllByText("Hidden device")).toHaveLength(3);
    for (const id of [INSTANCE, GRANTED_SWITCH, GONE]) {
      expect(document.body.textContent).not.toContain(id.slice(0, 8));
    }
  });

  it("says Unknown device to an admin for an id the batch read answered without", async () => {
    setRole("admin");
    server.use(
      deviceNamesHandler([
        { id: DEVICE_A, name: "dut-1" },
        { id: INSTANCE, name: "client-vm-584e356a-1" },
        { id: GRANTED_SWITCH, name: "core-sw-2" },
      ]),
      pathfindHandler(ROUTES),
      batchHandler({}),
    );
    renderWithProviders(<ReservationRoutesTab deviceIds={[DEVICE_A, INSTANCE, GONE]} />);
    await waitFor(() => expect(screen.getAllByText("Unknown device")).toHaveLength(3));
    expect(batchBodies).toEqual([[GONE]]);
    expect(screen.queryByText("Hidden device")).toBeNull();
  });

  it("names a deleted device by the name the reservation kept (issue #2150)", async () => {
    setRole("user");
    server.use(
      deviceNamesHandler([{ id: DEVICE_A, name: "dut-1" }]),
      pathfindHandler(ROUTES),
      batchHandler({}),
    );
    renderWithProviders(
      <ReservationRoutesTab deviceIds={[DEVICE_A, INSTANCE, GONE]} keptNames={{ [GONE]: "vm-gone" }} />,
    );
    expect((await screen.findAllByText("vm-gone")).length).toBeGreaterThan(0);
  });

  it("says Loading name while the batch read is out and Unknown device when it fails, never the id", async () => {
    let release: () => void = () => {};
    const held = new Promise<void>((r) => {
      release = r;
    });
    server.use(
      deviceNamesHandler([{ id: DEVICE_A, name: "dut-1" }]),
      pathfindHandler(ROUTES),
      batchHandler("hold", held),
    );
    const view = renderWithProviders(
      <ReservationRoutesTab deviceIds={[DEVICE_A, INSTANCE, GONE]} />,
    );
    await waitFor(() => expect(batchBodies).toHaveLength(1));
    expect(hopTexts()).toEqual(["dut-1", "Loading name", "Loading name", "dut-1", "Loading name"]);
    release();
    view.unmount();

    batchBodies = [];
    server.use(batchHandler("fail"));
    renderWithProviders(<ReservationRoutesTab deviceIds={[DEVICE_A, INSTANCE, GONE]} />);
    await waitFor(() => expect(screen.getAllByText("Unknown device").length).toBeGreaterThan(0));
    expect(hopTexts()).toEqual(["dut-1", "Unknown device", "Unknown device", "dut-1", "Unknown device"]);
    expect(screen.queryByText("Hidden device")).toBeNull();
    for (const id of [INSTANCE, GRANTED_SWITCH, GONE]) {
      expect(document.body.textContent).not.toContain(id.slice(0, 8));
    }
  });

  it("keeps Hidden device for a hop the server redacted, and asks nothing for it", async () => {
    server.use(
      deviceNamesHandler([
        { id: DEVICE_A, name: "spine-1" },
        { id: DEVICE_B, name: "leaf-1" },
      ]),
      pathfindHandler({
        [`${DEVICE_A}::${DEVICE_B}`]: {
          reachable: true,
          hop_count: 2,
          paths: [
            [
              { device_id: DEVICE_A, port_in: null, port_out: "eth0" },
              { device_id: null, port_in: null, port_out: null, hidden: true },
              { device_id: DEVICE_B, port_in: "eth3", port_out: null },
            ],
          ],
        },
      }),
      batchHandler({}),
    );
    renderWithProviders(<ReservationRoutesTab deviceIds={[DEVICE_A, DEVICE_B]} />);
    await waitFor(() => expect(screen.getByText("Hidden device")).toBeInTheDocument());
    // The listing names both ends and the redacted hop has no id: no batch read.
    await new Promise((r) => setTimeout(r, 30));
    expect(batchBodies).toEqual([]);
  });
});
