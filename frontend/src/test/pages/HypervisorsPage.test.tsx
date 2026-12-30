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
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest";

// Mock HTMLDialogElement methods (jsdom has no native <dialog> support)
beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn();
  HTMLDialogElement.prototype.close = vi.fn();
});

// Mock react-router-dom
vi.mock("react-router-dom", () => ({
  useNavigate: () => vi.fn(),
}));

// Mock react-hot-toast
const mockToastError = vi.fn();
const mockToastSuccess = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: {
    error: (...args: unknown[]) => mockToastError(...args),
    success: (...args: unknown[]) => mockToastSuccess(...args),
  },
}));

// Mock authStore
const mockUser = { id: "1", email: "admin@test.com", role: "admin", username: "admin" };
vi.mock("@/stores/authStore", () => ({
  useAuthStore: (selector: (s: { user: typeof mockUser }) => unknown) =>
    selector({ user: mockUser }),
}));

// Mock hypervisor hooks
const mockUsePaginatedHypervisors = vi.fn();
const mockCreateHypervisor = { mutateAsync: vi.fn(), isPending: false };
const mockUpdateHypervisor = { mutateAsync: vi.fn(), isPending: false };
const mockDeleteHypervisor = { mutateAsync: vi.fn(), isPending: false };

vi.mock("@/api/hypervisors", () => ({
  usePaginatedHypervisors: (...args: unknown[]) => mockUsePaginatedHypervisors(...args),
  useCreateHypervisor: () => mockCreateHypervisor,
  useUpdateHypervisor: () => mockUpdateHypervisor,
  useDeleteHypervisor: () => mockDeleteHypervisor,
}));

// Mock secrets hook (populates the secret_id picker)
const mockUseSecrets = vi.fn();
vi.mock("@/api/secrets", () => ({
  useSecrets: () => mockUseSecrets(),
}));

// Mock device groups hook (populates the "Bookable by device group" picker)
const mockUseDeviceGroups = vi.fn();
vi.mock("@/api/deviceGroups", () => ({
  useDeviceGroups: () => mockUseDeviceGroups(),
}));

import { HypervisorsPage } from "@/pages/admin/HypervisorsPage";

const SAMPLE_DEVICE_GROUPS = [
  { id: "g1", name: "Cloud Lab", description: null, created_by: null, created_at: "2026-01-01T00:00:00Z", device_count: 0, user_group_count: 1 },
  { id: "g2", name: "QA Pool", description: null, created_by: null, created_at: "2026-01-01T00:00:00Z", device_count: 3, user_group_count: 2 },
];

const SAMPLE_HYPERVISORS = [
  {
    id: "h1",
    name: "Proxmox Lab",
    description: "lab cluster",
    endpoint: "https://proxmox.example.local:8006",
    hypervisor_type: "proxmox",
    secret_id: "s1",
    enabled: true,
    device_group_id: "g1",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    modified_by: null,
  },
  {
    id: "h2",
    name: "vSphere Lab",
    description: null,
    endpoint: "https://vcenter.example.local",
    hypervisor_type: "vsphere",
    secret_id: "s2",
    enabled: false,
    device_group_id: null,
    created_at: "2026-01-02T00:00:00Z",
    updated_at: "2026-01-02T00:00:00Z",
    modified_by: null,
  },
];

const SAMPLE_SECRETS = [
  { id: "s1", name: "proxmox-cred", type: "password", description: null, managed_by: null, key_version: 1, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" },
  { id: "s2", name: "vsphere-cred", type: "password", description: null, managed_by: null, key_version: 1, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" },
];

// Issue #1650: a webhook signing key the integration service manages.
const MANAGED_SECRET = {
  id: "m1",
  name: "webhook-signing-key-abc",
  type: "token",
  description: null,
  managed_by: "integration",
  key_version: 1,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

const optionValues = (select: HTMLSelectElement) =>
  Array.from(select.options).map((o) => ({ value: o.value, disabled: o.disabled }));

describe("HypervisorsPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUsePaginatedHypervisors.mockReturnValue({
      data: { items: SAMPLE_HYPERVISORS, total: 2 },
      isLoading: false,
    });
    mockUseSecrets.mockReturnValue({ data: SAMPLE_SECRETS });
    mockUseDeviceGroups.mockReturnValue({ data: SAMPLE_DEVICE_GROUPS });
  });

  it("renders hypervisors table with data", () => {
    render(<HypervisorsPage />);
    expect(screen.getByText("Proxmox Lab")).toBeInTheDocument();
    expect(screen.getByText("vSphere Lab")).toBeInTheDocument();
    expect(screen.getByText("proxmox")).toBeInTheDocument();
    expect(screen.getByText("vsphere")).toBeInTheDocument();
  });

  it("shows loading state", () => {
    mockUsePaginatedHypervisors.mockReturnValue({ data: undefined, isLoading: true });
    render(<HypervisorsPage />);
    expect(screen.getByText("Loading hypervisors...")).toBeInTheDocument();
  });

  it("shows empty state", () => {
    mockUsePaginatedHypervisors.mockReturnValue({
      data: { items: [], total: 0 },
      isLoading: false,
    });
    render(<HypervisorsPage />);
    expect(screen.getByText("No hypervisors found")).toBeInTheDocument();
  });

  it("register button opens the create modal", () => {
    const showModalSpy = vi.fn();
    HTMLDialogElement.prototype.showModal = showModalSpy;
    render(<HypervisorsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Register Hypervisor" }));
    expect(showModalSpy).toHaveBeenCalled();
  });

  it("create validates name required", () => {
    render(<HypervisorsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Register Hypervisor" }));
    const dialog = document.querySelectorAll("dialog")[0];
    const submitBtn = Array.from(dialog.querySelectorAll("button")).find(
      (b) => b.textContent === "Register",
    )!;
    fireEvent.click(submitBtn);
    expect(mockToastError).toHaveBeenCalledWith("Name is required");
  });

  it("create validates endpoint required", () => {
    render(<HypervisorsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Register Hypervisor" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "New HV" } });
    const dialog = document.querySelectorAll("dialog")[0];
    const submitBtn = Array.from(dialog.querySelectorAll("button")).find(
      (b) => b.textContent === "Register",
    )!;
    fireEvent.click(submitBtn);
    expect(mockToastError).toHaveBeenCalledWith("Endpoint is required");
  });

  it("create validates hypervisor type required", () => {
    render(<HypervisorsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Register Hypervisor" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "New HV" } });
    fireEvent.change(screen.getByLabelText("Endpoint"), {
      target: { value: "https://hv.example.local" },
    });
    const dialog = document.querySelectorAll("dialog")[0];
    const submitBtn = Array.from(dialog.querySelectorAll("button")).find(
      (b) => b.textContent === "Register",
    )!;
    fireEvent.click(submitBtn);
    expect(mockToastError).toHaveBeenCalledWith("Hypervisor type is required");
  });

  it("create validates secret required", () => {
    render(<HypervisorsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Register Hypervisor" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "New HV" } });
    fireEvent.change(screen.getByLabelText("Endpoint"), {
      target: { value: "https://hv.example.local" },
    });
    fireEvent.change(screen.getByLabelText("Hypervisor Type"), {
      target: { value: "proxmox" },
    });
    const dialog = document.querySelectorAll("dialog")[0];
    const submitBtn = Array.from(dialog.querySelectorAll("button")).find(
      (b) => b.textContent === "Register",
    )!;
    fireEvent.click(submitBtn);
    expect(mockToastError).toHaveBeenCalledWith("A secret is required");
  });

  it("create submits a valid form", async () => {
    render(<HypervisorsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Register Hypervisor" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "New HV" } });
    fireEvent.change(screen.getByLabelText("Endpoint"), {
      target: { value: "https://hv.example.local" },
    });
    fireEvent.change(screen.getByLabelText("Hypervisor Type"), {
      target: { value: "proxmox" },
    });
    fireEvent.change(screen.getByLabelText("Secret"), { target: { value: "s1" } });
    const dialog = document.querySelectorAll("dialog")[0];
    const submitBtn = Array.from(dialog.querySelectorAll("button")).find(
      (b) => b.textContent === "Register",
    )!;
    fireEvent.click(submitBtn);
    expect(mockCreateHypervisor.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "New HV",
        endpoint: "https://hv.example.local",
        hypervisor_type: "proxmox",
        secret_id: "s1",
      }),
    );
  });

  it("edit button opens the edit modal pre-filled", () => {
    render(<HypervisorsPage />);
    const editButtons = screen.getAllByText("Edit");
    fireEvent.click(editButtons[0]);
    expect(screen.getByText("Edit Hypervisor")).toBeInTheDocument();
    expect(screen.getByDisplayValue("Proxmox Lab")).toBeInTheDocument();
    expect(screen.getByDisplayValue("https://proxmox.example.local:8006")).toBeInTheDocument();
  });

  it("delete button shows confirm dialog", () => {
    render(<HypervisorsPage />);
    const deleteButtons = screen.getAllByText("Delete");
    fireEvent.click(deleteButtons[0]);
    expect(screen.getByText("Delete Hypervisor")).toBeInTheDocument();
    expect(screen.getByText("Delete Hypervisor").closest("dialog")).toHaveAccessibleDescription(
      'Delete "Proxmox Lab"? This cannot be undone. Deletion will fail if templates reference it.',
    );
  });

  it("the delete confirmation holds a name with a stray U+2069, an open isolate, and a separator contained in its <bdi>, the sentence around it exact (issue #1854)", () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    mockUsePaginatedHypervisors.mockReturnValue({
      data: { items: [{ ...SAMPLE_HYPERVISORS[0], name: "Lab\u2069\u202E-1\u2029\u2067x" }], total: 1 },
      isLoading: false,
    });
    render(<HypervisorsPage />);
    fireEvent.click(screen.getAllByText("Delete")[0]);
    const confirm = screen.getByText("Delete Hypervisor").closest("dialog") as HTMLElement;
    const text = document.getElementById(confirm.getAttribute("aria-describedby") ?? "") as HTMLElement;
    const bdis = text.querySelectorAll("bdi");
    expect(bdis).toHaveLength(1);
    expect(bdis[0].textContent).toBe("Lab\u202E-1 \u2067x\u2069");
    expect(bdis[0]).toHaveClass("[overflow-wrap:anywhere]");
    expect(text.textContent).toBe(
      'Delete "Lab\u202E-1 \u2067x\u2069"? This cannot be undone. Deletion will fail if templates reference it.',
    );
  });

  // Mutation-failure toast surfacing. inventory (like acl) shapes error
  // detail as either a string or, on a pydantic validation failure, a list
  // of error objects; only the string case may reach toast.error directly
  // (a list passed to it renders as a raw object child and throws inside the
  // Toaster, which sits outside App.tsx's ErrorBoundary and blanks the app).
  // Mirrors GrantsPage.test.tsx's create-failure/list-shaped-detail coverage.

  it("create failure surfaces the server detail message", async () => {
    mockCreateHypervisor.mutateAsync.mockRejectedValueOnce({
      response: { status: 409, data: { detail: "This hypervisor already exists" } },
    });
    render(<HypervisorsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Register Hypervisor" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "New HV" } });
    fireEvent.change(screen.getByLabelText("Endpoint"), {
      target: { value: "https://hv.example.local" },
    });
    fireEvent.change(screen.getByLabelText("Hypervisor Type"), {
      target: { value: "proxmox" },
    });
    fireEvent.change(screen.getByLabelText("Secret"), { target: { value: "s1" } });
    const dialog = document.querySelectorAll("dialog")[0];
    const submitBtn = Array.from(dialog.querySelectorAll("button")).find(
      (b) => b.textContent === "Register",
    )!;
    fireEvent.click(submitBtn);

    await waitFor(() =>
      expect(mockToastError).toHaveBeenCalledWith("This hypervisor already exists"),
    );
  });

  it("create failure with a list-shaped detail toasts its readable text (#1314)", async () => {
    mockCreateHypervisor.mutateAsync.mockRejectedValueOnce({
      response: {
        status: 422,
        data: {
          detail: [{ type: "uuid_parsing", loc: ["body", "secret_id"], msg: "bad uuid" }],
        },
      },
    });
    render(<HypervisorsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Register Hypervisor" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "New HV" } });
    fireEvent.change(screen.getByLabelText("Endpoint"), {
      target: { value: "https://hv.example.local" },
    });
    fireEvent.change(screen.getByLabelText("Hypervisor Type"), {
      target: { value: "proxmox" },
    });
    fireEvent.change(screen.getByLabelText("Secret"), { target: { value: "s1" } });
    const dialog = document.querySelectorAll("dialog")[0];
    const submitBtn = Array.from(dialog.querySelectorAll("button")).find(
      (b) => b.textContent === "Register",
    )!;
    fireEvent.click(submitBtn);

    await waitFor(() => expect(mockToastError).toHaveBeenCalledWith("secret_id: bad uuid"));
    // The raw array must never reach toast.error.
    expect(mockToastError).not.toHaveBeenCalledWith(expect.any(Array));
  });

  it("update failure surfaces the server detail message", async () => {
    mockUpdateHypervisor.mutateAsync.mockRejectedValueOnce({
      response: { status: 409, data: { detail: "endpoint is already registered" } },
    });
    render(<HypervisorsPage />);
    const editButtons = screen.getAllByText("Edit");
    fireEvent.click(editButtons[0]);
    const dialog = document.querySelectorAll("dialog")[0];
    const submitBtn = Array.from(dialog.querySelectorAll("button")).find(
      (b) => b.textContent === "Save",
    )!;
    fireEvent.click(submitBtn);

    await waitFor(() =>
      expect(mockToastError).toHaveBeenCalledWith("endpoint is already registered"),
    );
  });

  it("delete failure surfaces the backend's 409 detail message", async () => {
    mockDeleteHypervisor.mutateAsync.mockRejectedValueOnce({
      response: {
        status: 409,
        data: { detail: "Cannot delete hypervisor: templates still reference it" },
      },
    });
    render(<HypervisorsPage />);
    const deleteButtons = screen.getAllByText("Delete");
    fireEvent.click(deleteButtons[0]);

    const confirmDialog = document.querySelectorAll("dialog")[1];
    const confirmBtn = Array.from(confirmDialog.querySelectorAll("button")).find(
      (b) => b.textContent === "Delete",
    )!;
    fireEvent.click(confirmBtn);

    await waitFor(() =>
      expect(mockToastError).toHaveBeenCalledWith(
        "Cannot delete hypervisor: templates still reference it",
      ),
    );
  });

  // Issue #456 orphan rendering: a deleted secret leaves a dangling
  // secret_id; the page must say so explicitly rather than show a bare
  // truncated id (list) or an empty dropdown (edit form).

  const ORPHANED = {
    ...SAMPLE_HYPERVISORS[0],
    id: "h3",
    name: "Orphaned HV",
    secret_id: "deadbeef-0000-4000-8000-000000000000",
  };

  it("list labels an orphaned secret reference explicitly, in amber on the words themselves", () => {
    mockUsePaginatedHypervisors.mockReturnValue({
      data: { items: [ORPHANED], total: 1 },
      isLoading: false,
    });
    render(<HypervisorsPage />);
    const words = screen.getByText("Deleted secret deadbeef");
    // A colour on the cell around them would lose to the words' own class.
    expect(words).toHaveClass("text-amber-600");
    expect(words).not.toHaveClass("text-gray-500");
    expect(words).toHaveAttribute("title", `Secret id ${ORPHANED.secret_id}`);
  });

  it("list says Loading name while secrets are still loading, and Unknown secret when they failed", () => {
    mockUsePaginatedHypervisors.mockReturnValue({
      data: { items: [ORPHANED], total: 1 },
      isLoading: false,
    });
    mockUseSecrets.mockReturnValue({ data: undefined, isError: false });
    const { rerender } = render(<HypervisorsPage />);
    expect(screen.getByText("Loading name")).toHaveClass("text-gray-500");
    expect(screen.queryByText(/Deleted secret|deadbeef/)).not.toBeInTheDocument();
    mockUseSecrets.mockReturnValue({ data: undefined, isError: true, refetch: vi.fn() });
    rerender(<HypervisorsPage />);
    expect(screen.getByText("Unknown secret")).toBeInTheDocument();
    expect(screen.queryByText(/Deleted secret|deadbeef/)).not.toBeInTheDocument();
  });

  it("edit form selects the orphaned option and warns", () => {
    mockUsePaginatedHypervisors.mockReturnValue({
      data: { items: [ORPHANED], total: 1 },
      isLoading: false,
    });
    render(<HypervisorsPage />);
    fireEvent.click(screen.getAllByText("Edit")[0]);
    const select = screen.getByLabelText("Secret") as HTMLSelectElement;
    expect(select.value).toBe("deadbeef-0000-4000-8000-000000000000");
    expect(
      screen.getByText(/references a secret that no longer exists/),
    ).toBeInTheDocument();
    // Selecting a live secret clears the warning.
    fireEvent.change(select, { target: { value: "s1" } });
    expect(
      screen.queryByText(/references a secret that no longer exists/),
    ).not.toBeInTheDocument();
  });

  // Issue #1650: a secret a service manages is never offered as a credential.
  // Any manager counts, not only the one the UI knows today.

  it.each(["integration", "another-service"])(
    "the register picker never offers a secret managed by %s",
    (managedBy) => {
      mockUseSecrets.mockReturnValue({
        data: [{ ...MANAGED_SECRET, managed_by: managedBy }, ...SAMPLE_SECRETS],
      });
      render(<HypervisorsPage />);
      fireEvent.click(screen.getByRole("button", { name: "Register Hypervisor" }));
      const select = screen.getByLabelText("Secret") as HTMLSelectElement;
      expect(optionValues(select)).toEqual([
        { value: "", disabled: false },
        { value: "s1", disabled: false },
        { value: "s2", disabled: false },
      ]);
      expect(screen.queryByText(/webhook-signing-key-abc/)).not.toBeInTheDocument();
    },
  );

  it("the edit picker of another hypervisor never offers a managed secret", () => {
    mockUseSecrets.mockReturnValue({ data: [...SAMPLE_SECRETS, MANAGED_SECRET] });
    render(<HypervisorsPage />);
    fireEvent.click(screen.getAllByText("Edit")[0]);
    const select = screen.getByLabelText("Secret") as HTMLSelectElement;
    expect(optionValues(select).map((o) => o.value)).toEqual(["", "s1", "s2"]);
  });

  it("only managed secrets: nothing is offered and the page says why", () => {
    mockUseSecrets.mockReturnValue({ data: [MANAGED_SECRET] });
    render(<HypervisorsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Register Hypervisor" }));
    const select = screen.getByLabelText("Secret") as HTMLSelectElement;
    expect(optionValues(select)).toEqual([{ value: "", disabled: false }]);
    expect(screen.getByText(/Every secret is managed by a service/)).toBeInTheDocument();
    expect(screen.getByText(/under\s+Administration, Secrets first/)).toBeInTheDocument();
    expect(screen.queryByText(/secrets API/)).not.toBeInTheDocument();
    expect(screen.queryByText(/No secrets exist yet/)).not.toBeInTheDocument();
  });

  it("no secrets at all: the hint points at Administration, Secrets, not the API", () => {
    mockUseSecrets.mockReturnValue({ data: [] });
    render(<HypervisorsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Register Hypervisor" }));
    expect(screen.getByText(/No secrets exist yet/)).toHaveTextContent(
      /Create one under\s+Administration, Secrets first/,
    );
    expect(screen.queryByText(/secrets API/)).not.toBeInTheDocument();
  });

  const POINTS_AT_MANAGED = {
    ...SAMPLE_HYPERVISORS[0],
    id: "h4",
    name: "Legacy HV",
    secret_id: "m1",
  };

  it("a hypervisor already pointing at a managed secret keeps it as a disabled current choice", async () => {
    mockUsePaginatedHypervisors.mockReturnValue({
      data: { items: [POINTS_AT_MANAGED], total: 1 },
      isLoading: false,
    });
    mockUseSecrets.mockReturnValue({ data: [...SAMPLE_SECRETS, MANAGED_SECRET] });
    render(<HypervisorsPage />);
    // Listed by name, not as a deleted secret.
    expect(within(screen.getByRole("table")).getByText("webhook-signing-key-abc")).toBeInTheDocument();
    fireEvent.click(screen.getAllByText("Edit")[0]);
    const select = screen.getByLabelText("Secret") as HTMLSelectElement;
    expect(select.value).toBe("m1");
    expect(optionValues(select)).toEqual([
      { value: "", disabled: false },
      { value: "m1", disabled: true },
      { value: "s1", disabled: false },
      { value: "s2", disabled: false },
    ]);
    expect(screen.getByText(/uses a secret the integration service manages/)).toBeInTheDocument();
    expect(screen.queryByText(/no longer exists/)).not.toBeInTheDocument();
    // Saving without choosing another keeps the stored reference.
    clickSubmit("Save");
    await waitFor(() =>
      expect(mockUpdateHypervisor.mutateAsync).toHaveBeenCalledWith(
        expect.objectContaining({ id: "h4", data: expect.objectContaining({ secret_id: "m1" }) }),
      ),
    );
  });

  it("each secret option names the secret through its isolate, the value its id (issue #1854)", () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    mockUsePaginatedHypervisors.mockReturnValue({
      data: { items: [POINTS_AT_MANAGED], total: 1 },
      isLoading: false,
    });
    mockUseSecrets.mockReturnValue({
      data: [
        { ...SAMPLE_SECRETS[0], name: "pve\u2069\u202E-cred" },
        { ...MANAGED_SECRET, name: "hook\u2029\u2067key" },
      ],
    });
    render(<HypervisorsPage />);
    fireEvent.click(screen.getAllByText("Edit")[0]);
    const select = screen.getByLabelText("Secret") as HTMLSelectElement;
    expect(Array.from(select.options).map((o) => [o.value, o.textContent])).toEqual([
      ["", "Select a secret"],
      ["m1", "\u2068hook \u2067key\u2069\u2069 (managed by integration)"],
      ["s1", "\u2068pve\u202E-cred\u2069 (password)"],
    ]);
  });

  it("the note on a managed secret says the endpoint and the type cannot change with it", () => {
    mockUsePaginatedHypervisors.mockReturnValue({
      data: { items: [POINTS_AT_MANAGED], total: 1 },
      isLoading: false,
    });
    mockUseSecrets.mockReturnValue({ data: [...SAMPLE_SECRETS, MANAGED_SECRET] });
    render(<HypervisorsPage />);
    fireEvent.click(screen.getAllByText("Edit")[0]);
    expect(
      screen.getByText(
        /Saving keeps it only while the endpoint and the type stay as they are; to change either, select another secret\./,
      ),
    ).toBeInTheDocument();
  });

  it("moving a hypervisor that keeps a managed secret toasts inventory's 422", async () => {
    const detail = "Secret is managed by a service and cannot be used as a hypervisor credential";
    mockUpdateHypervisor.mutateAsync.mockRejectedValueOnce({
      response: { status: 422, data: { detail } },
    });
    mockUsePaginatedHypervisors.mockReturnValue({
      data: { items: [POINTS_AT_MANAGED], total: 1 },
      isLoading: false,
    });
    mockUseSecrets.mockReturnValue({ data: [...SAMPLE_SECRETS, MANAGED_SECRET] });
    render(<HypervisorsPage />);
    fireEvent.click(screen.getAllByText("Edit")[0]);
    fireEvent.change(screen.getByLabelText("Endpoint"), {
      target: { value: "https://elsewhere.example:8006" },
    });
    clickSubmit("Save");
    await waitFor(() =>
      expect(mockUpdateHypervisor.mutateAsync).toHaveBeenCalledWith(
        expect.objectContaining({
          id: "h4",
          data: expect.objectContaining({
            secret_id: "m1",
            endpoint: "https://elsewhere.example:8006",
          }),
        }),
      ),
    );
    await waitFor(() => expect(mockToastError).toHaveBeenCalledWith(detail));
    expect(mockToastSuccess).not.toHaveBeenCalled();
  });

  it("choosing another secret replaces the managed one and the disabled choice goes", () => {
    mockUsePaginatedHypervisors.mockReturnValue({
      data: { items: [POINTS_AT_MANAGED], total: 1 },
      isLoading: false,
    });
    mockUseSecrets.mockReturnValue({ data: [...SAMPLE_SECRETS, MANAGED_SECRET] });
    render(<HypervisorsPage />);
    fireEvent.click(screen.getAllByText("Edit")[0]);
    const select = screen.getByLabelText("Secret") as HTMLSelectElement;
    fireEvent.change(select, { target: { value: "s1" } });
    expect(optionValues(select).map((o) => o.value)).toEqual(["", "s1", "s2"]);
    expect(screen.queryByText(/service manages/)).not.toBeInTheDocument();
  });

  // Issue #1053: the hypervisor's device group decides who may book its
  // dynamic templates; issue #1033: the Enabled flag is enforced.

  it("list shows the device group that may book, or Admins only", () => {
    render(<HypervisorsPage />);
    expect(screen.getByRole("columnheader", { name: "Bookable by" })).toBeInTheDocument();
    const table = within(screen.getByRole("table"));
    expect(table.getByText("Cloud Lab")).toBeInTheDocument();
    expect(table.getByText("Admins only")).toBeInTheDocument();
  });

  it.each([
    ["Loading name", { data: undefined, isError: false }],
    ["Unknown group", { data: undefined, isError: true }],
    ["Deleted group", { data: [], isError: false }],
  ])("says %s for a device group it cannot name, in the list and in the form (issue #2152)", (words, answer) => {
    mockUseDeviceGroups.mockReturnValue({ ...answer, refetch: vi.fn() });
    render(<HypervisorsPage />);
    const table = screen.getByRole("table");
    expect(within(table).getByText(words)).toHaveAttribute("title", "Device group id g1");
    expect(table).not.toHaveTextContent("g1");
    const row = within(table).getByText(words).closest("tr")!;
    fireEvent.click(within(row).getByText("Edit"));
    const select = screen.getByLabelText("Bookable by device group") as HTMLSelectElement;
    expect(select.value).toBe("g1");
    expect(select.selectedOptions[0]).toHaveTextContent(words);
  });

  const fillRequired = () => {
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "New HV" } });
    fireEvent.change(screen.getByLabelText("Endpoint"), {
      target: { value: "https://hv.example.local" },
    });
    fireEvent.change(screen.getByLabelText("Hypervisor Type"), {
      target: { value: "proxmox" },
    });
    fireEvent.change(screen.getByLabelText("Secret"), { target: { value: "s1" } });
  };

  const clickSubmit = (label: string) => {
    const dialog = document.querySelectorAll("dialog")[0];
    const btn = Array.from(dialog.querySelectorAll("button")).find(
      (b) => b.textContent === label,
    )!;
    fireEvent.click(btn);
  };

  it("create sends no device group by default (admins only)", () => {
    render(<HypervisorsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Register Hypervisor" }));
    fillRequired();
    expect((screen.getByLabelText("Bookable by device group") as HTMLSelectElement).value).toBe(
      "",
    );
    clickSubmit("Register");
    expect(mockCreateHypervisor.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({ device_group_id: null }),
    );
  });

  it("create sends the chosen device group", () => {
    render(<HypervisorsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Register Hypervisor" }));
    fillRequired();
    fireEvent.change(screen.getByLabelText("Bookable by device group"), {
      target: { value: "g2" },
    });
    clickSubmit("Register");
    expect(mockCreateHypervisor.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({ device_group_id: "g2" }),
    );
  });

  it("edit pre-selects the stored device group and can clear it", async () => {
    mockUpdateHypervisor.mutateAsync.mockResolvedValue({});
    render(<HypervisorsPage />);
    fireEvent.click(screen.getAllByText("Edit")[0]);
    const select = screen.getByLabelText("Bookable by device group") as HTMLSelectElement;
    expect(select.value).toBe("g1");
    fireEvent.change(select, { target: { value: "" } });
    clickSubmit("Save");
    await waitFor(() =>
      expect(mockUpdateHypervisor.mutateAsync).toHaveBeenCalledWith({
        id: "h1",
        data: expect.objectContaining({ device_group_id: null }),
      }),
    );
  });

  // Issue #1654: the whole update body of the first sample hypervisor, untouched.
  const UNTOUCHED_H1_BODY = {
    name: "Proxmox Lab",
    description: "lab cluster",
    endpoint: "https://proxmox.example.local:8006",
    hypervisor_type: "proxmox",
    secret_id: "s1",
    enabled: true,
    device_group_id: "g1",
  };

  it("edit sends an untouched description as stored, with every other key as stored (#1654)", async () => {
    mockUpdateHypervisor.mutateAsync.mockResolvedValue({});
    render(<HypervisorsPage />);
    fireEvent.click(screen.getAllByText("Edit")[0]);
    clickSubmit("Save");
    await waitFor(() =>
      expect(mockUpdateHypervisor.mutateAsync).toHaveBeenCalledWith({ id: "h1", data: UNTOUCHED_H1_BODY }),
    );
  });

  it("edit sends null for a cleared description, and the next Edit opens it empty (#1654)", async () => {
    mockUpdateHypervisor.mutateAsync.mockResolvedValue({});
    const { rerender } = render(<HypervisorsPage />);
    fireEvent.click(screen.getAllByText("Edit")[0]);
    expect(screen.getByLabelText("Description")).toHaveValue("lab cluster");
    fireEvent.change(screen.getByLabelText("Description"), { target: { value: "   " } });
    clickSubmit("Save");
    await waitFor(() => expect(mockUpdateHypervisor.mutateAsync).toHaveBeenCalledTimes(1));
    const call = mockUpdateHypervisor.mutateAsync.mock.calls[0][0];
    // toEqual would read an undefined key as absent; the key must be present and null.
    expect(call.data).toHaveProperty("description", null);
    expect(call).toEqual({ id: "h1", data: { ...UNTOUCHED_H1_BODY, description: null } });
    await waitFor(() => expect(mockToastSuccess).toHaveBeenCalledWith("Hypervisor updated"));

    // The list refetch answers what the server stored: no description.
    mockUsePaginatedHypervisors.mockReturnValue({
      data: {
        items: [{ ...SAMPLE_HYPERVISORS[0], description: null }, SAMPLE_HYPERVISORS[1]],
        total: 2,
      },
      isLoading: false,
    });
    rerender(<HypervisorsPage />);
    fireEvent.click(screen.getAllByText("Edit")[0]);
    expect(screen.getByLabelText("Description")).toHaveValue("");
  });

  it("describes the Enabled flag as enforced", () => {
    render(<HypervisorsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Register Hypervisor" }));
    expect(
      screen.getByText(/While disabled, bookings of this hypervisor's dynamic templates are refused/),
    ).toBeInTheDocument();
  });
});
