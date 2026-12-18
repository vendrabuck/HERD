import { http, HttpResponse } from "msw";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter } from "react-router-dom";
import type { ReactNode } from "react";
import { describe, it, expect } from "vitest";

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

    // Header uses resolved device names from useAllDeviceNames. The endpoint
    // names also appear in the hop chain, so each resolved name shows up twice
    // (card header plus its hop tile).
    await waitFor(() =>
      expect(screen.getAllByText("spine-1").length).toBeGreaterThan(0),
    );
    expect(screen.getAllByText("spine-1").length).toBe(2);
    expect(screen.getAllByText("leaf-1").length).toBe(2);
    // 2 hops -> plural label.
    expect(screen.getByText("2 hops")).toBeInTheDocument();
    // Intermediate hop with an unknown name falls back to the id prefix.
    expect(screen.getByText(DEVICE_C.slice(0, 8))).toBeInTheDocument();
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
      expect(screen.getByText("Failed to load routes.")).toBeInTheDocument(),
    );
  });
});
