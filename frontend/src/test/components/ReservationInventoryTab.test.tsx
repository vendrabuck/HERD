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

function renderWithProviders(node: ReactNode) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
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
    renderWithProviders(<ReservationInventoryTab deviceIds={[]} />);
    expect(
      screen.getByText("No devices in this reservation."),
    ).toBeInTheDocument();
    // The device-count header should not render in the empty case.
    expect(screen.queryByText(/^Devices \(/)).not.toBeInTheDocument();
  });

  it("renders a row per device with name, template, and status", async () => {
    renderWithProviders(
      <ReservationInventoryTab deviceIds={[DEVICE_A.id, DEVICE_B.id]} />,
    );

    expect(screen.getByText("Devices (2)")).toBeInTheDocument();
    expect(await screen.findByText("fw-edge-1")).toBeInTheDocument();
    expect(screen.getByText("sw-core-1")).toBeInTheDocument();
    expect(screen.getByText("FW-400")).toBeInTheDocument();
    expect(screen.getByText("RESERVED")).toBeInTheDocument();
    expect(screen.getByText("AVAILABLE")).toBeInTheDocument();
  });

  it("expanding a row loads its ports and shows the no-ports state", async () => {
    renderWithProviders(<ReservationInventoryTab deviceIds={[DEVICE_A.id]} />);

    const row = await screen.findByText("fw-edge-1");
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
            },
          ],
          total: 1,
          skip: 0,
          limit: 500,
        }),
      ),
    );

    renderWithProviders(<ReservationInventoryTab deviceIds={[DEVICE_A.id]} />);
    const row = await screen.findByText("fw-edge-1");
    fireEvent.click(row);

    // Connected port resolves the peer device name from the device listing and
    // links to its inventory detail page.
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
    renderWithProviders(<ReservationInventoryTab deviceIds={[DEVICE_A.id]} />);
    fireEvent.click(await screen.findByText("fw-edge-1"));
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
            { id: "c1", device_a_id: DEVICE_A.id, port_a: "eth1/1", device_b_id: DEVICE_B.id, port_b: "eth5/5" },
          ],
          total: 1,
          skip: 0,
          limit: 500,
        }),
      ),
    );
    const { client } = renderWithProviders(<ReservationInventoryTab deviceIds={[DEVICE_A.id]} />);
    fireEvent.click(await screen.findByText("fw-edge-1"));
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
      renderWithProviders(<ReservationInventoryTab deviceIds={[DEVICE_A.id]} />);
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
        <ReservationInventoryTab deviceIds={[DEVICE_A.id, DEVICE_B.id]} />,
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
      renderWithProviders(<ReservationInventoryTab deviceIds={[orphanId]} />);
      await waitFor(() => expect(screen.getByText(words)).toBeInTheDocument());
      expect(screen.getByText(words)).toHaveClass("text-gray-500");
      expect(document.body.textContent).not.toContain(orphanId.slice(0, 8));
    },
  );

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
    renderWithProviders(<ReservationInventoryTab deviceIds={[DEVICE_A.id]} />);
    expect(screen.getByText("Loading name")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain(DEVICE_A.id.slice(0, 8));
    release();
    expect(await screen.findByText("fw-edge-1")).toBeInTheDocument();
  });
});

// Issue #2141: the far end of a cable is named through the shared name source:
// the listing (for a regular user DUTs only) and one batch read for the peers it
// lacks, which names a switch granted to the user's group; a peer they may not
// see reads Hidden device, with no link; an id never stands in its place.
describe("ReservationInventoryTab names the far end of each cable (issue #2141)", () => {
  const DUT = { id: "aaaaaaaa-0000-0000-0000-000000000001", name: "dut-1", template_name: "T", status: "RESERVED" };
  const GRANTED = "bbbbbbbb-1111-0000-0000-000000000002";
  const UNGRANTED = "cccccccc-2222-0000-0000-000000000003";
  let batchBodies: string[][];

  function connections() {
    return http.get("/api/cabling/connections", () =>
      HttpResponse.json({
        items: [
          { id: "c1", device_a_id: DUT.id, port_a: "eth1", device_b_id: GRANTED, port_b: "Ethernet1" },
          { id: "c2", device_a_id: UNGRANTED, port_a: "Ethernet9", device_b_id: DUT.id, port_b: "eth2" },
        ],
        total: 2,
        skip: 0,
        limit: 500,
      }),
    );
  }

  function batch(answer: Record<string, string> | "fail" | Promise<void>) {
    return http.post("/api/inventory/devices/batch", async ({ request }) => {
      const { device_ids } = (await request.json()) as { device_ids: string[] };
      batchBodies.push([...device_ids].sort());
      if (answer instanceof Promise) {
        await answer;
        return HttpResponse.json({ items: [] });
      }
      if (answer === "fail") return HttpResponse.json({ detail: "down" }, { status: 503 });
      return HttpResponse.json({
        items: device_ids
          .filter((id) => id in answer)
          .map((id) => ({ id, name: answer[id], template_name: "t" })),
      });
    });
  }

  function peerCells() {
    return within(screen.getByRole("table"))
      .getAllByRole("row")
      .slice(1)
      .map((r) => r.querySelectorAll("td")[1].textContent);
  }

  beforeEach(() => {
    batchBodies = [];
    setRole("user");
    server.use(
      deviceListHandler([DUT]),
      http.get("/api/inventory/devices/:id", () => HttpResponse.json(DUT)),
      http.get("/api/inventory/devices/:id/ports", () =>
        HttpResponse.json([
          { id: "p1", name: "eth1", device_id: DUT.id },
          { id: "p2", name: "eth2", device_id: DUT.id },
        ]),
      ),
      connections(),
    );
  });

  async function expand() {
    renderWithProviders(<ReservationInventoryTab deviceIds={[DUT.id]} />);
    fireEvent.click(await screen.findByText("dut-1"));
  }

  it("names a granted switch from one batch read for the peers the listing lacks, and says Hidden device for one the user may not see", async () => {
    server.use(batch({ [GRANTED]: "core-sw-2" }));
    await expand();
    const link = await screen.findByRole("link", { name: "core-sw-2, Ethernet1" });
    expect(link).toHaveAttribute("href", `/inventory/${GRANTED}`);
    expect(peerCells()).toEqual(["core-sw-2, Ethernet1", "Hidden device, Ethernet9"]);
    // A peer the user cannot open is not a link.
    expect(screen.queryByRole("link", { name: /Hidden device/ })).toBeNull();
    expect(batchBodies).toEqual([[GRANTED, UNGRANTED].sort()]);
    for (const id of [GRANTED, UNGRANTED]) {
      expect(document.body.textContent).not.toContain(id.slice(0, 8));
    }
  });

  it("an admin's peer that the batch read answered without reads Unknown device", async () => {
    setRole("admin");
    server.use(batch({ [GRANTED]: "core-sw-2" }));
    await expand();
    await waitFor(() =>
      expect(peerCells()).toEqual(["core-sw-2, Ethernet1", "Unknown device, Ethernet9"]),
    );
  });

  it("says Loading name while the batch read is out, and Unknown device when it fails", async () => {
    let release: () => void = () => {};
    const held = new Promise<void>((r) => {
      release = r;
    });
    server.use(batch(held));
    await expand();
    await waitFor(() => expect(batchBodies).toHaveLength(1));
    expect(peerCells()).toEqual(["Loading name, Ethernet1", "Loading name, Ethernet9"]);
    release();
    await waitFor(() =>
      expect(peerCells()).toEqual(["Hidden device, Ethernet1", "Hidden device, Ethernet9"]),
    );
  });

  it("says Unknown device for each peer when the batch read fails, never the id", async () => {
    server.use(batch("fail"));
    await expand();
    await waitFor(() =>
      expect(peerCells()).toEqual(["Unknown device, Ethernet1", "Unknown device, Ethernet9"]),
    );
    expect(screen.queryByRole("link")).toBeNull();
    expect(document.body.textContent).not.toContain(GRANTED.slice(0, 8));
  });

  it("asks nothing when the listing names every peer", async () => {
    server.use(
      deviceListHandler([
        DUT,
        { id: GRANTED, name: "core-sw-2" },
        { id: UNGRANTED, name: "edge-sw-9" },
      ]),
      batch({}),
    );
    await expand();
    await waitFor(() =>
      expect(peerCells()).toEqual(["core-sw-2, Ethernet1", "edge-sw-9, Ethernet9"]),
    );
    expect(batchBodies).toEqual([]);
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
    renderWithProviders(<ReservationInventoryTab deviceIds={devices.map((d) => d.id)} />);
    const pill = async (text: string) => (await screen.findByText(text, { exact: true })).className;
    const expected = await pill("UNLISTED_STATUS");
    expect(expected).toContain("bg-gray-100 text-gray-600");
    for (const name of INHERITED_MEMBER_NAMES) expect(await pill(name), name).toBe(expected);
  });
});
