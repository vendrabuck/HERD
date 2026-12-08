import { render as renderUnwrapped, screen, fireEvent, waitFor } from "@testing-library/react";
import type { ReactElement } from "react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";

// The page reads its list's pending read from the QueryClient
// (useReadAfterAction), so it renders under one; the data hooks are mocked.
function render(ui: ReactElement) {
  const client = createQueryClient();
  return renderUnwrapped(ui, {
    wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
}
import { describe, it, expect, vi, beforeEach } from "vitest";

// Issue #1772: the instantiate dialog reads a role's chosen device only from
// its own assignments. A role named like a member every object inherits
// (`toString`, `constructor`, `__proto__`, ...) with no device picked shows an
// empty picker and blocks Create, and a device picked for it is sent under
// that role name. A caller-authored template canvas can carry any role
// string. Same harness as TopologyTemplatesPage.test.tsx.

const mockNavigate = vi.fn();
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal<typeof import("react-router-dom")>()),
  useNavigate: () => mockNavigate,
}));

const mockToastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: {
    error: (...args: unknown[]) => mockToastError(...args),
    success: vi.fn(),
  },
}));

vi.mock("@/stores/authStore", () => ({
  useAuthStore: (selector: (s: { user: { id: string; role: string } }) => unknown) =>
    selector({ user: { id: "user-1", role: "user" } }),
}));

const mockUseTopologyTemplate = vi.fn();
const mockInstantiate = { mutateAsync: vi.fn(), isPending: false };
vi.mock("@/api/topologyTemplates", () => ({
  useTopologyTemplates: () => ({
    data: { items: [TEMPLATE], total: 1, skip: 0, limit: 50 },
    isLoading: false,
    isError: false,
  }),
  useDeleteTopologyTemplate: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useTopologyTemplate: (...args: unknown[]) => mockUseTopologyTemplate(...args),
  useInstantiateTemplate: () => mockInstantiate,
}));

vi.mock("@/api/inventory", () => ({
  useAllDevices: () => ({ data: [{ id: "dev-1", name: "spine-a", template_name: "Cisco Spine" }] }),
}));

import { MemoryRouter } from "react-router-dom";
import { TopologyTemplatesPage } from "@/pages/TopologyTemplatesPage";
import type { TopologyTemplate, TopologyTemplateDetail } from "@/api/topologyTemplates";
import { INHERITED_MEMBER_NAMES } from "../inheritedMemberNames";

const TEMPLATE: TopologyTemplate = {
  id: "tmpl-roles",
  name: "Member Roles",
  description: null,
  created_by: "user-1",
  owner_name: "Me",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

function detailWithRole(role: string): TopologyTemplateDetail {
  return {
    ...TEMPLATE,
    canvas_data: { nodes: [{ id: "n1", data: { device: { role } } }], edges: [] },
  };
}

function openDialog(role: string) {
  mockUseTopologyTemplate.mockReturnValue({ data: detailWithRole(role), isLoading: false });
  render(
    <MemoryRouter initialEntries={["/topology-templates"]}>
      <TopologyTemplatesPage />
    </MemoryRouter>,
  );
  fireEvent.click(screen.getByText("Use"));
  fireEvent.change(screen.getByLabelText("New topology name"), { target: { value: "Lab 1" } });
}

beforeEach(() => {
  vi.clearAllMocks();
  mockInstantiate.mutateAsync.mockResolvedValue({ id: "new-topo" });
});

// The picker's own value read is not pinned: an inherited member passed as a
// select value matches no option, so the picker shows empty either way, and
// React's dev-only console.error for the bad value is logged once per prop name
// in a test file, so a spy on it would depend on test order.
describe("TopologyTemplatesPage instantiate roles named like inherited members (issue #1772)", () => {
  it.each(INHERITED_MEMBER_NAMES)("role %s with no device picked shows an empty picker and blocks Create", (role) => {
    openDialog(role);
    expect(screen.getByText(role, { exact: true })).toBeInTheDocument();
    expect((screen.getByRole("combobox") as HTMLSelectElement).value).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));
    expect(mockToastError).toHaveBeenCalledWith(`Pick a device for role \u2068${role}\u2069`, { className: "[overflow-wrap:anywhere]" });
    expect(mockInstantiate.mutateAsync).not.toHaveBeenCalled();
  });

  it.each(INHERITED_MEMBER_NAMES)("role %s with a device picked is sent under its name", async (role) => {
    openDialog(role);
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "dev-1" } });
    expect((screen.getByRole("combobox") as HTMLSelectElement).value).toBe("dev-1");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(mockInstantiate.mutateAsync).toHaveBeenCalledTimes(1));
    const sent = mockInstantiate.mutateAsync.mock.calls[0][0] as {
      id: string;
      name: string;
      role_assignments: Record<string, string>;
    };
    expect(sent.id).toBe("tmpl-roles");
    expect(sent.name).toBe("Lab 1");
    expect(Object.getPrototypeOf(sent.role_assignments)).toBe(Object.prototype);
    expect(Object.keys(sent.role_assignments)).toEqual([role]);
    expect(JSON.stringify(sent.role_assignments)).toBe(`{${JSON.stringify(role)}:"dev-1"}`);
    expect(mockToastError).not.toHaveBeenCalled();
  });
});
