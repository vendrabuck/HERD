import { http, HttpResponse } from "msw";
import { render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest";

// Issue #1828: one page, one rule. The device page shows a stored value in clear
// only when its template defines the key with a known non-password type
// (`string`, `number`, `boolean`, `dropdown`); a password field, a field with a
// missing or unknown type, a key the template does not define, and every value
// of a port whose template is not loaded show as `********`, and an empty value
// as `-`, for every role, in the device's own fields (INV-DEV-13) and in the
// ports section's Fields column (INV-PORT-11) alike. The device page and the
// ports section are the real ones, served through MSW as the API answers; only
// the configuration section and the info panel are stubbed.

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});

vi.mock("react-hot-toast", () => ({ default: { success: vi.fn(), error: vi.fn() } }));
vi.mock("@/components/device-config/DeviceConfigSection", () => ({
  DeviceConfigSection: () => <div data-testid="device-config-section" />,
}));
vi.mock("@/components/inventory/DeviceInfoPanel", () => ({
  DeviceInfoPanel: () => <div data-testid="device-info-panel" />,
}));

import { useAuthStore } from "@/stores/authStore";
import { server } from "../mocks/server";
import { DevicePage } from "@/pages/DevicePage";

const DEVICE_ID = "dev-fields";
const PORT_TEMPLATE_ID = "tmpl-port-fields";
const GONE_TEMPLATE_ID = "tmpl-port-gone";

// The clear texts of every value the page must never show.
const SECRETS = {
  devicePassword: "dev-secret-value",
  deviceUntypedType: "dev-untyped-type-value",
  deviceUnknownType: "dev-unknown-type-value",
  deviceTwice: "dev-defined-twice-value",
  portPassword: "port-secret-value",
  portUntyped: "port-renamed-away-value",
  portUnknownType: "port-unknown-type-value",
  goneTemplate: "port-gone-template-value",
};

const DEVICE_TEMPLATE = {
  id: "tmpl-dev-fields",
  name: "Edge",
  template_type: "device",
  sections: [
    {
      name: "Access",
      fields: [
        { key: "host", label: "Host", type: "string" },
        { key: "admin_password", label: "Admin password", type: "password" },
        { key: "no_type", label: "No type" },
        { key: "old_type", label: "Old type", type: "text" },
        { key: "twice", label: "Twice as text", type: "string" },
        { key: "enabled", label: "Enabled", type: "boolean" },
      ],
    },
    { name: "Secrets", fields: [{ key: "twice", label: "Twice as password", type: "password" }] },
  ],
};

const PORT_TEMPLATE = {
  id: PORT_TEMPLATE_ID,
  name: "Ethernet",
  template_type: "port",
  sections: [
    {
      name: "Link",
      fields: [
        { key: "speed", label: "Speed", type: "string" },
        { key: "mtu", label: "MTU", type: "number" },
        { key: "lacp", label: "LACP", type: "boolean" },
        { key: "mode", label: "Mode", type: "dropdown", options: ["access", "trunk"] },
        { key: "community", label: "Community", type: "password" },
        { key: "odd", label: "Odd", type: "text" },
      ],
    },
  ],
};

function deviceAnswer(masked: boolean) {
  const m = (clear: string) => (masked ? "********" : clear);
  return {
    id: DEVICE_ID,
    name: "edge-fields",
    template_id: DEVICE_TEMPLATE.id,
    template_name: "Edge",
    template_icon: null,
    template_vendor: null,
    template_model: null,
    template_part_number: null,
    topology_type: "PHYSICAL",
    status: "AVAILABLE",
    // A non-admin read masks what INV-RED-4 treats as password-typed; an admin
    // read answers every value in clear (INV-RED-3).
    field_data: {
      host: "10.0.0.1",
      admin_password: m(SECRETS.devicePassword),
      no_type: m(SECRETS.deviceUntypedType),
      old_type: m(SECRETS.deviceUnknownType),
      twice: m(SECRETS.deviceTwice),
      enabled: true,
    },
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

function port(id: string, name: string, templateId: string, fieldData: Record<string, unknown>) {
  return {
    id,
    name,
    device_id: DEVICE_ID,
    template_id: templateId,
    template_name: templateId === PORT_TEMPLATE_ID ? "Ethernet" : null,
    template_icon: null,
    exclusive: false,
    field_data: fieldData,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  };
}

function portsAnswer(masked: boolean) {
  const m = (clear: string) => (masked ? "********" : clear);
  return [
    port("p-typed", "eth0", PORT_TEMPLATE_ID, {
      speed: "10G",
      mtu: 9000,
      lacp: false,
      mode: "trunk",
      community: m(SECRETS.portPassword),
      odd: m(SECRETS.portUnknownType),
      renamed_away: m(SECRETS.portUntyped),
      blank: "",
      none: null,
    }),
    // Its template is not in the loaded list (deleted, or past what was read).
    port("p-gone", "eth1", GONE_TEMPLATE_ID, { speed: SECRETS.goneTemplate }),
  ];
}

let portTemplateReads = 0;

function serve({ masked, portTemplates }: { masked: boolean; portTemplates: "ok" | "fails" }) {
  portTemplateReads = 0;
  server.use(
    http.get(`/api/inventory/devices/${DEVICE_ID}`, () => HttpResponse.json(deviceAnswer(masked))),
    http.get(`/api/inventory/templates/${DEVICE_TEMPLATE.id}`, () =>
      HttpResponse.json(DEVICE_TEMPLATE),
    ),
    http.get(`/api/inventory/devices/${DEVICE_ID}/ports`, () =>
      HttpResponse.json(portsAnswer(masked)),
    ),
    http.get("/api/inventory/templates", ({ request }) => {
      if (new URL(request.url).searchParams.get("template_type") !== "port") {
        return HttpResponse.json({ detail: "unexpected template list" }, { status: 500 });
      }
      portTemplateReads++;
      if (portTemplates === "fails") {
        return HttpResponse.json({ detail: "template read failed" }, { status: 503 });
      }
      return HttpResponse.json({ items: [PORT_TEMPLATE], total: 1, skip: 0, limit: 500 });
    }),
    http.get("/api/cabling/connections", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
    ),
    http.get("/api/inventory/devices", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
    ),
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

function setRole(role: string) {
  useAuthStore.setState({
    user: { id: "1", role, username: role, email: "a@b.c" },
  } as never);
}

/** The value text shown beside each of the device's own field labels. */
function deviceFieldTexts(): Record<string, string> {
  const out: Record<string, string> = {};
  for (const label of [
    "Host",
    "Admin password",
    "No type",
    "Old type",
    "Twice as text",
    "Twice as password",
    "Enabled",
  ]) {
    out[label] = screen.getByText(label, { exact: true }).nextElementSibling?.textContent ?? "";
  }
  return out;
}

/** The Fields cell of each port row, by port name. */
function portFieldsCells(): Record<string, string> {
  const table = screen.getByRole("table");
  const out: Record<string, string> = {};
  for (const name of ["eth0", "eth1"]) {
    const row = within(table).getByText(name).closest("tr") as HTMLTableRowElement;
    out[name] = row.cells[2].textContent ?? "";
  }
  return out;
}

function assertNoSecretShown() {
  const page = document.body.textContent ?? "";
  for (const secret of Object.values(SECRETS)) expect(page).not.toContain(secret);
}

const DEVICE_FIELDS_SHOWN = {
  Host: "10.0.0.1",
  "Admin password": "********",
  "No type": "********",
  "Old type": "********",
  "Twice as text": "********",
  "Twice as password": "********",
  Enabled: "Yes",
};

const ETH0_SHOWN =
  "speed: 10G, mtu: 9000, lacp: No, mode: trunk, community: ********, odd: ********, " +
  "renamed_away: ********, blank: -, none: -";

beforeEach(() => setRole("admin"));

describe("DevicePage field values, device and ports alike (issue #1828)", () => {
  it.each([
    ["admin", "every value in clear", false],
    ["superadmin", "every value in clear", false],
    ["user", "the masked answer", true],
  ])("a %s sees one rule on both sections, whatever the answer holds (%s)", async (role, _answer, masked) => {
    setRole(role);
    serve({ masked, portTemplates: "ok" });
    renderPage();
    await screen.findByText("Host");
    await waitFor(() => expect(portFieldsCells().eth0).toBe(ETH0_SHOWN));
    expect(deviceFieldTexts()).toEqual(DEVICE_FIELDS_SHOWN);
    // eth1's template is not among the loaded port templates.
    expect(portFieldsCells().eth1).toBe("speed: ********");
    assertNoSecretShown();
  });

  it("masks every port value when the port templates cannot be read", async () => {
    serve({ masked: false, portTemplates: "fails" });
    renderPage();
    await screen.findByText("Host");
    await waitFor(() => expect(portTemplateReads).toBe(1));
    await waitFor(() =>
      expect(portFieldsCells()).toEqual({
        eth0:
          "speed: ********, mtu: ********, lacp: ********, mode: ********, community: ********, " +
          "odd: ********, renamed_away: ********, blank: -, none: -",
        eth1: "speed: ********",
      }),
    );
    expect(deviceFieldTexts()).toEqual(DEVICE_FIELDS_SHOWN);
    assertNoSecretShown();
  });
});
