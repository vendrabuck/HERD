import { http, HttpResponse } from "msw";
import { act, render, screen, waitFor, fireEvent } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest";

// Issue #1772: the device page reads a template field's value only from the
// device's own field data. A field keyed like a member every object inherits
// (`toString`, `constructor`, `__proto__`, ...) shows "-" in the detail view
// and an empty input in the edit form when the device holds no value for it,
// shows the stored value when it holds one, and a value typed into it is sent
// under that key. The field renderer is the real one (DevicePage.test.tsx
// stubs it); the other sections are stubbed as there.
//
// Issue #1778: the same values survive in the query cache. The client is made
// by `createQueryClient` like the app's, so a refetch that changes the device,
// and the cache write after a Save, keep a value stored under `__proto__`.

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
import { INHERITED_MEMBER_NAMES, ownEntries } from "../inheritedMemberNames";

const DEVICE_ID = "dev-1772";

function device(fieldData: Record<string, unknown>) {
  return {
    id: DEVICE_ID,
    name: "edge-01",
    template_id: "tmpl-1772",
    template_name: "Members",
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
}

const TEMPLATE = {
  id: "tmpl-1772",
  name: "Members",
  sections: [
    {
      name: "Members",
      fields: INHERITED_MEMBER_NAMES.map((name) => ({ key: name, label: `Field ${name}`, type: "string" })),
    },
  ],
};

function serve(fieldData: Record<string, unknown>) {
  server.use(
    http.get(`/api/inventory/devices/${DEVICE_ID}`, () => HttpResponse.json(device(fieldData))),
    http.get("/api/inventory/templates/tmpl-1772", () => HttpResponse.json(TEMPLATE)),
  );
}

function renderPage(client = createQueryClient({
  defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
})) {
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

/** The text the detail view shows beside a field's label. */
async function shownValue(name: string): Promise<string | null | undefined> {
  const label = await screen.findByText(`Field ${name}`, { exact: true });
  return label.nextElementSibling?.textContent;
}

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  useAuthStore.setState({
    user: { id: "1", role: "admin", username: "admin", email: "a@b.c" },
  } as never);
});

describe("DevicePage fields keyed like inherited members (issue #1772)", () => {
  it("the detail view shows - for every such field when the device holds no value", async () => {
    serve({});
    renderPage();
    for (const name of INHERITED_MEMBER_NAMES) expect(await shownValue(name)).toBe("-");
  });

  it("the detail view shows the value stored under each such key", async () => {
    serve(ownEntries(INHERITED_MEMBER_NAMES, (name) => `v-${name}`));
    renderPage();
    for (const name of INHERITED_MEMBER_NAMES) expect(await shownValue(name)).toBe(`v-${name}`);
  });

  it("the edit form starts empty for every such field when the device holds no value", async () => {
    serve({});
    renderPage();
    await screen.findByText(`Field ${INHERITED_MEMBER_NAMES[0]}`, { exact: true });
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    for (const name of INHERITED_MEMBER_NAMES) {
      expect((screen.getByLabelText(`Field ${name}`) as HTMLInputElement).value).toBe("");
    }
  });

  it("the edit form starts from the value stored under each such key", async () => {
    serve(ownEntries(INHERITED_MEMBER_NAMES, (name) => `v-${name}`));
    renderPage();
    await screen.findByText(`Field ${INHERITED_MEMBER_NAMES[0]}`, { exact: true });
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    for (const name of INHERITED_MEMBER_NAMES) {
      expect((screen.getByLabelText(`Field ${name}`) as HTMLInputElement).value).toBe(`v-${name}`);
    }
  });

  it("values typed into every such field are sent under their keys", async () => {
    let sent: string | undefined;
    serve({});
    server.use(
      http.put(`/api/inventory/devices/${DEVICE_ID}`, async ({ request }) => {
        sent = await request.text();
        return HttpResponse.json(device(JSON.parse(sent).field_data as Record<string, unknown>));
      }),
    );
    renderPage();
    await screen.findByText(`Field ${INHERITED_MEMBER_NAMES[0]}`, { exact: true });
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    for (const name of INHERITED_MEMBER_NAMES) {
      fireEvent.change(screen.getByLabelText(`Field ${name}`), { target: { value: `typed-${name}` } });
    }
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Device updated"));
    const fieldData = (JSON.parse(sent!) as { field_data: Record<string, unknown> }).field_data;
    expect(Object.keys(fieldData)).toEqual([...INHERITED_MEMBER_NAMES]);
    for (const name of INHERITED_MEMBER_NAMES) {
      expect(Object.getOwnPropertyDescriptor(fieldData, name)?.value).toBe(`typed-${name}`);
    }
  });
});

describe("DevicePage values under keys named like inherited members, across refetches (issue #1778)", () => {
  it("a refetch that changes the device keeps every value, and two Edit and Save rounds send them all", async () => {
    const sent: Array<Record<string, unknown>> = [];
    serve(ownEntries(INHERITED_MEMBER_NAMES, (name) => `v-${name}`));
    server.use(
      http.put(`/api/inventory/devices/${DEVICE_ID}`, async ({ request }) => {
        const body = JSON.parse(await request.text()) as { field_data: Record<string, unknown> };
        sent.push(body.field_data);
        return HttpResponse.json(device(body.field_data));
      }),
    );
    const client = createQueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    renderPage(client);
    for (const name of INHERITED_MEMBER_NAMES) expect(await shownValue(name)).toBe(`v-${name}`);

    // The server's copy changes every value; the page refetches it.
    serve(ownEntries(INHERITED_MEMBER_NAMES, (name) => `r-${name}`));
    await act(() => client.refetchQueries());
    for (const name of INHERITED_MEMBER_NAMES) {
      await waitFor(async () => expect(await shownValue(name)).toBe(`r-${name}`));
    }

    // Two rounds of editing one field and saving: each sends the whole field
    // data, so a value missing from the cache would be deleted on the server.
    for (const [round, edited] of [[1, "toString"], [2, "valueOf"]] as const) {
      fireEvent.click(screen.getByRole("button", { name: "Edit" }));
      fireEvent.change(screen.getByLabelText(`Field ${edited}`), { target: { value: `edited-${round}` } });
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(sent).toHaveLength(round));
      await waitFor(() => expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument());
      const fieldData = sent[round - 1];
      expect(Object.keys(fieldData).sort()).toEqual([...INHERITED_MEMBER_NAMES].sort());
      for (const name of INHERITED_MEMBER_NAMES) {
        const expected =
          name === "toString" ? "edited-1" : name === "valueOf" && round === 2 ? "edited-2" : `r-${name}`;
        expect(Object.getOwnPropertyDescriptor(fieldData, name)?.value).toBe(expected);
      }
      expect(await shownValue("__proto__")).toBe("r-__proto__");
    }
  });
});
