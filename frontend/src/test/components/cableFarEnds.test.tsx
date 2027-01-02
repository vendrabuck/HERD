import { http, HttpResponse } from "msw";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import type { ReactElement } from "react";
import { beforeEach, describe, expect, it } from "vitest";

import { createQueryClient } from "@/lib/createQueryClient";
import { PortsSection } from "@/components/devices/PortsSection";
import { ReservationInventoryTab } from "@/components/reservations/ReservationInventoryTab";
import { InventoryPage } from "@/pages/InventoryPage";
import { useAuthStore } from "@/stores/authStore";
import type { ListedConnection } from "@/types/connection.types";
import { flushPending } from "../flushPending";
import { server } from "../mocks/server";

// Issue #2154: the far end of a cable reads the same on the device page, the
// Inventory list, and a reservation's Inventory tab. Every case runs in all three.

const DUT = "aaaaaaaa-0000-4000-8000-000000000001";
const FAR = "bbbbbbbb-1111-4000-8000-000000000002";
const DUT_NAME = "dut-1";

const PLACES: [string, () => ReactElement, () => Promise<void>][] = [
  ["the device page", () => <PortsSection deviceId={DUT} />, async () => {}],
  [
    "the Inventory list",
    () => <InventoryPage />,
    async () => {
      fireEvent.click(await screen.findByLabelText("Expand ports"));
    },
  ],
  [
    "the reservation's Inventory tab",
    () => <ReservationInventoryTab status="ACTIVE" deviceIds={[DUT]} />,
    async () => {
      fireEvent.click(await screen.findByRole("button", { name: `${DUT_NAME}, ports` }));
    },
  ],
];

type Far = { name: string | null; visible: boolean };

function cable(port: string, far: Far, farSide: "a" | "b" = "b", n = 1): ListedConnection {
  const near = { id: DUT, port, name: DUT_NAME, visible: true };
  const other = { id: FAR, port: `p${n}`, ...far };
  const [a, b] = farSide === "b" ? [near, other] : [other, near];
  return {
    id: `cable-${port}-${n}`,
    device_a_id: a.id,
    port_a: a.port,
    device_a_name: a.name,
    device_a_visible: a.visible,
    device_b_id: b.id,
    port_b: b.port,
    device_b_name: b.name,
    device_b_visible: b.visible,
    connection_type: "ethernet",
    notes: null,
    sharing: "exclusive",
    created_by: "admin",
    created_at: "2026-01-01T00:00:00Z",
    modified_by: null,
    updated_at: null,
  };
}

let requests: string[];

function serve(cables: ListedConnection[], ports: string[] = ["eth0"]) {
  const device = {
    id: DUT,
    name: DUT_NAME,
    template_id: "t",
    template_name: "Server",
    topology_type: "PHYSICAL",
    status: "AVAILABLE",
    field_data: {},
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  };
  server.use(
    http.get("/api/inventory/devices", () =>
      HttpResponse.json({ items: [device], total: 1, skip: 0, limit: 50 }),
    ),
    http.get(`/api/inventory/devices/${DUT}`, () => HttpResponse.json(device)),
    http.get("/api/inventory/devices/:id/ports", () =>
      HttpResponse.json(
        ports.map((name) => ({ id: name, name, device_id: DUT, template_id: "pt", field_data: {} })),
      ),
    ),
    http.get("/api/inventory/templates", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
    ),
    http.get("/api/cabling/connections", () =>
      HttpResponse.json({ items: cables, total: cables.length, skip: 0, limit: 500 }),
    ),
    // The Inventory list's expanded row holds the device's information panel, whose
    // health and groups reads each show an alert of their own when they fail.
    http.get(`/api/execution/device-health/${DUT}`, () =>
      HttpResponse.json({
        device_id: DUT,
        last_polled_at: null,
        last_status: "UNKNOWN",
        last_run_id: null,
        consecutive_failures: 0,
        next_poll_at: null,
      }),
    ),
    http.get(`/api/inventory/device-groups/device/${DUT}`, () => HttpResponse.json([])),
  );
}

beforeEach(() => {
  useAuthStore.setState({
    user: { id: "me", role: "user", username: "u", email: "u@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
  requests = [];
  server.events.removeAllListeners();
  server.events.on("request:start", ({ request }) => {
    const url = new URL(request.url);
    requests.push(`${request.method} ${url.pathname}${url.search}`);
  });
});

describe.each(PLACES)("the far end of a cable on %s", (_, place, open) => {
  let client: ReturnType<typeof createQueryClient>;

  async function show() {
    client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>{place()}</MemoryRouter>
      </QueryClientProvider>,
    );
    await open();
  }

  async function cell(port = "eth0"): Promise<HTMLElement> {
    await show();
    let found: HTMLElement | undefined;
    await waitFor(() => {
      const row = screen.getByText(port, { selector: "td" }).closest("tr")!;
      found = [...row.querySelectorAll("td")].find((td) => /, p\d/.test(td.textContent ?? ""));
      expect(found).toBeDefined();
    });
    return found!;
  }

  it.each(["a", "b"] as const)(
    "a far end the viewer may read is a link to its page, named (far end on side %s)",
    async (side) => {
      serve([cable("eth0", { name: "core-sw", visible: true }, side)]);
      const link = within(await cell()).getByRole("link", { name: "core-sw, p1" });
      expect(link).toHaveAttribute("href", `/inventory/${FAR}`);
    },
  );

  it.each(["a", "b"] as const)(
    "one the viewer may not see is its name as plain text, with no link (far end on side %s)",
    async (side) => {
      serve([cable("eth0", { name: "core-sw", visible: false }, side)]);
      const td = await cell();
      expect(td).toHaveTextContent(/^core-sw, p1$/);
      expect(within(td).queryByRole("link")).toBeNull();
      expect(document.body.innerHTML).not.toContain(FAR);
    },
  );

  // Null and not readable is what cabling answers for a hidden device cabled to
  // anything but a device under test the viewer may read (TOPO-CONN-15): the
  // words a hidden device has elsewhere.
  it.each([
    [null, "Hidden device"],
    ["", "Unnamed device"],
    ["  ", "Unnamed device"],
  ])("a name of %j reads %s, with the cable's port, and never the id", async (name, words) => {
    serve([cable("eth0", { name, visible: false })]);
    const td = await cell();
    expect(td).toHaveTextContent(new RegExp(`^${words}, p1$`));
    expect(within(td).queryByRole("link")).toBeNull();
    expect(document.body.textContent).not.toContain(FAR.slice(0, 8));
  });

  it("a readable far end whose name could not be read keeps its link, under the words", async () => {
    serve([cable("eth0", { name: null, visible: true })]);
    const link = within(await cell()).getByRole("link", { name: "Unknown device, p1" });
    expect(link).toHaveAttribute("href", `/inventory/${FAR}`);
    expect(document.body.textContent).not.toContain(FAR.slice(0, 8));
  });

  it("a cable from a cabling service that answers no names reads Unknown device, with no link", async () => {
    const { device_b_name: _name, device_b_visible: _visible, ...older } = cable("eth0", {
      name: null,
      visible: false,
    });
    serve([older as ListedConnection]);
    const td = await cell();
    expect(td).toHaveTextContent(/^Unknown device, p1$/);
    expect(within(td).queryByRole("link")).toBeNull();
  });

  it("two cables on one port both show", async () => {
    serve([
      cable("eth0", { name: "sw-one", visible: false }, "b", 1),
      cable("eth0", { name: "sw-two", visible: true }, "a", 2),
    ]);
    const td = await cell();
    expect(td).toHaveTextContent("sw-one, p1");
    expect(within(td).getByRole("link", { name: "sw-two, p2" })).toBeInTheDocument();
  });

  it("a cable between two ports of the device shows on both", async () => {
    serve(
      [{ ...cable("p1", { name: DUT_NAME, visible: true }), device_b_id: DUT, port_b: "p2" }],
      ["p1", "p2"],
    );
    expect(await cell("p1")).toHaveTextContent(`${DUT_NAME}, p2`);
    const other = screen.getByText("p2", { selector: "td" }).closest("tr")!;
    expect(other).toHaveTextContent(`${DUT_NAME}, p1`);
  });

  /** What Connected To, the last column, reads for the port; null with no table shown. */
  const connectedTo = () =>
    screen.queryByText("eth0", { selector: "td" })?.closest("tr")?.lastElementChild?.textContent ??
    null;

  it("no port reads as not cabled while the cable read is out", async () => {
    serve([]);
    server.use(http.get("/api/cabling/connections", () => new Promise<never>(() => {})));
    await show();
    await flushPending();
    expect(screen.getByText("Loading ports...")).toBeInTheDocument();
    expect([null, "Loading ports..."]).toContain(connectedTo());
  });

  it("no port reads as not cabled when the cable read fails, and the shared error shows", async () => {
    serve([]);
    server.use(
      http.get("/api/cabling/connections", () => HttpResponse.json({ detail: "x" }, { status: 500 })),
    );
    await show();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load this device's connections.",
    );
    expect([null, "Could not load"]).toContain(connectedTo());
  });

  it("a port with no cable reads as not cabled once the cable read has answered", async () => {
    serve([]);
    await show();
    await waitFor(() => expect(connectedTo()).toMatch(/^(-|Not connected)$/));
  });

  it("a failed refresh keeps the far ends and says so", async () => {
    serve([cable("eth0", { name: "core-sw", visible: false })]);
    const td = await cell();
    server.use(
      http.get("/api/cabling/connections", () => HttpResponse.json({ detail: "x" }, { status: 500 })),
    );
    void client.invalidateQueries({ queryKey: ["connections"] });
    expect(
      await screen.findByText("Could not refresh this device's connections.", { exact: false }),
    ).toBeInTheDocument();
    expect(td).toHaveTextContent("core-sw, p1");
  });

  it("forty cables cost one cable read and no name read", async () => {
    const ports = Array.from({ length: 40 }, (_unused, n) => `eth${n}`);
    serve(
      ports.map((p, n) => cable(p, { name: `sw-${n}`, visible: false }, "b", n)),
      ports,
    );
    expect(await cell("eth39")).toHaveTextContent("sw-39, p39");
    const to = (part: string) => requests.filter((r) => r.includes(part));
    expect(to("/cabling/connections")).toHaveLength(1);
    expect(to("/devices/batch")).toEqual([]);
    // No walk of the device list for names (the Inventory page's own list aside).
    expect(to("/inventory/devices?").filter((r) => r.includes("limit=500"))).toEqual([]);
  });
});
