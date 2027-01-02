import { http, HttpResponse } from "msw";
import { render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter } from "react-router-dom";
import type { ReactNode } from "react";
import { describe, it, expect, beforeEach } from "vitest";

import { server } from "../mocks/server";
import { tabTo } from "../rowNavigationHarness";
import { ReservationInventoryTab } from "@/components/reservations/ReservationInventoryTab";
import { useAuthStore } from "@/stores/authStore";
import { INHERITED_MEMBER_NAMES } from "../inheritedMemberNames";

function renderWithProviders(node: ReactNode, retry: false | number = false) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry }, mutations: { retry: false } },
  });
  const utils = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{node}</MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...utils, client };
}


const DEVICE_A = {
  id: "aaaaaaaa-0000-0000-0000-000000000001",
  name: "fw-edge-1",
  template_name: "FW-400",
  status: "RESERVED",
};
const DEVICE_B = {
  id: "bbbbbbbb-0000-0000-0000-000000000002",
  name: "sw-core-1",
  template_name: "Catalyst",
  status: "AVAILABLE",
};

// The all-device-names walker pages through GET /inventory/devices. A single
// short page (items.length < limit) terminates the walk, so one handler suffices.
function deviceListHandler(items: Array<Record<string, unknown>>) {
  return http.get("/api/inventory/devices", () =>
    HttpResponse.json({ items, total: items.length, skip: 0, limit: 500 }),
  );
}

function setRole(role: string) {
  useAuthStore.setState({
    user: { id: "me", role, username: "u", email: "u@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
}

beforeEach(() => {
  setRole("user");
  server.use(
    deviceListHandler([DEVICE_A, DEVICE_B]),
    http.get("/api/inventory/devices/:id", ({ params }) => {
      const id = params.id as string;
      const match = [DEVICE_A, DEVICE_B].find((d) => d.id === id);
      if (!match) return HttpResponse.json({ detail: "not found" }, { status: 404 });
      return HttpResponse.json(match);
    }),
    http.get("/api/inventory/devices/:id/ports", () => HttpResponse.json([])),
    http.get("/api/cabling/connections", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
    ),
  );
});

describe("ReservationInventoryTab", () => {
  it("renders the empty state when there are no devices", () => {
    renderWithProviders(<ReservationInventoryTab status="ACTIVE" deviceIds={[]} />);
    expect(
      screen.getByText("No devices in this reservation."),
    ).toBeInTheDocument();
    // The device-count header should not render in the empty case.
    expect(screen.queryByText(/^Devices \(/)).not.toBeInTheDocument();
  });

  it("renders a row per device with name, template, and status", async () => {
    renderWithProviders(
      <ReservationInventoryTab status="ACTIVE" deviceIds={[DEVICE_A.id, DEVICE_B.id]} />,
    );

    expect(screen.getByText("Devices (2)")).toBeInTheDocument();
    expect(await screen.findByText("fw-edge-1")).toBeInTheDocument();
    expect(screen.getByText("sw-core-1")).toBeInTheDocument();
    expect(screen.getByText("FW-400")).toBeInTheDocument();
    expect(screen.getByText("RESERVED")).toBeInTheDocument();
    expect(screen.getByText("AVAILABLE")).toBeInTheDocument();
  });

  it("expanding a row loads its ports and shows the no-ports state", async () => {
    renderWithProviders(<ReservationInventoryTab status="ACTIVE" deviceIds={[DEVICE_A.id]} />);

    const row = await screen.findByRole("button", { name: "fw-edge-1, ports" });
    // The ports detail (and its no-ports message) only mounts once expanded.
    expect(screen.queryByText("No ports")).not.toBeInTheDocument();

    fireEvent.click(row);

    expect(await screen.findByText("No ports")).toBeInTheDocument();
  });

  it("expanding a row renders ports and links connected peers", async () => {
    const PEER_PORT = "eth1/1";
    server.use(
      http.get("/api/inventory/devices/:id/ports", () =>
        HttpResponse.json([
          { id: "p1", name: "eth1/1", device_id: DEVICE_A.id },
          { id: "p2", name: "eth1/2", device_id: DEVICE_A.id },
        ]),
      ),
      http.get("/api/cabling/connections", () =>
        HttpResponse.json({
          items: [
            {
              id: "c1",
              device_a_id: DEVICE_A.id,
              port_a: PEER_PORT,
              device_b_id: DEVICE_B.id,
              port_b: "eth5/5",
              device_a_name: DEVICE_A.name,
              device_a_visible: true,
              device_b_name: DEVICE_B.name,
              device_b_visible: true,
            },
          ],
          total: 1,
          skip: 0,
          limit: 500,
        }),
      ),
    );

    renderWithProviders(<ReservationInventoryTab status="ACTIVE" deviceIds={[DEVICE_A.id]} />);
    const row = await screen.findByRole("button", { name: "fw-edge-1, ports" });
    fireEvent.click(row);

    // The connected port names the peer from the cable and links to its page.
    const link = await screen.findByRole("link", { name: /sw-core-1, eth5\/5/ });
    expect(link).toHaveAttribute("href", `/inventory/${DEVICE_B.id}`);
    // The unconnected port (eth1/2) renders without a link.
    expect(screen.getByText("eth1/2")).toBeInTheDocument();
  });

  it("a device with no ports shows No ports even when its connections read fails", async () => {
    server.use(
      http.get("/api/inventory/devices/:id/ports", () => HttpResponse.json([])),
      http.get("/api/cabling/connections", () =>
        HttpResponse.json({ detail: "cabling is restarting" }, { status: 503 }),
      ),
    );
    renderWithProviders(<ReservationInventoryTab status="ACTIVE" deviceIds={[DEVICE_A.id]} />);
    fireEvent.click(await screen.findByRole("button", { name: "fw-edge-1, ports" }));
    expect(await screen.findByText("No ports")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("a failed connections refresh keeps the peers under a refresh notice, with no alert", async () => {
    server.use(
      http.get("/api/inventory/devices/:id/ports", () =>
        HttpResponse.json([{ id: "p1", name: "eth1/1", device_id: DEVICE_A.id }]),
      ),
      http.get("/api/cabling/connections", () =>
        HttpResponse.json({
          items: [
            {
              id: "c1",
              device_a_id: DEVICE_A.id,
              port_a: "eth1/1",
              device_a_name: DEVICE_A.name,
              device_a_visible: true,
              device_b_id: DEVICE_B.id,
              port_b: "eth5/5",
              device_b_name: DEVICE_B.name,
              device_b_visible: true,
            },
          ],
          total: 1,
          skip: 0,
          limit: 500,
        }),
      ),
    );
    const { client } = renderWithProviders(<ReservationInventoryTab status="ACTIVE" deviceIds={[DEVICE_A.id]} />);
    fireEvent.click(await screen.findByRole("button", { name: "fw-edge-1, ports" }));
    expect(await screen.findByRole("link", { name: "sw-core-1, eth5/5" })).toBeInTheDocument();

    server.use(
      http.get("/api/cabling/connections", () =>
        HttpResponse.json({ detail: "cabling is restarting" }, { status: 503 }),
      ),
    );
    await client.invalidateQueries({ queryKey: ["connections"] });

    expect(await screen.findByRole("status")).toHaveTextContent(
      "Could not refresh this device's connections. cabling is restarting",
    );
    expect(screen.getByRole("link", { name: "sw-core-1, eth5/5" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  describe("keyboard disclosure (issue #1405)", () => {
    // One activation flips the state once; a second handler firing on the same
    // key would flip it back, so each expected state also proves one toggle.
    it.each([
      ["Enter", "{Enter}"],
      ["Space", " "],
    ])("Tab reaches the device header and %s toggles it, aria-expanded following", async (_label, key) => {
      const user = userEvent.setup();
      renderWithProviders(<ReservationInventoryTab status="ACTIVE" deviceIds={[DEVICE_A.id]} />);
      await screen.findByText("fw-edge-1");
      const header = screen.getByRole("button", { name: /^fw-edge-1/ });
      expect(header).toHaveAttribute("aria-expanded", "false");
      const panelId = header.getAttribute("aria-controls");
      expect(panelId).toBeTruthy();
      const panel = document.getElementById(panelId as string);
      expect(panel).not.toBeNull();

      await tabTo(user, header);
      await user.keyboard(key);
      expect(header).toHaveAttribute("aria-expanded", "true");
      // The ports detail mounts inside the panel the header controls.
      expect(await within(panel as HTMLElement).findByText("No ports")).toBeInTheDocument();

      await user.keyboard(key);
      expect(header).toHaveAttribute("aria-expanded", "false");
      expect(screen.queryByText("No ports")).not.toBeInTheDocument();
    });

    it("gives each device its own header with its own panel", async () => {
      renderWithProviders(
        <ReservationInventoryTab status="ACTIVE" deviceIds={[DEVICE_A.id, DEVICE_B.id]} />,
      );
      await screen.findByText("sw-core-1");
      const a = screen.getByRole("button", { name: /^fw-edge-1/ });
      const b = screen.getByRole("button", { name: /^sw-core-1/ });
      expect(a.getAttribute("aria-controls")).not.toBe(b.getAttribute("aria-controls"));

      fireEvent.click(a);
      expect(a).toHaveAttribute("aria-expanded", "true");
      expect(b).toHaveAttribute("aria-expanded", "false");
    });
  });

  it.each([
    ["user", 404, "Hidden device"],
    ["admin", 404, "Unknown device"],
    ["user", 500, "Unknown device"],
  ])(
    "a %s's row whose device read answers %d reads %s, never the id",
    async (role, status, words) => {
      setRole(role);
      const orphanId = "ffffffff-9999-9999-9999-999999999999";
      server.use(
        http.get("/api/inventory/devices/:id", () =>
          HttpResponse.json({ detail: "x" }, { status }),
        ),
      );
      renderWithProviders(<ReservationInventoryTab status="ACTIVE" deviceIds={[orphanId]} />);
      await waitFor(() => expect(screen.getByText(words)).toBeInTheDocument());
      expect(screen.getByText(words)).toHaveClass("text-gray-500");
      expect(document.body.textContent).not.toContain(orphanId.slice(0, 8));
    },
  );

  it.each([
    [404, "vm-1"],
    [200, "fw-edge-1"],
  ])(
    "a row whose device read answers %d reads %s when the reservation kept the name vm-1 (issue #2150)",
    async (status, text) => {
      server.use(
        http.get("/api/inventory/devices/:id", () => HttpResponse.json(DEVICE_A, { status })),
      );
      renderWithProviders(
        <ReservationInventoryTab status="ACTIVE"
          deviceIds={[DEVICE_A.id]}
          keptNames={{ [DEVICE_A.id]: "vm-1" }}
        />,
      );
      const title = (await screen.findByRole("button", { name: `${text}, ports` })).nextElementSibling;
      expect(title).toHaveTextContent(text);
      expect(title).toHaveClass("text-gray-800");
    },
  );

  it("a kept name never names the far end of a cable that the viewer may not read (issues #2150, #2154)", async () => {
    server.use(
      http.get("/api/inventory/devices/:id/ports", () =>
        HttpResponse.json([{ id: "p1", name: "eth1/1", device_id: DEVICE_A.id }]),
      ),
      http.get("/api/cabling/connections", () =>
        HttpResponse.json({
          items: [
            {
              id: "c1",
              device_a_id: DEVICE_A.id,
              port_a: "eth1/1",
              device_b_id: DEVICE_B.id,
              port_b: "eth5/5",
              device_a_name: DEVICE_A.name,
              device_a_visible: true,
              device_b_name: null,
              device_b_visible: false,
            },
          ],
          total: 1,
          skip: 0,
          limit: 500,
        }),
      ),
    );
    renderWithProviders(
      <ReservationInventoryTab status="ACTIVE"
        deviceIds={[DEVICE_A.id]}
        keptNames={{ [DEVICE_A.id]: "vm-1", [DEVICE_B.id]: "sw-kept" }}
      />,
    );
    fireEvent.click(await screen.findByRole("button", { name: "fw-edge-1, ports" }));
    const cell = (await screen.findByText("eth1/1")).closest("tr")!;
    expect(cell).toHaveTextContent("Hidden device, eth5/5");
    expect(document.body.textContent).not.toContain("sw-kept");
  });

  it("a row says Loading name while its device read is out", async () => {
    let release: () => void = () => {};
    const held = new Promise<void>((r) => {
      release = r;
    });
    server.use(
      http.get("/api/inventory/devices/:id", async () => {
        await held;
        return HttpResponse.json(DEVICE_A);
      }),
    );
    renderWithProviders(<ReservationInventoryTab status="ACTIVE" deviceIds={[DEVICE_A.id]} />);
    expect(screen.getByText("Loading name")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain(DEVICE_A.id.slice(0, 8));
    release();
    expect(await screen.findByText("fw-edge-1")).toBeInTheDocument();
  });

  it("a row whose device read answers a name of only white space reads Unnamed device", async () => {
    server.use(
      http.get("/api/inventory/devices/:id", () => HttpResponse.json({ ...DEVICE_A, name: " \t" })),
    );
    renderWithProviders(<ReservationInventoryTab status="ACTIVE" deviceIds={[DEVICE_A.id]} />);
    expect(await screen.findByText("Unnamed device")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain(DEVICE_A.id.slice(0, 8));
  });
});

// Issue #1772: a device whose status the color table does not list takes the
// neutral pill, including a status named like an inherited object member.
describe("ReservationInventoryTab status pill for a status named like an inherited member", () => {
  it("every such status takes the unlisted status's pill classes", async () => {
    const devices = [...INHERITED_MEMBER_NAMES, "UNLISTED_STATUS"].map((name, i) => ({
      id: `cccccccc-0000-0000-0000-${String(i).padStart(12, "0")}`,
      name: `dev-${i}`,
      template_name: "T",
      status: name,
    }));
    server.use(
      deviceListHandler(devices),
      http.get("/api/inventory/devices/:id", ({ params }) =>
        HttpResponse.json(devices.find((d) => d.id === params.id)),
      ),
    );
    renderWithProviders(<ReservationInventoryTab status="ACTIVE" deviceIds={devices.map((d) => d.id)} />);
    const pill = async (text: string) => (await screen.findByText(text, { exact: true })).className;
    const expected = await pill("UNLISTED_STATUS");
    expect(expected).toContain("bg-gray-100 text-gray-600");
    for (const name of INHERITED_MEMBER_NAMES) expect(await pill(name), name).toBe(expected);
  });
});
