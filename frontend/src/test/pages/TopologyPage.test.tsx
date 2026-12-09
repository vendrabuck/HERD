import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { MemoryRouter } from "react-router-dom";
import userEvent from "@testing-library/user-event";
import { renderInCountingRouter, tabTo } from "../rowNavigationHarness";

// Mock react-router-dom: only useNavigate; Link and MemoryRouter stay real
// because the row's name cell is a Link (issue #1317).
const mockNavigate = vi.fn();
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal<typeof import("react-router-dom")>()),
  useNavigate: () => mockNavigate,
}));

// Mock the bulk import/export API calls so BulkImportExport renders inert.
vi.mock("@/api/bulk", () => ({
  exportTopologies: vi.fn(),
  importTopologies: vi.fn(),
}));

// Mock authStore
let mockUser: { id: string; role: string } | null = {
  id: "user-1",
  role: "user",
};
vi.mock("@/stores/authStore", () => ({
  useAuthStore: (selector: (s: { user: typeof mockUser }) => unknown) =>
    selector({ user: mockUser }),
}));

// The list controls (issue #958) persist through usePreferencesStore, which
// best-effort PATCHes the backend; mock that transport.
vi.mock("@/api/userProfile", () => ({
  getPreferences: vi.fn(),
  patchPreferences: vi.fn().mockResolvedValue({}),
  resetPreferences: vi.fn(),
}));

// Mock topology hooks
const mockUsePaginatedTopologies = vi.fn();
const mockCreateTopology = { mutateAsync: vi.fn(), isPending: false };
const mockDeleteTopology = { mutateAsync: vi.fn(), isPending: false };
const mockCloneTopology = { mutateAsync: vi.fn(), isPending: false };

vi.mock("@/api/topologies", () => ({
  usePaginatedTopologies: (...args: unknown[]) => mockUsePaginatedTopologies(...args),
  useCreateTopology: () => mockCreateTopology,
  useDeleteTopology: () => mockDeleteTopology,
  useCloneTopology: () => mockCloneTopology,
  useBulkDeleteTopologies: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

import { TopologyPage } from "@/pages/TopologyPage";
import type { TopologyListItem } from "@/types/topology.types";

// List rows as GET /cabling/topologies sends them (cabling's TopologyResponse):
// no canvas_data, which only the detail routes carry.
const TOPO_MINE: TopologyListItem = {
  id: "topo-mine",
  name: "My Lab",
  created_by: "user-1",
  owner_name: "Me",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-02T00:00:00Z",
  modified_by: null,
  revision: 0,
};

const TOPO_OTHER: TopologyListItem = {
  id: "topo-other",
  name: "Their Lab",
  created_by: "user-2",
  owner_name: "Someone Else",
  created_at: "2026-01-03T00:00:00Z",
  updated_at: "2026-01-04T00:00:00Z",
  modified_by: null,
  revision: 0,
};

function renderPage() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TopologyPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mockUser = { id: "user-1", role: "user" };
  mockCreateTopology.mutateAsync.mockResolvedValue({ id: "new-topo" });
  mockDeleteTopology.mutateAsync.mockResolvedValue(undefined);
  mockCloneTopology.mutateAsync.mockResolvedValue({ id: "cloned-topo" });
  mockUsePaginatedTopologies.mockReturnValue({
    data: { items: [TOPO_MINE, TOPO_OTHER], total: 2, skip: 0, limit: 50 },
    isLoading: false,
    isError: false,
  });
});

describe("TopologyPage loading/error/empty states", () => {
  it("shows the loading status text while fetching", () => {
    mockUsePaginatedTopologies.mockReturnValue({ data: undefined, isLoading: true, isError: false });
    renderPage();
    expect(screen.getByText("Loading topologies...")).toHaveAttribute("role", "status");
  });

  it("shows the exact error text on a failed fetch", () => {
    const refetch = vi.fn();
    mockUsePaginatedTopologies.mockReturnValue({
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
      "Could not load topologies. database is down",
    );
    expect(screen.queryByText(/No topologies/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry loading topologies" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("shows the exact empty-state text when there are zero topologies", () => {
    mockUsePaginatedTopologies.mockReturnValue({
      data: { items: [], total: 0, skip: 0, limit: 50 },
      isLoading: false,
      isError: false,
    });
    renderPage();
    expect(
      screen.getByText("No topologies yet. Create one to get started."),
    ).toBeInTheDocument();
  });
});

describe("TopologyPage link to the topology templates page (issue #1328)", () => {
  it.each([
    ["with rows", false, false],
    ["loading", true, false],
    ["failed", false, true],
  ])("the header links to /topology-templates beside New Topology (%s)", (_label, isLoading, isError) => {
    if (isLoading || isError) {
      mockUsePaginatedTopologies.mockReturnValue({
        data: undefined,
        isLoading,
        isError,
        error: isError ? { response: { status: 500 } } : undefined,
        refetch: vi.fn(),
      });
    }
    renderPage();
    const link = screen.getByRole("link", { name: "Topology templates" });
    expect(link).toHaveAttribute("href", "/topology-templates");
    // Beside New Topology: the two share one header control group.
    const newTopology = screen.getByRole("button", { name: "New Topology" });
    expect(link.parentElement).toBe(newTopology.parentElement);
  });
});

describe("TopologyPage list rendering and row permissions", () => {
  it("renders rows with name, owner, and the topology count", () => {
    renderPage();
    expect(screen.getByText("Topologies")).toBeInTheDocument();
    expect(screen.getByText("(2)")).toBeInTheDocument();
    expect(screen.getByText("My Lab")).toBeInTheDocument();
    expect(screen.getByText("Their Lab")).toBeInTheDocument();
    expect(screen.getByText("Me")).toBeInTheDocument();
  });

  it("a non-admin sees Delete only on their own topology row", () => {
    renderPage();
    const rows = screen.getAllByRole("row").slice(1); // drop header row
    const mineRow = rows.find((r) => r.textContent?.includes("My Lab"))!;
    const otherRow = rows.find((r) => r.textContent?.includes("Their Lab"))!;
    expect(within(mineRow).getByText("Delete")).toBeInTheDocument();
    expect(within(otherRow).queryByText("Delete")).not.toBeInTheDocument();
  });

  it("an admin sees Delete on every row regardless of owner", () => {
    mockUser = { id: "user-1", role: "admin" };
    renderPage();
    const rows = screen.getAllByRole("row").slice(1);
    const otherRow = rows.find((r) => r.textContent?.includes("Their Lab"))!;
    expect(within(otherRow).getByText("Delete")).toBeInTheDocument();
  });

  it("clicking a row navigates to the topology editor by id", () => {
    renderPage();
    fireEvent.click(screen.getByText("My Lab").closest("tr") as HTMLElement);
    expect(mockNavigate).toHaveBeenCalledWith("/topology/topo-mine");
  });
});

describe("TopologyPage create flow", () => {
  it("submits the trimmed name and navigates to the new topology on success", async () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "New Topology" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "  Fresh Lab  " } });
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() =>
      expect(mockCreateTopology.mutateAsync).toHaveBeenCalledWith({ name: "Fresh Lab" }),
    );
    await waitFor(() => expect(mockNavigate).toHaveBeenCalledWith("/topology/new-topo"));
  });

  it("Create is disabled while the name field is blank", () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "New Topology" }));
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
  });

  it("keeps the modal open and does not navigate when create fails", async () => {
    mockCreateTopology.mutateAsync.mockRejectedValueOnce(new Error("boom"));
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "New Topology" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Fresh Lab" } });
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(mockCreateTopology.mutateAsync).toHaveBeenCalledTimes(1));
    expect(mockNavigate).not.toHaveBeenCalled();
    // The name field survives so the user can retry without retyping.
    expect(screen.getByLabelText("Name")).toHaveValue("Fresh Lab");
  });
});

describe("TopologyPage clone flow", () => {
  it("pre-fills the clone name as '<name> (copy)' and submits it", async () => {
    renderPage();
    const rows = screen.getAllByRole("row").slice(1);
    const mineRow = rows.find((r) => r.textContent?.includes("My Lab"))!;
    fireEvent.click(within(mineRow).getByText("Clone"));

    expect(screen.getByLabelText("Name for the clone")).toHaveValue("My Lab (copy)");
    const dialog = screen.getByText("Clone Topology").closest("dialog")!;
    fireEvent.click(within(dialog).getByRole("button", { name: "Clone" }));

    await waitFor(() =>
      expect(mockCloneTopology.mutateAsync).toHaveBeenCalledWith({
        id: "topo-mine",
        name: "My Lab (copy)",
      }),
    );
    await waitFor(() => expect(mockNavigate).toHaveBeenCalledWith("/topology/cloned-topo"));
  });

  it("clicking Clone does not also trigger the row's navigate-to-editor handler", () => {
    renderPage();
    const rows = screen.getAllByRole("row").slice(1);
    const mineRow = rows.find((r) => r.textContent?.includes("My Lab"))!;
    fireEvent.click(within(mineRow).getByText("Clone"));
    expect(mockNavigate).not.toHaveBeenCalled();
  });
});

describe("TopologyPage delete flow", () => {
  it("confirming the delete dialog calls delete with the row id", async () => {
    renderPage();
    const rows = screen.getAllByRole("row").slice(1);
    const mineRow = rows.find((r) => r.textContent?.includes("My Lab"))!;
    fireEvent.click(within(mineRow).getByText("Delete"));

    const dialog = screen.getByText("Delete topology?").closest("dialog")!;
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(mockDeleteTopology.mutateAsync).toHaveBeenCalledWith("topo-mine"));
  });

  it("cancelling the delete dialog does not call delete", () => {
    renderPage();
    const rows = screen.getAllByRole("row").slice(1);
    const mineRow = rows.find((r) => r.textContent?.includes("My Lab"))!;
    fireEvent.click(within(mineRow).getByText("Delete"));
    const dialog = screen.getByText("Delete topology?").closest("dialog")!;
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(mockDeleteTopology.mutateAsync).not.toHaveBeenCalled();
  });

  it("clicking the row Delete button does not also navigate to the editor", () => {
    renderPage();
    const rows = screen.getAllByRole("row").slice(1);
    const mineRow = rows.find((r) => r.textContent?.includes("My Lab"))!;
    fireEvent.click(within(mineRow).getByText("Delete"));
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it("closes the confirm dialog when the delete mutation fails, as after a success (issue #1782)", async () => {
    mockDeleteTopology.mutateAsync.mockRejectedValueOnce(new Error("boom"));
    renderPage();
    const rows = screen.getAllByRole("row").slice(1);
    const mineRow = rows.find((r) => r.textContent?.includes("My Lab"))!;
    fireEvent.click(within(mineRow).getByText("Delete"));
    const dialog = screen.getByText("Delete topology?").closest("dialog")!;
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(mockDeleteTopology.mutateAsync).toHaveBeenCalledTimes(1));
    // Issue #1142: the dialog stays MOUNTED (and keeps its title) when closed,
    // so the title text proves nothing; read the dialog's own open state. A
    // failure may have deleted the topology (a lost answer), so the dialog
    // does not invite a retry; the hook has shown the failure and the list
    // is read again (issue #1782).
    await waitFor(() => expect(dialog).not.toHaveAttribute("open"));
  });
});

describe("TopologyPage modal Cancel buttons", () => {
  it("New Topology modal Cancel closes the dialog (open attribute cleared) without creating", () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "New Topology" }));
    const dialog = screen.getByLabelText("Name").closest("dialog")!;
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(dialog).not.toHaveAttribute("open");
    expect(mockCreateTopology.mutateAsync).not.toHaveBeenCalled();
  });

  it("Clone Topology modal Cancel closes the dialog without submitting", () => {
    renderPage();
    const rows = screen.getAllByRole("row").slice(1);
    const mineRow = rows.find((r) => r.textContent?.includes("My Lab"))!;
    fireEvent.click(within(mineRow).getByText("Clone"));
    const dialog = screen.getByText("Clone Topology").closest("dialog")!;
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(dialog).not.toHaveAttribute("open");
    expect(mockCloneTopology.mutateAsync).not.toHaveBeenCalled();
  });

  it("keeps the clone modal open and does not navigate when clone fails", async () => {
    mockCloneTopology.mutateAsync.mockRejectedValueOnce(new Error("boom"));
    renderPage();
    const rows = screen.getAllByRole("row").slice(1);
    const mineRow = rows.find((r) => r.textContent?.includes("My Lab"))!;
    fireEvent.click(within(mineRow).getByText("Clone"));
    const dialog = screen.getByText("Clone Topology").closest("dialog")!;
    fireEvent.click(within(dialog).getByRole("button", { name: "Clone" }));

    await waitFor(() => expect(mockCloneTopology.mutateAsync).toHaveBeenCalledTimes(1));
    expect(mockNavigate).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Name for the clone")).toHaveValue("My Lab (copy)");
  });
});

describe("TopologyPage keyboard row navigation (issue #1317)", () => {
  it("Tab reaches the name link and Enter opens the editor, navigating once", async () => {
    const user = userEvent.setup();
    const { navigations } = renderInCountingRouter(<TopologyPage />, "/topology");
    const link = screen.getByRole("link", { name: "My Lab" });
    expect(link).toHaveAttribute("href", "/topology/topo-mine");

    await tabTo(user, link);
    await user.keyboard("{Enter}");

    await screen.findByTestId("destination");
    expect(navigations).toEqual(["/topology/topo-mine"]);
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it("a click on the row's select checkbox selects the row and does not navigate", async () => {
    const user = userEvent.setup();
    const { navigations } = renderInCountingRouter(<TopologyPage />, "/topology");
    const checkbox = screen.getByRole("checkbox", { name: "Select topology My Lab" });

    await user.click(checkbox);

    expect(checkbox).toBeChecked();
    expect(navigations).toEqual([]);
    expect(mockNavigate).not.toHaveBeenCalled();
  });
});
