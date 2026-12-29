import { render, screen, waitFor, within, fireEvent } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { useState, type ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";
import { http, HttpResponse } from "msw";

import { server } from "../mocks/server";
import { EquipmentBrowser } from "@/components/equipment-browser/EquipmentBrowser";
import { useAuthStore } from "@/stores/authStore";
import {
  ADD_DEVICE_PATH,
  ALL_MATCHING_ON_CANVAS_TEXT,
  ALL_ON_CANVAS_TEXT,
  NO_FILTER_MATCH_TEXT,
  NO_VISIBLE_DEVICES_TEXT,
} from "@/lib/deviceEmptyState";
import type { Device } from "@/types/device.types";
import type { CanvasAddRequest } from "@/lib/canvasAdd";
import { ownerDeviceAccess, type OwnerDeviceAnswer } from "@/lib/ownerDeviceAccess";

// EquipmentBrowser is data-driven through TanStack Query hooks:
// useTemplates("device") and useTemplates("dynamic") read GET /api/inventory/templates,
// useAllDevices({...}) reads GET /api/inventory/devices.
// Both walk a paginated { items, total } envelope, so the MSW handlers
// below return that shape. We drive the component end to end through MSW
// rather than mocking the hooks, which exercises the real query wiring.

function makeDevice(overrides: Partial<Device>): Device {
  return {
    id: "dev-1",
    name: "device-1",
    template_id: "tmpl-1",
    template_name: "EX2200",
    template_icon: null,
    template_vendor: null,
    template_model: null,
    template_part_number: null,
    topology_type: "PHYSICAL",
    status: "AVAILABLE",
    field_data: {},
    field_data_withheld: false,
    exclusive: false,
    driver_id: null,
    driver_name: null,
    driver_sha256: null,
    driver_filename: null,
    connection_type: null,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    created_by: null,
    created_by_name: null,
    modified_by: null,
    modified_by_name: null,
    poll_interval_seconds: null,
    resolved_poll_interval_seconds: null,
    ...overrides,
  };
}

function paginate<T>(items: T[]) {
  return { items, total: items.length, skip: 0, limit: 500 };
}

// Register the templates handler with an empty list by default so individual
// tests only need to override the devices endpoint they care about.
function stubTemplates(items: { id: string; name: string }[] = []) {
  server.use(
    http.get("/api/inventory/templates", () => HttpResponse.json(paginate(items))),
  );
}

// The browser now issues two template queries (template_type=device for the
// filter dropdown, template_type=dynamic for the dynamic section); this stub
// answers each with its own list.
function stubTemplatesByType(byType: Record<string, Array<Record<string, unknown>>>) {
  server.use(
    http.get("/api/inventory/templates", ({ request }) => {
      const type = new URL(request.url).searchParams.get("template_type") ?? "";
      return HttpResponse.json(paginate(byType[type] ?? []));
    }),
  );
}

function stubDevices(devices: Device[]) {
  server.use(
    http.get("/api/inventory/devices", () => HttpResponse.json(paginate(devices))),
  );
}

function renderWithProviders(ui: ReactNode) {
  const client = createQueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  // A router for the admin empty state's Add Device link.
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

function setRole(role: string | null) {
  useAuthStore.setState({
    user: role ? { id: "u1", role, username: "someone", email: "someone@example.com" } : null,
  } as never);
}

afterEach(() => setRole(null));

describe("EquipmentBrowser", () => {
  it("renders the header, search input, and filter controls", async () => {
    stubTemplates([{ id: "tmpl-1", name: "EX2200" }]);
    stubDevices([]);

    renderWithProviders(<EquipmentBrowser />);

    expect(screen.getByText("Equipment Browser")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("Search devices...")).toBeInTheDocument();
    expect(screen.getByLabelText("Template filter")).toBeInTheDocument();
    expect(screen.getByLabelText("Topology type filter")).toBeInTheDocument();

    // Template options are populated from useTemplates once the query resolves.
    await waitFor(() =>
      expect(
        within(screen.getByLabelText("Template filter")).getByRole("option", {
          name: "EX2200",
        }),
      ).toBeInTheDocument(),
    );
  });

  it("shows the access explanation, not a filter message, when the answer is empty and no filter is set", async () => {
    stubTemplates();
    stubDevices([]);

    renderWithProviders(<EquipmentBrowser />);

    const empty = await screen.findByTestId("equipment-empty");
    expect(empty.textContent).toBe(NO_VISIBLE_DEVICES_TEXT);
    expect(screen.queryByText(NO_FILTER_MATCH_TEXT)).not.toBeInTheDocument();
  });

  it("says no devices match, for the same empty answer, once a search is typed", async () => {
    stubTemplates();
    stubDevices([]);

    renderWithProviders(<EquipmentBrowser />);

    // No filter yet: the access explanation.
    await screen.findByText(NO_VISIBLE_DEVICES_TEXT);

    // Typing a search term makes a filter active; an empty result now reads as
    // "filter matched nothing", never the access explanation.
    await userEvent.type(screen.getByPlaceholderText("Search devices..."), "nomatch");

    await waitFor(() =>
      expect(screen.getByTestId("equipment-empty").textContent).toBe(NO_FILTER_MATCH_TEXT),
    );
    expect(screen.queryByText(NO_VISIBLE_DEVICES_TEXT)).not.toBeInTheDocument();
  });

  it("sends the typed search to the devices request and lists only what it returns", async () => {
    // Issue #1148: every other case answers each devices request the same way,
    // so a palette that never sent `search` passed them all. This handler
    // filters on the query parameter like the real list route does.
    stubTemplates();
    const alpha = makeDevice({ id: "dev-alpha", name: "alpha-switch" });
    const beta = makeDevice({ id: "dev-beta", name: "beta-router" });
    const searches: (string | null)[] = [];
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        const search = new URL(request.url).searchParams.get("search");
        searches.push(search);
        const items = [alpha, beta].filter((d) => !search || d.name.includes(search));
        return HttpResponse.json(paginate(items));
      }),
    );

    renderWithProviders(<EquipmentBrowser />);
    expect(await screen.findByText("alpha-switch")).toBeInTheDocument();
    expect(screen.getByText("beta-router")).toBeInTheDocument();

    await userEvent.type(screen.getByPlaceholderText("Search devices..."), "beta");

    await waitFor(() => expect(screen.queryByText("alpha-switch")).not.toBeInTheDocument());
    expect(screen.getByText("beta-router")).toBeInTheDocument();
    expect(searches).toContain("beta");
  });

  it("shows an error message when the devices request fails", async () => {
    stubTemplates();
    server.use(
      http.get("/api/inventory/devices", () =>
        HttpResponse.json({ detail: "boom" }, { status: 500 }),
      ),
    );

    renderWithProviders(<EquipmentBrowser />);

    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load devices. boom");
  });

  it("renders a device card per returned device with its topology badge", async () => {
    stubTemplates();
    stubDevices([
      makeDevice({ id: "d1", name: "phys-fw", topology_type: "PHYSICAL" }),
      makeDevice({ id: "d2", name: "cloud-fw", topology_type: "CLOUD" }),
    ]);

    renderWithProviders(<EquipmentBrowser />);

    expect(await screen.findByText("phys-fw")).toBeInTheDocument();
    expect(screen.getByText("cloud-fw")).toBeInTheDocument();
    expect(screen.getByText("PHY")).toBeInTheDocument();
    expect(screen.getByText("CLD")).toBeInTheDocument();
  });

  it("renders the device's template icon image when one is set", async () => {
    stubTemplates();
    stubDevices([
      makeDevice({ id: "d1", name: "iconed", template_icon: "/icons/ex2200.svg" }),
    ]);

    renderWithProviders(<EquipmentBrowser />);

    const img = (await screen.findByAltText("EX2200")) as HTMLImageElement;
    expect(img.tagName).toBe("IMG");
    expect(img.src).toContain("/icons/ex2200.svg");
  });

  it("drags an available device card with the device payload and copy effect", async () => {
    stubTemplates();
    stubDevices([makeDevice({ id: "d1", name: "grabbable", status: "AVAILABLE" })]);

    renderWithProviders(<EquipmentBrowser />);

    const card = (await screen.findByText("grabbable")).closest("[draggable]") as HTMLElement;
    expect(card).toHaveAttribute("draggable", "true");

    const dataTransfer = { setData: vi.fn(), effectAllowed: "" };
    fireEvent.dragStart(card, { dataTransfer });

    expect(dataTransfer.setData).toHaveBeenCalledWith(
      "application/herd-device",
      expect.stringContaining('"id":"d1"'),
    );
    expect(dataTransfer.effectAllowed).toBe("copy");
  });

  it("refuses to start a drag for an unavailable device card", async () => {
    stubTemplates();
    stubDevices([
      makeDevice({ id: "d1", name: "unavailable-card", status: "RESERVED", exclusive: false }),
    ]);

    renderWithProviders(<EquipmentBrowser />);

    const card = (await screen.findByText("unavailable-card")).closest(
      "[draggable]",
    ) as HTMLElement;
    // Non-draggable in the DOM, and title explains why.
    expect(card).toHaveAttribute("draggable", "false");
    expect(card).toHaveAttribute("title", "Not available: RESERVED");

    const dataTransfer = { setData: vi.fn(), effectAllowed: "" };
    const preventDefault = vi.fn();
    fireEvent.dragStart(card, { dataTransfer, preventDefault });

    // The handler's early return means setData is never reached.
    expect(dataTransfer.setData).not.toHaveBeenCalled();
  });

  it("filters devices by template via the template select", async () => {
    stubTemplates([{ id: "tmpl-1", name: "EX2200" }]);
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        const templateId = new URL(request.url).searchParams.get("template_id");
        const items =
          templateId === "tmpl-1"
            ? [makeDevice({ id: "d1", name: "matched-by-template" })]
            : [makeDevice({ id: "d2", name: "unfiltered" })];
        return HttpResponse.json(paginate(items));
      }),
    );

    renderWithProviders(<EquipmentBrowser />);

    await screen.findByText("unfiltered");

    await userEvent.selectOptions(screen.getByLabelText("Template filter"), "tmpl-1");

    expect(await screen.findByText("matched-by-template")).toBeInTheDocument();
    expect(screen.queryByText("unfiltered")).not.toBeInTheDocument();
  });

  it("filters devices by topology type via the topology select", async () => {
    stubTemplates();
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        const topo = new URL(request.url).searchParams.get("topology_type");
        const items =
          topo === "CLOUD"
            ? [makeDevice({ id: "d1", name: "cloud-only", topology_type: "CLOUD" })]
            : [makeDevice({ id: "d2", name: "all-topos" })];
        return HttpResponse.json(paginate(items));
      }),
    );

    renderWithProviders(<EquipmentBrowser />);

    await screen.findByText("all-topos");

    await userEvent.selectOptions(screen.getByLabelText("Topology type filter"), "CLOUD");

    expect(await screen.findByText("cloud-only")).toBeInTheDocument();
    expect(screen.queryByText("all-topos")).not.toBeInTheDocument();
  });

  it("excludes devices already placed on the canvas", async () => {
    stubTemplates();
    stubDevices([
      makeDevice({ id: "on-canvas", name: "already-placed" }),
      makeDevice({ id: "free", name: "still-free" }),
    ]);

    renderWithProviders(<EquipmentBrowser canvasDeviceIds={["on-canvas"]} />);

    expect(await screen.findByText("still-free")).toBeInTheDocument();
    expect(screen.queryByText("already-placed")).not.toBeInTheDocument();
  });

  it("hides exclusive reserved devices when the show-reserved toggle is off", async () => {
    stubTemplates();
    stubDevices([
      makeDevice({
        id: "res",
        name: "reserved-exclusive",
        exclusive: true,
        status: "RESERVED",
      }),
      makeDevice({ id: "avail", name: "available-one", status: "AVAILABLE" }),
    ]);

    renderWithProviders(<EquipmentBrowser />);

    // Default: toggle on, both devices visible.
    expect(await screen.findByText("reserved-exclusive")).toBeInTheDocument();
    expect(screen.getByText("available-one")).toBeInTheDocument();

    // Turning the toggle off filters out the exclusive reserved device only.
    await userEvent.click(screen.getByRole("checkbox"));

    await waitFor(() =>
      expect(screen.queryByText("reserved-exclusive")).not.toBeInTheDocument(),
    );
    expect(screen.getByText("available-one")).toBeInTheDocument();
  });

  it("renders dynamic templates in their own section as drag sources", async () => {
    stubTemplatesByType({
      device: [],
      dynamic: [{ id: "dt-1", name: "Ubuntu VM", icon: null, template_type: "dynamic" }],
    });
    stubDevices([]);

    renderWithProviders(<EquipmentBrowser />);

    expect(await screen.findByText("Dynamic templates (1)")).toBeInTheDocument();
    expect(screen.getByText("Ubuntu VM")).toBeInTheDocument();
    expect(screen.getByText("DYN")).toBeInTheDocument();

    // Dragging a template card stages the dynamic-template payload, a separate
    // MIME type from the device drag. Scoped to the card containing the
    // template's own name: "Drag onto canvas" titles both this card and the
    // always-present network-element cards below it (ADR 0012).
    const card = screen.getByText("Ubuntu VM").closest("[draggable]") as HTMLElement;
    const setData = vi.fn();
    fireEvent.dragStart(card, { dataTransfer: { setData, effectAllowed: "" } });
    expect(setData).toHaveBeenCalledWith(
      "application/herd-dynamic-template",
      JSON.stringify({ id: "dt-1", name: "Ubuntu VM", icon: null }),
    );
  });

  it("collapses and re-expands the dynamic templates section", async () => {
    stubTemplatesByType({
      device: [],
      dynamic: [{ id: "dt-1", name: "Ubuntu VM", icon: null, template_type: "dynamic" }],
    });
    stubDevices([]);

    renderWithProviders(<EquipmentBrowser />);

    const toggle = await screen.findByRole("button", { name: /Dynamic templates \(1\)/ });
    expect(screen.getByText("Ubuntu VM")).toBeInTheDocument();

    await userEvent.click(toggle);
    expect(screen.queryByText("Ubuntu VM")).not.toBeInTheDocument();

    await userEvent.click(toggle);
    expect(screen.getByText("Ubuntu VM")).toBeInTheDocument();
  });

  it("omits the dynamic templates section when no dynamic templates exist", async () => {
    stubTemplatesByType({ device: [{ id: "tmpl-1", name: "EX2200" }], dynamic: [] });
    stubDevices([makeDevice({})]);

    renderWithProviders(<EquipmentBrowser />);

    // Wait for the data to land, then assert the section is absent entirely.
    expect(await screen.findByText("device-1")).toBeInTheDocument();
    expect(screen.queryByText(/Dynamic templates/)).not.toBeInTheDocument();
  });

  describe("Network elements section (ADR 0012 Editing surface)", () => {
    it("renders unconditionally, with no fetch and no absent-when-empty case", async () => {
      // Unlike dynamic templates, the four types are static: no template
      // stub returns anything and the section still renders.
      stubTemplates();
      stubDevices([]);

      renderWithProviders(<EquipmentBrowser />);

      expect(await screen.findByText("Network elements")).toBeInTheDocument();
      expect(screen.getByText("VLAN segment")).toBeInTheDocument();
      expect(screen.getByText("Subnet")).toBeInTheDocument();
      expect(screen.getByText("External cloud")).toBeInTheDocument();
      expect(screen.getByText("Patch trunk")).toBeInTheDocument();
    });

    it("drags a card with the application/herd-network-element MIME carrying element_type and a default label", async () => {
      stubTemplates();
      stubDevices([]);

      renderWithProviders(<EquipmentBrowser />);
      await screen.findByText("Network elements");

      const card = screen.getByText("VLAN segment").closest("[draggable]") as HTMLElement;
      const setData = vi.fn();
      fireEvent.dragStart(card, { dataTransfer: { setData, effectAllowed: "" } });

      expect(setData).toHaveBeenCalledWith(
        "application/herd-network-element",
        JSON.stringify({ element_type: "vlan_segment", label: "VLAN segment" }),
      );
    });

    it("collapses and re-expands the network elements section", async () => {
      stubTemplates();
      stubDevices([]);

      renderWithProviders(<EquipmentBrowser />);
      const toggle = await screen.findByRole("button", { name: "Network elements" });
      expect(screen.getByText("VLAN segment")).toBeInTheDocument();

      await userEvent.click(toggle);
      expect(screen.queryByText("VLAN segment")).not.toBeInTheDocument();

      await userEvent.click(toggle);
      expect(screen.getByText("VLAN segment")).toBeInTheDocument();
    });
  });
});

// Issue #1323: the keyboard way to put an item on the canvas. Every row offers
// an "Add to canvas" button while the canvas is editable; a read-only canvas
// (no onAddToCanvas) offers none.
describe("EquipmentBrowser empty states (issue #1334)", () => {
  const ADMIN_MANAGED_TEXT =
    "No devices with a Management driver yet. Add one under Administration, Add Device.";

  it.each([
    ["user", NO_VISIBLE_DEVICES_TEXT],
    ["an unknown role", NO_VISIBLE_DEVICES_TEXT],
    ["no account loaded", NO_VISIBLE_DEVICES_TEXT],
    ["admin", ADMIN_MANAGED_TEXT],
    ["superadmin", ADMIN_MANAGED_TEXT],
  ])("with no filter and an empty answer, %s reads the copy for that role", async (who, text) => {
    setRole(who === "no account loaded" ? null : who === "an unknown role" ? "auditor" : who);
    stubTemplates();
    stubDevices([]);

    renderWithProviders(<EquipmentBrowser />);

    const empty = await screen.findByTestId("equipment-empty");
    expect(empty.textContent).toBe(text);
    expect(empty.textContent).not.toMatch(/seed/i);
    const link = within(empty).queryByRole("link", { name: "Add Device" });
    if (text === ADMIN_MANAGED_TEXT) {
      expect(link).toHaveAttribute("href", ADD_DEVICE_PATH);
      expect(empty.textContent).not.toContain("device group");
    } else {
      expect(link).not.toBeInTheDocument();
    }
  });

  it.each(["user", "admin", "superadmin"])(
    "a %s whose filter matched nothing reads the no-match line, never the role copy",
    async (role) => {
      setRole(role);
      stubTemplates();
      server.use(
        http.get("/api/inventory/devices", ({ request }) => {
          const topo = new URL(request.url).searchParams.get("topology_type");
          return HttpResponse.json(
            paginate(topo === "CLOUD" ? [] : [makeDevice({ id: "d1", name: "phys-only" })]),
          );
        }),
      );

      renderWithProviders(<EquipmentBrowser />);
      await screen.findByText("phys-only");

      await userEvent.selectOptions(screen.getByLabelText("Topology type filter"), "CLOUD");

      await waitFor(() =>
        expect(screen.getByTestId("equipment-empty").textContent).toBe(NO_FILTER_MATCH_TEXT),
      );
      expect(screen.queryByRole("link", { name: "Add Device" })).not.toBeInTheDocument();
    },
  );

  it("says every device is on the canvas when the canvas holds all of them, for any role", async () => {
    setRole("user");
    stubTemplates();
    stubDevices([makeDevice({ id: "a", name: "a" }), makeDevice({ id: "b", name: "b" })]);

    renderWithProviders(<EquipmentBrowser canvasDeviceIds={["a", "b"]} />);

    const empty = await screen.findByTestId("equipment-empty");
    expect(empty.textContent).toBe(ALL_ON_CANVAS_TEXT);
  });

  it("says every matching device is on the canvas when a search found only placed ones", async () => {
    setRole("admin");
    stubTemplates();
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        const search = new URL(request.url).searchParams.get("search");
        return HttpResponse.json(
          paginate(
            search === "a"
              ? [makeDevice({ id: "a", name: "a" })]
              : [makeDevice({ id: "a", name: "a" }), makeDevice({ id: "b", name: "b" })],
          ),
        );
      }),
    );

    renderWithProviders(<EquipmentBrowser canvasDeviceIds={["a"]} />);
    await screen.findByText("b");

    await userEvent.type(screen.getByPlaceholderText("Search devices..."), "a");

    await waitFor(() =>
      expect(screen.getByTestId("equipment-empty").textContent).toBe(ALL_MATCHING_ON_CANVAS_TEXT),
    );
  });

  it("says no devices match when the show-reserved toggle hides the rest", async () => {
    setRole("user");
    stubTemplates();
    stubDevices([
      makeDevice({ id: "placed", name: "placed" }),
      makeDevice({ id: "held", name: "held", exclusive: true, status: "RESERVED" }),
    ]);

    renderWithProviders(<EquipmentBrowser canvasDeviceIds={["placed"]} />);
    await screen.findByText("held");

    await userEvent.click(screen.getByRole("checkbox"));

    await waitFor(() =>
      expect(screen.getByTestId("equipment-empty").textContent).toBe(NO_FILTER_MATCH_TEXT),
    );
  });

  it.each(["user", "admin"])("shows no empty state to a %s while the devices load", async (role) => {
    setRole(role);
    stubTemplates();
    server.use(
      http.get("/api/inventory/devices", async () => {
        await new Promise(() => {});
        return HttpResponse.json(paginate([]));
      }),
    );

    renderWithProviders(<EquipmentBrowser />);

    expect(await screen.findByText("Loading devices...")).toBeInTheDocument();
    expect(screen.queryByTestId("equipment-empty")).not.toBeInTheDocument();
  });

  it.each(["user", "admin"])("shows the failure, not an empty state, to a %s when the load fails", async (role) => {
    setRole(role);
    stubTemplates();
    server.use(
      http.get("/api/inventory/devices", () => HttpResponse.json({ detail: "boom" }, { status: 500 })),
    );

    renderWithProviders(<EquipmentBrowser />);

    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load devices. boom");
    expect(screen.queryByTestId("equipment-empty")).not.toBeInTheDocument();
  });
});

describe("EquipmentBrowser Add to canvas (issue #1323)", () => {
  function stubAll(devices: Device[]) {
    stubTemplatesByType({
      device: [],
      dynamic: [{ id: "dyn-1", name: "Ubuntu VM", icon: null, template_type: "dynamic" }],
    });
    stubDevices(devices);
  }

  // Mirrors the editor: a device the canvas took is hidden from the list.
  function Harness({ onAdd }: { onAdd: (r: CanvasAddRequest) => boolean }) {
    const [ids, setIds] = useState<string[]>([]);
    return (
      <EquipmentBrowser
        canvasDeviceIds={ids}
        onAddToCanvas={(request) => {
          const took = onAdd(request);
          if (took && request.kind === "device") setIds((prev) => [...prev, request.device.id]);
          return took;
        }}
      />
    );
  }

  it("offers one named add button per device, dynamic template, and network element row", async () => {
    stubAll([makeDevice({ id: "d1", name: "fw-1" }), makeDevice({ id: "d2", name: "fw-2" })]);
    renderWithProviders(<EquipmentBrowser onAddToCanvas={() => true} />);

    expect(await screen.findByRole("button", { name: "Add to canvas: fw-1" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add to canvas: fw-2" })).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Add to canvas: Ubuntu VM" })).toBeInTheDocument();
    for (const label of ["VLAN segment", "Subnet", "External cloud", "Patch trunk"]) {
      expect(screen.getByRole("button", { name: `Add to canvas: ${label}` })).toHaveAttribute(
        "title",
        "Add to canvas",
      );
    }
    expect(screen.getByText("Drag onto the canvas, or press + to add")).toBeInTheDocument();
  });

  it("renders no add button at all without onAddToCanvas (a read-only canvas)", async () => {
    stubAll([makeDevice({ id: "d1", name: "fw-1" })]);
    renderWithProviders(<EquipmentBrowser />);

    expect(await screen.findByText("fw-1")).toBeInTheDocument();
    await screen.findByText("Ubuntu VM");
    expect(screen.queryAllByRole("button", { name: /^Add to canvas/ })).toHaveLength(0);
    expect(screen.getByText("Drag devices onto canvas")).toBeInTheDocument();
  });

  it("Enter on a row's button sends that row's item, one request kind per section", async () => {
    const device = makeDevice({ id: "d1", name: "fw-1" });
    stubAll([device]);
    const onAdd = vi.fn(() => true);
    renderWithProviders(<EquipmentBrowser onAddToCanvas={onAdd} />);

    const deviceButton = await screen.findByRole("button", { name: "Add to canvas: fw-1" });
    deviceButton.focus();
    await userEvent.keyboard("{Enter}");
    expect(onAdd).toHaveBeenLastCalledWith({ kind: "device", device });

    (await screen.findByRole("button", { name: "Add to canvas: Ubuntu VM" })).focus();
    await userEvent.keyboard("{Enter}");
    expect(onAdd).toHaveBeenLastCalledWith({
      kind: "dynamicTemplate",
      template: { id: "dyn-1", name: "Ubuntu VM", icon: null },
    });

    screen.getByRole("button", { name: "Add to canvas: Subnet" }).focus();
    await userEvent.keyboard(" ");
    expect(onAdd).toHaveBeenLastCalledWith({ kind: "networkElement", element_type: "subnet", label: "Subnet" });
    expect(onAdd).toHaveBeenCalledTimes(3);
  });

  it("an unavailable device's button stays focusable, says why, and sends nothing", async () => {
    stubAll([makeDevice({ id: "d1", name: "busy-fw", status: "RESERVED" })]);
    const onAdd = vi.fn(() => true);
    renderWithProviders(<EquipmentBrowser onAddToCanvas={onAdd} />);

    const button = await screen.findByRole("button", { name: "Add to canvas: busy-fw" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).not.toBeDisabled();
    expect(button).toHaveAccessibleDescription("Not available: RESERVED");
    button.focus();
    expect(button).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    await userEvent.click(button);
    expect(onAdd).not.toHaveBeenCalled();
  });

  it("addDisabled disables every add button", async () => {
    stubAll([makeDevice({ id: "d1", name: "fw-1" })]);
    renderWithProviders(<EquipmentBrowser onAddToCanvas={() => true} addDisabled />);

    expect(await screen.findByRole("button", { name: "Add to canvas: fw-1" })).toBeDisabled();
    expect(await screen.findByRole("button", { name: "Add to canvas: Ubuntu VM" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Add to canvas: Subnet" })).toBeDisabled();
  });

  it("after a device is added, focus moves to the next row's button, then the last row's, then the search field", async () => {
    stubAll([
      makeDevice({ id: "d1", name: "fw-1" }),
      makeDevice({ id: "d2", name: "fw-2" }),
      makeDevice({ id: "d3", name: "fw-3" }),
    ]);
    renderWithProviders(<Harness onAdd={() => true} />);

    (await screen.findByRole("button", { name: "Add to canvas: fw-1" })).focus();
    await userEvent.keyboard("{Enter}");
    await waitFor(() => expect(screen.getByRole("button", { name: "Add to canvas: fw-2" })).toHaveFocus());
    expect(screen.queryByText("fw-1")).not.toBeInTheDocument();

    screen.getByRole("button", { name: "Add to canvas: fw-3" }).focus();
    await userEvent.keyboard("{Enter}");
    await waitFor(() => expect(screen.getByRole("button", { name: "Add to canvas: fw-2" })).toHaveFocus());

    await userEvent.keyboard("{Enter}");
    await waitFor(() => expect(screen.getByLabelText("Search devices")).toHaveFocus());
  });

  it("when the canvas refuses the add, the row stays and focus stays on its button", async () => {
    stubAll([makeDevice({ id: "d1", name: "fw-1" }), makeDevice({ id: "d2", name: "fw-2" })]);
    renderWithProviders(<Harness onAdd={() => false} />);

    const button = await screen.findByRole("button", { name: "Add to canvas: fw-1" });
    button.focus();
    await userEvent.keyboard("{Enter}");
    expect(screen.getByText("fw-1")).toBeInTheDocument();
    expect(button).toHaveFocus();
  });

  it("a refused add never moves focus later, when that device leaves the list some other way", async () => {
    stubAll([makeDevice({ id: "d1", name: "fw-1" }), makeDevice({ id: "d2", name: "fw-2" })]);
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const ui = (ids: string[]) => (
      <QueryClientProvider client={client}>
        <EquipmentBrowser canvasDeviceIds={ids} onAddToCanvas={() => false} />
      </QueryClientProvider>
    );
    const view = render(ui([]));

    const button = await screen.findByRole("button", { name: "Add to canvas: fw-1" });
    button.focus();
    await userEvent.keyboard("{Enter}");
    // The device reaches the canvas by a drag instead.
    view.rerender(ui(["d1"]));
    await waitFor(() => expect(screen.queryByText("fw-1")).not.toBeInTheDocument());
    expect(screen.getByRole("button", { name: "Add to canvas: fw-2" })).not.toHaveFocus();
  });
});

// Issue #2169: in live edit the palette marks the devices the reservation's
// owner cannot see, in the way it marks an unavailable one.
describe("EquipmentBrowser marks what the reservation's owner cannot see (issue #2169)", () => {
  const REASON = "\u2068alice\u2069 cannot see this device";
  const reservation = { owner_name: "alice", device_ids: ["d-held"] };
  const DEVICES = [
    makeDevice({ id: "d-seen", name: "fw-seen" }),
    makeDevice({ id: "d-held", name: "fw-held" }),
    makeDevice({ id: "d-hidden", name: "fw-hidden" }),
    makeDevice({ id: "d-hidden-busy", name: "fw-hidden-busy", status: "RESERVED" }),
  ];
  const access = (answer: OwnerDeviceAnswer | undefined, failed = false) =>
    ownerDeviceAccess(reservation, answer, failed);
  const SEES_ONE = access({ judged: true, visible: new Set(["d-seen"]) });
  const button = (name: string) => screen.findByRole("button", { name: `Add to canvas: ${name}` });

  beforeEach(() => {
    stubTemplates();
    stubDevices(DEVICES);
  });

  it("marks exactly the devices outside the answer that are not on the reservation", async () => {
    const onAdd = vi.fn(() => true);
    renderWithProviders(<EquipmentBrowser onAddToCanvas={onAdd} ownerAccess={SEES_ONE} />);
    for (const name of ["fw-hidden", "fw-hidden-busy"]) {
      const add = await button(name);
      expect(add).toHaveAttribute("aria-disabled", "true");
      expect(add).not.toBeDisabled();
      expect(add).toHaveAccessibleDescription(REASON);
      add.focus();
      expect(add).toHaveFocus();
      await userEvent.keyboard("{Enter}");
      await userEvent.click(add);
    }
    expect(onAdd).not.toHaveBeenCalled();
    for (const name of ["fw-seen", "fw-held"]) {
      expect(await button(name)).not.toHaveAttribute("aria-disabled");
    }
    expect(screen.queryByTestId("owner-access-notice")).toBeNull();
  });

  it("starts no drag of a marked card, and says why on it", async () => {
    renderWithProviders(<EquipmentBrowser ownerAccess={SEES_ONE} />);
    const card = (await screen.findByText("fw-hidden")).closest("[draggable]") as HTMLElement;
    expect(card).toHaveAttribute("draggable", "false");
    expect(card).toHaveAttribute("title", REASON);
    const dataTransfer = { setData: vi.fn(), effectAllowed: "" };
    fireEvent.dragStart(card, { dataTransfer });
    expect(dataTransfer.setData).not.toHaveBeenCalled();
  });

  it.each([
    ["loading", false],
    ["failed", true],
  ])("while the answer is %s, marks nothing, and shows the line only for a failure", async (_, failed) => {
    renderWithProviders(
      <EquipmentBrowser onAddToCanvas={() => true} ownerAccess={access(undefined, failed)} />,
    );
    expect(await button("fw-hidden")).not.toHaveAttribute("aria-disabled");
    expect(screen.queryByTestId("owner-access-notice")?.textContent).toBe(
      failed ? "Could not check which devices alice can see. The save checks it." : undefined,
    );
  });

  it("marks nothing and shows no line when nothing is judged, or outside live edit", async () => {
    for (const ownerAccess of [access({ judged: false }), undefined]) {
      const { unmount } = renderWithProviders(
        <EquipmentBrowser onAddToCanvas={() => true} ownerAccess={ownerAccess} />,
      );
      expect(await button("fw-hidden")).not.toHaveAttribute("aria-disabled");
      expect(await button("fw-hidden-busy")).toHaveAccessibleDescription("Not available: RESERVED");
      expect(screen.queryByTestId("owner-access-notice")).toBeNull();
      unmount();
    }
  });
});
