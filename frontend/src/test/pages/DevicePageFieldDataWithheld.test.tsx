import { http, HttpResponse } from "msw";
import { act, render, screen, waitFor, fireEvent } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest";

// INV-DEV-20: a device inventory answered with field_data_withheld true (INV-DEV-19)
// carries a notice on its page, in the detail view and the edit form, and the
// page's Save then always sends the field data the page holds, which replaces the
// stored value without the keys inventory left out (INV-DEV-9). A device answered
// without the flag, or with it false, keeps INV-DEV-15: no notice, and a save with
// nothing changed sends nothing. Save always sends the field data only while both
// the answer Edit copied and the device's current answer carry the flag, so a
// refetch during the edit that shows the device repaired puts Save back on
// INV-DEV-15. The field renderer is the real one; the other sections are stubbed
// as in DevicePage.test.tsx.

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});

const toastSuccess = vi.fn();
const toastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: { success: (m: string) => toastSuccess(m), error: (m: string) => toastError(m) },
}));

vi.mock("@/components/devices/PortsSection", () => ({
  PortsSection: () => <div data-testid="ports-section" />,
}));
vi.mock("@/components/device-config/DeviceConfigSection", () => ({
  DeviceConfigSection: () => <div data-testid="device-config-section" />,
}));
vi.mock("@/components/inventory/DeviceInfoPanel", () => ({
  DeviceInfoPanel: () => <div data-testid="device-info-panel" />,
}));

import { useAuthStore } from "@/stores/authStore";
import { server } from "../mocks/server";
import { DevicePage } from "@/pages/DevicePage";
import type { SectionDefinition } from "@/types/template.types";

const DEVICE_ID = "dev-withheld";
// The keys inventory answered: the stored value also held `routes`, nested past
// the bound, which the answer left out (INV-DEV-19), so the page never sees it.
// `admin_password` is a password-typed field with its stored value, as an admin's
// read answers it; `legacy_vlan` is a key the template does not define, nested
// within the bound.
const ANSWERED = {
  host: "10.0.0.1",
  site: "lab-3",
  admin_password: "current-secret",
  legacy_vlan: { id: 10, tagged: true },
};

const SECTIONS: SectionDefinition[] = [
  {
    name: "Access",
    fields: [
      { key: "host", label: "Host", type: "string" },
      { key: "site", label: "Site", type: "string" },
      { key: "routes", label: "Routes", type: "string" },
      { key: "admin_password", label: "Admin password", type: "password" },
    ],
  },
];

const ADMIN_SAVE_TEXT =
  "Saving this device replaces the stored field data with the values this page holds, so the values left out are deleted.";
const ADMIN_DRIVER_TEXT = "No driver runs against this device until its fields are saved again.";
const USER_ASK_TEXT = "Ask an admin to check the device and its template.";

function device(fieldData: Record<string, unknown>, withheld: boolean | undefined) {
  const answer: Record<string, unknown> = {
    id: DEVICE_ID,
    name: "edge-07",
    template_id: "tmpl-withheld",
    template_name: "Edge",
    template_icon: null,
    template_vendor: null,
    template_model: null,
    template_part_number: null,
    topology_type: "PHYSICAL",
    status: "AVAILABLE",
    field_data: fieldData,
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
  if (withheld !== undefined) answer.field_data_withheld = withheld;
  return answer;
}

let sent: Record<string, unknown>[] = [];

/**
 * Serves the device with `withheld` until a PUT names field_data, after which
 * inventory answers the replaced value, which is never withheld (INV-COL-7).
 * `setFlag` changes the flag the next read answers, as another writer would;
 * `reads` counts the device reads.
 */
function serve(withheld: boolean | undefined) {
  sent = [];
  let stored: Record<string, unknown> = ANSWERED;
  let flag = withheld;
  let reads = 0;
  server.use(
    http.get(`/api/inventory/devices/${DEVICE_ID}`, () => {
      reads++;
      return HttpResponse.json(device(stored, flag));
    }),
    http.get("/api/inventory/templates/tmpl-withheld", () =>
      HttpResponse.json({
        id: "tmpl-withheld",
        name: "Edge",
        template_type: "device",
        sections: SECTIONS,
      }),
    ),
    http.put(`/api/inventory/devices/${DEVICE_ID}`, async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      sent.push(body);
      if ("field_data" in body) {
        stored = body.field_data as Record<string, unknown>;
        flag = false;
      }
      return HttpResponse.json(device(stored, flag));
    }),
  );
  return {
    setFlag: (next: boolean | undefined) => {
      flag = next;
    },
    reads: () => reads,
  };
}

function renderPage() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  renderedClient = client;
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

let renderedClient: ReturnType<typeof createQueryClient>;

/** Refetches every query the page holds, as a background refetch would, and waits for the answers. */
async function refetch() {
  await act(async () => {
    await renderedClient.refetchQueries({ type: "active" });
  });
}

function setRole(role: string) {
  useAuthStore.setState({
    user: { id: "1", role, username: role, email: "a@b.c" },
  } as never);
}

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  setRole("admin");
});

describe("DevicePage on a device answered with field_data withheld (INV-DEV-20)", () => {
  it("shows an admin the notice above the fields, in the detail view and the edit form", async () => {
    serve(true);
    renderPage();
    await screen.findByText("10.0.0.1");
    const notice = screen.getByTestId("field-data-withheld-notice");
    expect(notice).toHaveAttribute("role", "status");
    expect(notice).toHaveTextContent(ADMIN_DRIVER_TEXT);
    expect(notice).toHaveTextContent(ADMIN_SAVE_TEXT);
    // Above the fields: the notice comes before the section that lists them.
    const section = screen.getByText("Access");
    expect(notice.compareDocumentPosition(section) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    await screen.findByDisplayValue("10.0.0.1");
    const editNotice = screen.getByTestId("field-data-withheld-notice");
    expect(editNotice).toHaveTextContent(ADMIN_SAVE_TEXT);
    const nameInput = screen.getByLabelText("Name");
    expect(
      editNotice.compareDocumentPosition(nameInput) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("Save with nothing changed sends the field data the page holds, and the notice goes once it is replaced", async () => {
    serve(true);
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    await screen.findByDisplayValue("10.0.0.1");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({ field_data: ANSWERED });
    expect(toastError).not.toHaveBeenCalled();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Device updated"));
    await waitFor(() => expect(screen.queryByTestId("field-data-withheld-notice")).toBeNull());

    // The device is ordinary now: the next Edit and Save with nothing changed
    // keeps INV-DEV-15 and sends nothing.
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    await screen.findByDisplayValue("10.0.0.1");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument());
    expect(sent).toHaveLength(1);
  });

  it("Save after editing sends the edited field data and every answered key, nothing more", async () => {
    serve(true);
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    fireEvent.change(await screen.findByDisplayValue("10.0.0.1"), {
      target: { value: "10.0.0.2" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({ field_data: { ...ANSWERED, host: "10.0.0.2" } });
  });

  it("Save with nothing changed sends a password field's stored value and a key the template does not define, verbatim", async () => {
    serve(true);
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    await screen.findByDisplayValue("10.0.0.1");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    const fieldData = sent[0].field_data as Record<string, unknown>;
    expect(Object.keys(fieldData).sort()).toEqual(Object.keys(ANSWERED).sort());
    for (const [key, value] of Object.entries(ANSWERED)) {
      expect(fieldData[key], key).toEqual(value);
    }
    expect(fieldData.admin_password).toBe("current-secret");
    expect(JSON.stringify(fieldData)).not.toContain("*");
  });

  it("a refetch during the edit that shows the device repaired removes the notice, and Save with nothing changed sends nothing", async () => {
    const ctl = serve(true);
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    await screen.findByDisplayValue("10.0.0.1");
    expect(screen.getByTestId("field-data-withheld-notice")).toBeInTheDocument();
    ctl.setFlag(false);
    await refetch();
    await waitFor(() => expect(screen.queryByTestId("field-data-withheld-notice")).toBeNull());
    expect(screen.getByDisplayValue("10.0.0.1")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument());
    expect(sent).toEqual([]);
  });

  it("a refetch during the edit that still answers the flag true keeps the notice, and Save with nothing changed sends the field data", async () => {
    const ctl = serve(true);
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    await screen.findByDisplayValue("10.0.0.1");
    const before = ctl.reads();
    await refetch();
    expect(ctl.reads()).toBeGreaterThan(before);
    expect(screen.getByTestId("field-data-withheld-notice")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({ field_data: ANSWERED });
  });

  it("an Edit begun after a repair sends nothing for a save with nothing changed, even when a refetch answers the flag true again", async () => {
    const ctl = serve(true);
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    await screen.findByDisplayValue("10.0.0.1");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    await waitFor(() => expect(screen.queryByTestId("field-data-withheld-notice")).toBeNull());

    // This Edit copies an answer with the flag false, so INV-DEV-15 holds for it
    // whatever a later answer says.
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    await screen.findByDisplayValue("10.0.0.1");
    ctl.setFlag(true);
    await refetch();
    await screen.findByTestId("field-data-withheld-notice");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument());
    expect(sent).toHaveLength(1);
  });

  it("tells a user who cannot edit to ask an admin, with no Edit and no saving sentence", async () => {
    setRole("user");
    serve(true);
    renderPage();
    await screen.findByText("10.0.0.1");
    const notice = screen.getByTestId("field-data-withheld-notice");
    expect(notice).toHaveTextContent(USER_ASK_TEXT);
    expect(notice).not.toHaveTextContent(ADMIN_SAVE_TEXT);
    expect(notice).not.toHaveTextContent(ADMIN_DRIVER_TEXT);
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
  });

  it("shows a user the notice on a device answered with no field value and a template with no section (INV-RED-6)", async () => {
    setRole("user");
    serve(true);
    server.use(
      http.get(`/api/inventory/devices/${DEVICE_ID}`, () => HttpResponse.json(device({}, true))),
      http.get("/api/inventory/templates/tmpl-withheld", () =>
        HttpResponse.json({
          id: "tmpl-withheld",
          name: "Edge",
          template_type: "device",
          sections: [],
        }),
      ),
    );
    renderPage();
    const notice = await screen.findByTestId("field-data-withheld-notice");
    expect(notice).toHaveTextContent(USER_ASK_TEXT);
    expect(screen.getAllByText("edge-07").length).toBeGreaterThan(0);
    expect(screen.queryByText("Access")).toBeNull();
  });

  it.each([
    ["false", false],
    ["missing, as an inventory from before the field answers", undefined],
  ])(
    "with the flag %s there is no notice and a save with nothing changed sends nothing",
    async (_label, withheld) => {
      serve(withheld);
      renderPage();
      await screen.findByText("10.0.0.1");
      expect(screen.queryByTestId("field-data-withheld-notice")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Edit" }));
      await screen.findByDisplayValue("10.0.0.1");
      expect(screen.queryByTestId("field-data-withheld-notice")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument());
      expect(sent).toEqual([]);
    },
  );
});
