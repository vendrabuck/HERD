import { http, HttpResponse } from "msw";
import { render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest";

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});

// react-hot-toast is mocked so the success/error branches can be asserted
// without rendering a live toaster.
const toastSuccess = vi.fn();
const toastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: { success: (m: string) => toastSuccess(m), error: (m: string) => toastError(m) },
}));

// useNavigate is stubbed so the Back button and post-delete navigation can be
// asserted without a real router transition.
const navigate = vi.fn();
vi.mock("react-router-dom", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react-router-dom")>();
  return { ...actual, useNavigate: () => navigate };
});

// The real auth store is used (not a module mock) so client.ts's request
// interceptor can still call useAuthStore.getState(). Admin user is seeded in
// beforeEach via setState so the Edit and Delete controls render.
import { useAuthStore } from "@/stores/authStore";

// Heavy sub-components are exercised in their own suites. Stub them to keep
// this test focused on DevicePage's own logic (header, edit form, delete flow).
vi.mock("@/components/devices/DynamicFieldRenderer", () => ({
  DynamicFieldRenderer: () => <div data-testid="dynamic-field-renderer" />,
}));
vi.mock("@/components/devices/PortsSection", () => ({
  PortsSection: ({ deviceId }: { deviceId: string }) => (
    <div data-testid="ports-section">{deviceId}</div>
  ),
}));
vi.mock("@/components/device-config/DeviceConfigSection", () => ({
  DeviceConfigSection: ({ deviceId }: { deviceId: string }) => (
    <div data-testid="device-config-section">{deviceId}</div>
  ),
}));
vi.mock("@/components/inventory/DeviceInfoPanel", () => ({
  DeviceInfoPanel: ({ device }: { device: { name: string } }) => (
    <div data-testid="device-info-panel">{device.name}</div>
  ),
}));

import { server } from "../mocks/server";
import { DevicePage } from "@/pages/DevicePage";

const DEVICE_ID = "dev-1234";

const DEVICE = {
  id: DEVICE_ID,
  name: "core-fw-01",
  template_id: "tmpl-1",
  template_name: "PA-Series",
  template_icon: null,
  template_vendor: "Acme",
  template_model: "X1",
  template_part_number: "PN-1",
  topology_type: "PHYSICAL",
  status: "AVAILABLE",
  field_data: { mgmt_ip: "10.0.0.1", secret: "hunter2", enabled: true },
  exclusive: false,
  driver_id: null,
  driver_name: null,
  connection_type: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  created_by: null,
  created_by_name: null,
  modified_by: null,
  modified_by_name: null,
  poll_interval_seconds: null,
  resolved_poll_interval_seconds: null,
};

let lastClient: QueryClient | null = null;

const TEMPLATE = {
  id: "tmpl-1",
  name: "PA-Series",
  sections: [
    {
      name: "Management",
      fields: [
        { key: "mgmt_ip", label: "Management IP", type: "string" },
        { key: "secret", label: "Secret", type: "password" },
        { key: "enabled", label: "Enabled", type: "boolean" },
      ],
    },
  ],
};

function renderPage() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  lastClient = client;
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/inventory/${DEVICE_ID}`]}>
        <Routes>
          <Route path="/inventory/:id" element={<DevicePage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  navigate.mockClear();
  toastSuccess.mockClear();
  toastError.mockClear();
  useAuthStore.setState({
    user: { id: "1", role: "admin", username: "admin", email: "a@b.c" },
  } as never);
  server.use(
    http.get(`/api/inventory/devices/${DEVICE_ID}`, () => HttpResponse.json(DEVICE)),
    http.get("/api/inventory/templates/tmpl-1", () => HttpResponse.json(TEMPLATE)),
  );
});

describe("DevicePage", () => {
  it("shows the loading state", () => {
    server.use(
      http.get(`/api/inventory/devices/${DEVICE_ID}`, async () => {
        await new Promise(() => {});
        return HttpResponse.json({});
      }),
    );
    renderPage();
    expect(screen.getByText(/Loading device/i)).toBeInTheDocument();
  });

  it("renders an error state when the device is not found", async () => {
    server.use(
      http.get(`/api/inventory/devices/${DEVICE_ID}`, () =>
        HttpResponse.json({ detail: "nope" }, { status: 404 }),
      ),
    );
    renderPage();
    await waitFor(() =>
      expect(screen.getByText("Device not found")).toBeInTheDocument(),
    );
  });

  it("renders device details with template fields and masks passwords", async () => {
    renderPage();
    await waitFor(() =>
      expect(screen.getByText("Device Details")).toBeInTheDocument(),
    );
    // Name appears in the info panel and the details header.
    expect(screen.getAllByText("core-fw-01").length).toBeGreaterThan(0);
    expect(screen.getByText("AVAILABLE")).toBeInTheDocument();
    expect(screen.getByText("PHYSICAL")).toBeInTheDocument();
    // Template-driven read-only fields render once the template query resolves.
    await screen.findByText("Management IP");
    expect(screen.getByText("10.0.0.1")).toBeInTheDocument();
    expect(screen.getByText("Yes")).toBeInTheDocument();
    // Password field is masked, never shown in clear text.
    expect(screen.getByText("********")).toBeInTheDocument();
    expect(screen.queryByText("hunter2")).not.toBeInTheDocument();
    // Sub-components received the device id.
    expect(screen.getByTestId("ports-section")).toHaveTextContent(DEVICE_ID);
    expect(screen.getByTestId("device-config-section")).toHaveTextContent(DEVICE_ID);
  });

  it("navigates back to inventory when Back is clicked", async () => {
    renderPage();
    await screen.findByText("Device Details");
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(navigate).toHaveBeenCalledWith("/inventory");
  });

  it("enters edit mode and shows editable name input prefilled from the device", async () => {
    renderPage();
    await screen.findByText("Device Details");
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(screen.getByText("Edit Device")).toBeInTheDocument();
    const nameInput = screen.getByLabelText("Name") as HTMLInputElement;
    expect(nameInput.value).toBe("core-fw-01");
  });

  it("blocks save with an error toast when the name is cleared", async () => {
    renderPage();
    await screen.findByText("Device Details");
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    const nameInput = screen.getByLabelText("Name");
    fireEvent.change(nameInput, { target: { value: "   " } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Name is required"));
  });

  it("saves an edited name and returns to the detail view", async () => {
    let putBody: { name?: string } | undefined;
    server.use(
      http.put(`/api/inventory/devices/${DEVICE_ID}`, async ({ request }) => {
        putBody = (await request.json()) as { name?: string };
        return HttpResponse.json({ ...DEVICE, name: "renamed-fw" });
      }),
    );
    renderPage();
    await screen.findByText("Device Details");
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "renamed-fw" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Device updated"));
    expect(putBody?.name).toBe("renamed-fw");
    await waitFor(() =>
      expect(screen.getByText("Device Details")).toBeInTheDocument(),
    );
  });

  it("deletes the device and navigates to inventory on confirm", async () => {
    server.use(
      http.delete(`/api/inventory/devices/${DEVICE_ID}`, () =>
        new HttpResponse(null, { status: 204 }),
      ),
    );
    renderPage();
    await screen.findByText("Device Details");
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    // ConfirmDialog renders a destructive Delete button.
    const confirmButtons = screen.getAllByRole("button", { name: "Delete" });
    // The dialog's confirm button is the second Delete control.
    fireEvent.click(confirmButtons[confirmButtons.length - 1]);
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Device deleted"));
    expect(navigate).toHaveBeenCalledWith("/inventory");
  });

  it("the delete confirmation holds a name with a stray U+2069, an open isolate, and a separator contained in its <bdi>, the sentence around it exact (issue #1854)", async () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    server.use(
      http.get(`/api/inventory/devices/${DEVICE_ID}`, () =>
        HttpResponse.json({ ...DEVICE, name: "fw\u2069\u202E-01\u2029\u2067x" }),
      ),
    );
    renderPage();
    await screen.findByText("Device Details");
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    const confirm = screen.getByText("Delete Device").closest("dialog") as HTMLElement;
    const text = document.getElementById(confirm.getAttribute("aria-describedby") ?? "") as HTMLElement;
    const bdis = text.querySelectorAll("bdi");
    expect(bdis).toHaveLength(1);
    expect(bdis[0].textContent).toBe("fw\u202E-01 \u2067x\u2069");
    expect(bdis[0]).toHaveClass("[overflow-wrap:anywhere]");
    expect(text.textContent).toBe(
      'Delete device "fw\u202E-01 \u2067x\u2069"? This will also delete all ports. This cannot be undone.',
    );
  });

  it("toasts a readable message when delete is blocked by an active reservation (409)", async () => {
    // Issue #391: inventory's delete guard 409s with a structured
    // {error, reservation_ids} detail, not a plain string; the page must not
    // toast the raw object and must not navigate away on a blocked delete.
    server.use(
      http.delete(`/api/inventory/devices/${DEVICE_ID}`, () =>
        HttpResponse.json(
          { detail: { error: "device_in_use", reservation_ids: ["r1"] } },
          { status: 409 },
        ),
      ),
    );
    renderPage();
    await screen.findByText("Device Details");
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    const confirmButtons = screen.getAllByRole("button", { name: "Delete" });
    fireEvent.click(confirmButtons[confirmButtons.length - 1]);
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Device is held by an active reservation and cannot be deleted",
      ),
    );
    expect(navigate).not.toHaveBeenCalledWith("/inventory");
  });

  it("keeps the cabled refusal on the page with the count and a link to Connections (issue #940)", async () => {
    server.use(
      http.delete(`/api/inventory/devices/${DEVICE_ID}`, () =>
        HttpResponse.json(
          {
            detail: {
              error: "device_cabled",
              connection_count: 2,
              connection_ids: ["c1", "c2"],
            },
          },
          { status: 409 },
        ),
      ),
    );
    renderPage();
    await screen.findByText("Device Details");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    const confirmButtons = screen.getAllByRole("button", { name: "Delete" });
    fireEvent.click(confirmButtons[confirmButtons.length - 1]);
    const expected =
      "Device is still cabled (2 connections) and cannot be deleted. Remove its cables first.";
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(expected));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(expected);
    expect(within(alert).getByRole("link", { name: "Open Connections" })).toHaveAttribute(
      "href",
      "/admin/connections",
    );
    expect(navigate).not.toHaveBeenCalledWith("/inventory");
  });

  it("shows no cabled banner for a reservation refusal", async () => {
    server.use(
      http.delete(`/api/inventory/devices/${DEVICE_ID}`, () =>
        HttpResponse.json(
          { detail: { error: "device_in_use", reservation_ids: ["r1"] } },
          { status: 409 },
        ),
      ),
    );
    renderPage();
    await screen.findByText("Device Details");
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    const confirmButtons = screen.getAllByRole("button", { name: "Delete" });
    fireEvent.click(confirmButtons[confirmButtons.length - 1]);
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("surfaces the server detail message when an update fails", async () => {
    server.use(
      http.put(`/api/inventory/devices/${DEVICE_ID}`, () =>
        HttpResponse.json({ detail: "name already taken" }, { status: 409 }),
      ),
    );
    renderPage();
    await screen.findByText("Device Details");
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "dup-name" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("name already taken"),
    );
  });

  // Issue #1020: the save used to send every field, including the status the
  // form copied when the page first opened. A status that provisioning changed
  // meanwhile was then written back stale.
  describe("save sends only what the admin changed (issue #1020)", () => {
    function capturePut() {
      const bodies: Record<string, unknown>[] = [];
      server.use(
        http.put(`/api/inventory/devices/${DEVICE_ID}`, async ({ request }) => {
          const body = (await request.json()) as Record<string, unknown>;
          bodies.push(body);
          return HttpResponse.json({ ...DEVICE, status: "RESERVED", ...body });
        }),
      );
      return bodies;
    }

    it("a rename does not write back a status that changed server-side after the page loaded", async () => {
      const bodies = capturePut();
      renderPage();
      await screen.findByText("Device Details");
      // A reservation activates: inventory now holds RESERVED, the page's
      // cached copy still says AVAILABLE.
      server.use(
        http.get(`/api/inventory/devices/${DEVICE_ID}`, () =>
          HttpResponse.json({ ...DEVICE, status: "RESERVED" }),
        ),
      );
      fireEvent.click(screen.getByRole("button", { name: "Edit" }));
      fireEvent.change(screen.getByLabelText("Name"), { target: { value: "renamed-fw" } });
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Device updated"));
      expect(bodies).toEqual([{ name: "renamed-fw" }]);
    });

    it("Edit starts from the current device, not the copy taken when the page opened", async () => {
      const bodies = capturePut();
      renderPage();
      await screen.findByText("Device Details");
      server.use(
        http.get(`/api/inventory/devices/${DEVICE_ID}`, () =>
          HttpResponse.json({ ...DEVICE, status: "RESERVED", name: "core-fw-01b" }),
        ),
      );
      await lastClient!.invalidateQueries();
      await screen.findByText("RESERVED");
      fireEvent.click(screen.getByRole("button", { name: "Edit" }));
      expect((screen.getByLabelText("Status") as HTMLSelectElement).value).toBe("RESERVED");
      expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("core-fw-01b");
      fireEvent.change(screen.getByLabelText("Topology Type"), { target: { value: "CLOUD" } });
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Device updated"));
      expect(bodies).toEqual([{ topology_type: "CLOUD" }]);
    });

    it("a status the admin chose is sent", async () => {
      const bodies = capturePut();
      renderPage();
      await screen.findByText("Device Details");
      fireEvent.click(screen.getByRole("button", { name: "Edit" }));
      fireEvent.change(screen.getByLabelText("Status"), { target: { value: "MAINTENANCE" } });
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Device updated"));
      expect(bodies).toEqual([{ status: "MAINTENANCE" }]);
    });

    it("saving with nothing changed sends no request and leaves edit mode", async () => {
      const bodies = capturePut();
      renderPage();
      await screen.findByText("Device Details");
      fireEvent.click(screen.getByRole("button", { name: "Edit" }));
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(screen.getByText("Device Details")).toBeInTheDocument());
      expect(bodies).toEqual([]);
      expect(toastSuccess).not.toHaveBeenCalled();
    });

    it("Cancel discards edits, and the next Edit starts from the device again", async () => {
      capturePut();
      renderPage();
      await screen.findByText("Device Details");
      fireEvent.click(screen.getByRole("button", { name: "Edit" }));
      fireEvent.change(screen.getByLabelText("Name"), { target: { value: "scratch" } });
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
      expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("core-fw-01");
    });
  });
});
