import { http, HttpResponse } from "msw";
import { render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest";

// INV-DEV-17: a device can store values under keys its template no longer defines
// (a field renamed, re-cased, or removed after the value was written). Inventory
// treats such a value as password-typed (INV-RED-4), so the device page lists each
// such key with its value shown as `********`, like a password field, and the edit
// form lets an admin remove it: Save then sends the field data without the key,
// while a Save that keeps it sends it back unchanged (INV-FIELD-1). The field
// renderer is the real one; the other sections are stubbed as in DevicePage.test.tsx.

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
import { untypedFieldKeys, withoutFieldKey } from "@/lib/untypedFieldKeys";
import type { SectionDefinition } from "@/types/template.types";

const DEVICE_ID = "dev-untyped";
const STORED = {
  host: "10.0.0.1",
  admin_password: "current-secret",
  password: "renamed-away-value",
  Admin_Password: "recased-value",
  blank: "",
};

function device(fieldData: Record<string, unknown>) {
  return {
    id: DEVICE_ID,
    name: "edge-02",
    template_id: "tmpl-untyped",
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
}

const SECTIONS: SectionDefinition[] = [
  {
    name: "Access",
    fields: [
      { key: "host", label: "Host", type: "string" },
      { key: "admin_password", label: "Admin password", type: "password" },
    ],
  },
];

function template(templateType: string) {
  return { id: "tmpl-untyped", name: "Edge", template_type: templateType, sections: SECTIONS };
}

let sent: Record<string, unknown>[] = [];

function serve(templateType = "device") {
  sent = [];
  server.use(
    http.get(`/api/inventory/devices/${DEVICE_ID}`, () => HttpResponse.json(device(STORED))),
    http.get("/api/inventory/templates/tmpl-untyped", () =>
      HttpResponse.json(template(templateType)),
    ),
    http.put(`/api/inventory/devices/${DEVICE_ID}`, async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      sent.push(body);
      return HttpResponse.json(device(body.field_data as Record<string, unknown>));
    }),
  );
}

function renderPage() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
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

/** Each listed key with the value text shown beside it. */
function listedValues(): Record<string, string> {
  const block = screen.getByTestId("untyped-field-values");
  const out: Record<string, string> = {};
  for (const key of untypedFieldKeys(STORED, SECTIONS)) {
    const label = within(block).getByText(key, { exact: true });
    out[key] = label.nextElementSibling?.firstElementChild?.textContent ?? "";
  }
  return out;
}

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  useAuthStore.setState({
    user: { id: "1", role: "admin", username: "admin", email: "a@b.c" },
  } as never);
});

describe("DevicePage values with no template field (INV-DEV-17)", () => {
  it("lists each untyped key with its value masked like a password field", async () => {
    serve();
    renderPage();
    await screen.findByText("Values with no template field");
    expect(listedValues()).toEqual({
      Admin_Password: "********",
      blank: "-",
      password: "********",
    });
    const page = document.body.textContent ?? "";
    expect(page).not.toContain("renamed-away-value");
    expect(page).not.toContain("recased-value");
    // The template's own fields are shown as before.
    expect(screen.getByText("10.0.0.1")).toBeInTheDocument();
  });

  it.each([
    ["user", "the server's masked answer", true],
    ["user", "stored text", false],
    ["superadmin", "stored text", false],
  ])(
    "a %s sees each untyped key masked, whatever the answer holds (%s)",
    async (role, _answer, masked) => {
      useAuthStore.setState({
        user: { id: "2", role, username: role, email: "u@b.c" },
      } as never);
      const answer = masked
        ? { ...STORED, admin_password: "********", password: "********", Admin_Password: "********" }
        : STORED;
      server.use(
        http.get(`/api/inventory/devices/${DEVICE_ID}`, () => HttpResponse.json(device(answer))),
        http.get("/api/inventory/templates/tmpl-untyped", () =>
          HttpResponse.json(template("device")),
        ),
      );
      renderPage();
      await screen.findByText("Values with no template field");
      expect(listedValues()).toEqual({
        Admin_Password: "********",
        blank: "-",
        password: "********",
      });
      const page = document.body.textContent ?? "";
      expect(page).not.toContain("renamed-away-value");
      expect(page).not.toContain("recased-value");
      const block = screen.getByTestId("untyped-field-values");
      expect(within(block).queryByRole("button", { name: /Remove/ })).toBeNull();
      expect(screen.queryByRole("button", { name: "Edit" }) === null).toBe(role === "user");
    },
  );

  it("lists nothing for a dynamic template, whose instance keeps a recipe's attributes", async () => {
    serve("dynamic");
    renderPage();
    await screen.findByText("10.0.0.1");
    expect(screen.queryByTestId("untyped-field-values")).toBeNull();
  });

  it("Remove drops the key from the field data Save sends", async () => {
    serve();
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    const block = await screen.findByTestId("untyped-field-values");
    expect(within(block).queryByText("renamed-away-value")).toBeNull();
    fireEvent.click(within(block).getByRole("button", { name: "Remove password" }));
    expect(within(block).queryByText("password", { exact: true })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({ field_data: withoutFieldKey(STORED, "password") });
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a Save that changes a typed field sends every untyped key back unchanged", async () => {
    serve();
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    const host = await screen.findByDisplayValue("10.0.0.1");
    fireEvent.change(host, { target: { value: "10.0.0.2" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({ field_data: { ...STORED, host: "10.0.0.2" } });
  });

  // INV-FIELD-9 (issue #1859): inventory answers a stored whole-number float as `8.0`;
  // the browser reads it as the number 8 and writes `8` on Save. Inventory takes that
  // as the stored value, so the page needs nothing else; this pins what it sends. In
  // the withheld case the row also stores `deep`, nested past the bound, which
  // inventory leaves out of its answer (INV-DEV-19), so the Save sends no `deep`.
  it.each([
    ["a typed field changed", false],
    ["a rename while the answer withholds keys", true],
  ])(
    "a Save from a device whose untyped values hold whole-number floats sends them back in integer form (%s)",
    async (_case, withheld) => {
      const shown = '"host":"10.0.0.1","cores":8.0,"shape":{"ratio":2.0,"sizes":[1.0,2.5]}';
      const deep = `,"deep":${'{"d":'.repeat(64)}1${"}".repeat(64)}`;
      const storedFieldData = withheld ? `{${shown}${deep}}` : `{${shown}}`;
      const answeredFieldData = storedFieldData.replace(deep, "");
      expect(answeredFieldData).toBe(`{${shown}}`);
      expect(storedFieldData.includes('"deep"')).toBe(withheld);
      const text = JSON.stringify({ ...device({}), field_data_withheld: withheld }).replace(
        '"field_data":{}',
        `"field_data":${answeredFieldData}`,
      );
      expect(text).toContain('"cores":8.0');
      const bodies: string[] = [];
      server.use(
        http.get(
          `/api/inventory/devices/${DEVICE_ID}`,
          () => new HttpResponse(text, { headers: { "Content-Type": "application/json" } }),
        ),
        http.get("/api/inventory/templates/tmpl-untyped", () =>
          HttpResponse.json(template("device")),
        ),
        http.put(`/api/inventory/devices/${DEVICE_ID}`, async ({ request }) => {
          const body = await request.text();
          bodies.push(body);
          return new HttpResponse(text, { headers: { "Content-Type": "application/json" } });
        }),
      );
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
      const host = await screen.findByDisplayValue("10.0.0.1");
      if (withheld) {
        fireEvent.change(screen.getByLabelText("Name"), { target: { value: "edge-03" } });
      } else {
        fireEvent.change(host, { target: { value: "10.0.0.2" } });
      }
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(bodies).toHaveLength(1));
      const hostSent = withheld ? "10.0.0.1" : "10.0.0.2";
      expect(bodies[0]).toContain(
        `"field_data":{"host":"${hostSent}","cores":8,"shape":{"ratio":2,"sizes":[1,2.5]}}`,
      );
      const sentBody = JSON.parse(bodies[0]);
      expect(Object.keys(sentBody.field_data)).toEqual(["host", "cores", "shape"]);
      expect(sentBody.name).toBe(withheld ? "edge-03" : undefined);
      expect(toastError).not.toHaveBeenCalled();
    },
  );
});

describe("untypedFieldKeys and withoutFieldKey", () => {
  it("names only keys no section defines, sorted, and keeps a key named like an inherited member", () => {
    const sections = SECTIONS;
    const data = Object.fromEntries([
      ["host", 1],
      ["zeta", 2],
      ["__proto__", 3],
      ["alpha", 4],
    ]);
    expect(untypedFieldKeys(data, sections)).toEqual(["__proto__", "alpha", "zeta"]);
    const kept = withoutFieldKey(data, "zeta");
    expect(Object.keys(kept)).toEqual(["host", "__proto__", "alpha"]);
    expect(Object.prototype.hasOwnProperty.call(kept, "__proto__")).toBe(true);
  });
});
