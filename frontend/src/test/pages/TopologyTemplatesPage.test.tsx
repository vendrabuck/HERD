import { render as renderUnwrapped, screen, fireEvent, waitFor, within } from "@testing-library/react";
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

// Mock react-router-dom's useNavigate only; the page's links (issue #1328)
// render through the real Link inside a MemoryRouter.
const mockNavigate = vi.fn();
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal<typeof import("react-router-dom")>()),
  useNavigate: () => mockNavigate,
}));

// Mock react-hot-toast
const mockToastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: {
    error: (...args: unknown[]) => mockToastError(...args),
    success: vi.fn(),
  },
}));

// Mock authStore
let mockUser: { id: string; role: string } | null = { id: "user-1", role: "user" };
vi.mock("@/stores/authStore", () => ({
  useAuthStore: (selector: (s: { user: typeof mockUser }) => unknown) =>
    selector({ user: mockUser }),
}));

// Mock topologyTemplates hooks
const mockUseTopologyTemplates = vi.fn();
const mockUseTopologyTemplate = vi.fn();
const mockDeleteTemplate = { mutateAsync: vi.fn(), isPending: false };
const mockInstantiate = { mutateAsync: vi.fn(), isPending: false };
vi.mock("@/api/topologyTemplates", () => ({
  useTopologyTemplates: (...args: unknown[]) => mockUseTopologyTemplates(...args),
  useDeleteTopologyTemplate: () => mockDeleteTemplate,
  useTopologyTemplate: (...args: unknown[]) => mockUseTopologyTemplate(...args),
  useInstantiateTemplate: () => mockInstantiate,
}));

// Mock devices hook
const mockUseDevices = vi.fn();
vi.mock("@/api/inventory", () => ({
  useAllDevices: (...args: unknown[]) => mockUseDevices(...args),
}));

import { MemoryRouter } from "react-router-dom";
import { TopologyTemplatesPage } from "@/pages/TopologyTemplatesPage";
import type { TopologyTemplate, TopologyTemplateDetail } from "@/api/topologyTemplates";
import { toastText } from "../toastText";

const TEMPLATE_MINE: TopologyTemplate = {
  id: "tmpl-mine",
  name: "Spine Leaf",
  description: "2 spine, 2 leaf",
  created_by: "user-1",
  owner_name: "Me",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

const TEMPLATE_OTHER: TopologyTemplate = {
  id: "tmpl-other",
  name: "Simple Router Pair",
  description: null,
  created_by: "user-2",
  owner_name: "Someone Else",
  created_at: "2026-01-02T00:00:00Z",
  updated_at: "2026-01-02T00:00:00Z",
};

const TEMPLATE_DETAIL: TopologyTemplateDetail = {
  ...TEMPLATE_MINE,
  canvas_data: {
    nodes: [
      { id: "n1", data: { device: { role: "spine" } } },
      { id: "n2", data: { device: { role: "leaf" } } },
      { id: "n3", data: { label: "no role" } },
    ],
    edges: [],
  },
};

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/topology-templates"]}>
      <TopologyTemplatesPage />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mockUser = { id: "user-1", role: "user" };
  mockDeleteTemplate.mutateAsync.mockResolvedValue(undefined);
  mockInstantiate.mutateAsync.mockResolvedValue({ id: "new-topo" });
  mockUseTopologyTemplates.mockReturnValue({
    data: { items: [TEMPLATE_MINE, TEMPLATE_OTHER], total: 2, skip: 0, limit: 50 },
    isLoading: false,
    isError: false,
  });
  mockUseTopologyTemplate.mockReturnValue({ data: TEMPLATE_DETAIL, isLoading: false });
  mockUseDevices.mockReturnValue({
    data: [
      { id: "dev-1", name: "spine-a", template_name: "Cisco Spine" },
      { id: "dev-2", name: "leaf-a", template_name: "Cisco Leaf" },
    ],
  });
});

describe("TopologyTemplatesPage loading/error/empty states", () => {
  it("shows the loading status text while fetching", () => {
    mockUseTopologyTemplates.mockReturnValue({ data: undefined, isLoading: true, isError: false });
    renderPage();
    expect(screen.getByRole("status")).toHaveTextContent("Loading templates...");
  });

  it("shows the exact error text on a failed fetch", () => {
    const refetch = vi.fn();
    mockUseTopologyTemplates.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error: { response: { status: 500, data: { detail: "database is down" } } },
      refetch,
    });
    renderPage();
    // Issue #1320: the error state names the load, carries the server's
    // detail as text, offers Retry, and is never the empty state.
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Could not load topology templates. database is down",
    );
    expect(screen.queryByText(/No templates yet/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry loading topology templates" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("shows the exact empty-state text with the how-to-create hint", () => {
    mockUseTopologyTemplates.mockReturnValue({
      data: { items: [], total: 0, skip: 0, limit: 50 },
      isLoading: false,
      isError: false,
    });
    renderPage();
    // Issue #1328: the hint says how a template is made and links to the
    // Topologies page, where a topology is opened.
    const empty = screen.getByTestId("topology-templates-empty");
    expect(empty).toHaveTextContent(
      "No templates yet. To make one, open a topology and choose Save as Template. " +
        "The template copies the topology's last saved canvas, with each device replaced by a role.",
      { normalizeWhitespace: true },
    );
    expect(within(empty).getByRole("link", { name: "open a topology" })).toHaveAttribute(
      "href",
      "/topology",
    );
  });

  it("the empty state is not shown while loading, on an error, or with rows (issue #1328)", () => {
    const states = [
      { data: undefined, isLoading: true, isError: false },
      {
        data: undefined,
        isLoading: false,
        isError: true,
        error: { response: { status: 500 } },
        refetch: vi.fn(),
      },
      {
        data: { items: [TEMPLATE_MINE], total: 1, skip: 0, limit: 50 },
        isLoading: false,
        isError: false,
      },
    ];
    for (const state of states) {
      mockUseTopologyTemplates.mockReturnValue(state);
      const view = renderPage();
      expect(screen.queryByTestId("topology-templates-empty")).not.toBeInTheDocument();
      expect(screen.queryByText(/No templates yet/)).not.toBeInTheDocument();
      view.unmount();
    }
  });
});

describe("TopologyTemplatesPage way back (issue #1328)", () => {
  it.each([
    ["with rows", { items: [TEMPLATE_MINE], total: 1, skip: 0, limit: 50 }, false],
    ["empty", { items: [], total: 0, skip: 0, limit: 50 }, false],
    ["loading", undefined, true],
  ])("the header links back to the Topologies page (%s)", (_label, data, isLoading) => {
    mockUseTopologyTemplates.mockReturnValue({ data, isLoading, isError: false });
    renderPage();
    expect(screen.getByRole("link", { name: "Back to topologies" })).toHaveAttribute(
      "href",
      "/topology",
    );
  });
});

describe("TopologyTemplatesPage list rendering and row permissions", () => {
  it("renders rows with name, owner, description, and the count", () => {
    renderPage();
    expect(screen.getByText("Topology Templates")).toBeInTheDocument();
    expect(screen.getByText("(2)")).toBeInTheDocument();
    expect(screen.getByText("Spine Leaf")).toBeInTheDocument();
    expect(screen.getByText("2 spine, 2 leaf")).toBeInTheDocument();
    expect(screen.getByText("Simple Router Pair")).toBeInTheDocument();
  });

  it("a non-admin sees Delete only on their own template row", () => {
    renderPage();
    const rows = screen.getAllByRole("row").slice(1);
    const mineRow = rows.find((r) => r.textContent?.includes("Spine Leaf"))!;
    const otherRow = rows.find((r) => r.textContent?.includes("Simple Router Pair"))!;
    expect(within(mineRow).getByText("Delete")).toBeInTheDocument();
    expect(within(otherRow).queryByText("Delete")).not.toBeInTheDocument();
  });

  it("an admin sees Delete on every row", () => {
    mockUser = { id: "user-1", role: "admin" };
    renderPage();
    const rows = screen.getAllByRole("row").slice(1);
    const otherRow = rows.find((r) => r.textContent?.includes("Simple Router Pair"))!;
    expect(within(otherRow).getByText("Delete")).toBeInTheDocument();
  });

  it("every row shows a Use button regardless of ownership", () => {
    renderPage();
    expect(screen.getAllByText("Use")).toHaveLength(2);
  });
});

describe("TopologyTemplatesPage delete flow", () => {
  it("confirming delete calls the mutation with the row id", async () => {
    renderPage();
    const rows = screen.getAllByRole("row").slice(1);
    const mineRow = rows.find((r) => r.textContent?.includes("Spine Leaf"))!;
    fireEvent.click(within(mineRow).getByText("Delete"));

    expect(screen.getByText("Delete template?")).toBeInTheDocument();
    const dialog = screen.getByText("Delete template?").closest("dialog")!;
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(mockDeleteTemplate.mutateAsync).toHaveBeenCalledWith("tmpl-mine"));
  });

  it("cancel does not call delete", () => {
    renderPage();
    const rows = screen.getAllByRole("row").slice(1);
    const mineRow = rows.find((r) => r.textContent?.includes("Spine Leaf"))!;
    fireEvent.click(within(mineRow).getByText("Delete"));
    const dialog = screen.getByText("Delete template?").closest("dialog")!;
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(mockDeleteTemplate.mutateAsync).not.toHaveBeenCalled();
  });
});

describe("TopologyTemplatesPage instantiate dialog", () => {
  it("derives unique roles from canvas_data nodes, filtering out nodes with no role", () => {
    renderPage();
    fireEvent.click(screen.getAllByText("Use")[0]);
    expect(screen.getByText("spine")).toBeInTheDocument();
    expect(screen.getByText("leaf")).toBeInTheDocument();
    // Only 2 role rows: the roleless third node contributes nothing.
    expect(screen.getAllByRole("combobox")).toHaveLength(2);
  });

  it("shows a no-roles hint when the template's canvas has none", () => {
    mockUseTopologyTemplate.mockReturnValue({
      data: { ...TEMPLATE_DETAIL, canvas_data: { nodes: [], edges: [] } },
      isLoading: false,
    });
    renderPage();
    fireEvent.click(screen.getAllByText("Use")[0]);
    expect(screen.getByText("This template has no roles to assign.")).toBeInTheDocument();
  });

  it("blocks submit with a toast when a role has no device assigned", async () => {
    renderPage();
    fireEvent.click(screen.getAllByText("Use")[0]);
    fireEvent.change(screen.getByLabelText("New topology name"), { target: { value: "Lab 1" } });
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    expect(mockToastError).toHaveBeenCalledWith("Pick a device for role \u2068spine\u2069", { className: "[overflow-wrap:anywhere]" });
    expect(mockInstantiate.mutateAsync).not.toHaveBeenCalled();
  });

  it("holds a template name and a role name with a stray U+2069, an open isolate, or a separator inside their isolates (issue #1854)", () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    const role = "sp\u2069\u202Eine\u2029\u2067x";
    mockUseTopologyTemplate.mockReturnValue({
      data: {
        ...TEMPLATE_DETAIL,
        name: "Spine\u2069\u202E Leaf\u2029\u2067x",
        canvas_data: { nodes: [{ id: "n1", data: { device: { role } } }], edges: [] },
      },
      isLoading: false,
    });
    renderPage();
    fireEvent.click(screen.getAllByText("Use")[0]);
    const title = screen.getByRole("dialog").querySelector("h2") as HTMLElement;
    const bdis = title.querySelectorAll("bdi");
    expect(bdis).toHaveLength(1);
    expect(bdis[0].textContent).toBe("Spine\u202E Leaf \u2067x\u2069");
    expect(bdis[0]).toHaveClass("[overflow-wrap:anywhere]");
    expect(title.textContent).toBe('Instantiate "Spine\u202E Leaf \u2067x\u2069"');

    fireEvent.change(screen.getByLabelText("New topology name"), { target: { value: "Lab 1" } });
    fireEvent.click(screen.getByRole("button", { name: "Create" }));
    expect(mockToastError).toHaveBeenCalledWith("Pick a device for role \u2068sp\u202Eine \u2067x\u2069\u2069", {
      className: "[overflow-wrap:anywhere]",
    });
  });

  it("submits name and role_assignments once every role has a device, then navigates", async () => {
    renderPage();
    fireEvent.click(screen.getAllByText("Use")[0]);
    fireEvent.change(screen.getByLabelText("New topology name"), { target: { value: "Lab 1" } });
    const selects = screen.getAllByRole("combobox");
    fireEvent.change(selects[0], { target: { value: "dev-1" } });
    fireEvent.change(selects[1], { target: { value: "dev-2" } });
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() =>
      expect(mockInstantiate.mutateAsync).toHaveBeenCalledWith({
        id: "tmpl-mine",
        name: "Lab 1",
        role_assignments: { spine: "dev-1", leaf: "dev-2" },
      }),
    );
    await waitFor(() => expect(mockNavigate).toHaveBeenCalledWith("/topology/new-topo"));
  });

  it("surfaces the backend detail on an instantiate failure", async () => {
    mockInstantiate.mutateAsync.mockRejectedValueOnce({
      response: { status: 409, data: { detail: "role spine already committed" } },
    });
    renderPage();
    fireEvent.click(screen.getAllByText("Use")[0]);
    fireEvent.change(screen.getByLabelText("New topology name"), { target: { value: "Lab 1" } });
    const selects = screen.getAllByRole("combobox");
    fireEvent.change(selects[0], { target: { value: "dev-1" } });
    fireEvent.change(selects[1], { target: { value: "dev-2" } });
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() =>
      expect(mockToastError).toHaveBeenCalledWith("role spine already committed"),
    );
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it("falls back to a generic instantiate error message with no response detail", async () => {
    mockInstantiate.mutateAsync.mockRejectedValueOnce(new Error("network down"));
    renderPage();
    fireEvent.click(screen.getAllByText("Use")[0]);
    fireEvent.change(screen.getByLabelText("New topology name"), { target: { value: "Lab 1" } });
    const selects = screen.getAllByRole("combobox");
    fireEvent.change(selects[0], { target: { value: "dev-1" } });
    fireEvent.change(selects[1], { target: { value: "dev-2" } });
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(mockToastError.mock.calls.map(([m]) => toastText(m))).toContain(
        "No usable answer came back, so the topology may have been created. Check the Topologies page before trying again.",
      ));
  });

  it("Create is disabled while the name field is blank", () => {
    renderPage();
    fireEvent.click(screen.getAllByText("Use")[0]);
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
  });

  it("shows a loading message while the template detail is still loading", () => {
    mockUseTopologyTemplate.mockReturnValue({ data: undefined, isLoading: true });
    renderPage();
    fireEvent.click(screen.getAllByText("Use")[0]);
    expect(screen.getByText("Loading template...")).toBeInTheDocument();
  });
});
