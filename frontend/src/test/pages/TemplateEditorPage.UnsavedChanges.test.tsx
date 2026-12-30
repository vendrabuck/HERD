import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { Link, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/**
 * Issue #1342: the device template editor asks before unsaved form edits are
 * thrown away, through a real data router. The template API hooks are
 * stubbed; the router, the guard, and the dialog are real.
 */

const { toastSuccess, toastError } = vi.hoisted(() => ({
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({ default: { success: toastSuccess, error: toastError } }));

const mockUseTemplate = vi.fn();
const mockCreateTemplate = { mutateAsync: vi.fn(), isPending: false };
const mockUpdateTemplate = { mutateAsync: vi.fn(), isPending: false };
vi.mock("@/api/templates", () => ({
  useTemplate: (...args: unknown[]) => mockUseTemplate(...args),
  useCreateTemplate: () => mockCreateTemplate,
  useUpdateTemplate: () => mockUpdateTemplate,
}));
vi.mock("@/api/drivers", () => ({
  useDrivers: () => ({ data: [], isLoading: false, isError: false }),
}));
vi.mock("@/api/hypervisors", () => ({
  useHypervisors: () => ({ data: [], isLoading: false, isError: false }),
}));
vi.mock("@/api/ai", () => ({
  useAIStatus: () => ({ data: { enabled: false } }),
  useSuggestTemplateIdentity: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

import { TemplateEditorPage } from "@/pages/TemplateEditorPage";
import { useAuthStore } from "@/stores/authStore";
import { MemoryDataRouter } from "../dataRouter";
import { toastText } from "../toastText";

const PORT_TEMPLATE = {
  id: "tmpl-1",
  name: "SFP28",
  template_type: "port",
  driver_id: null,
  driver_name: null,
  connection_type: null,
  hypervisor_id: null,
  exclusive: true,
  icon: null,
  description: null,
  vendor: "unknown",
  model: "unknown",
  part_number: null,
  sections: [{ name: "Primary Values", fields: [] }],
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  poll_interval_seconds: null,
};

const QUESTION = { name: "Leave without saving?" };

function Where() {
  const location = useLocation();
  return <p data-testid="where">{location.pathname}</p>;
}

function renderAt(path: string) {
  return render(
    <MemoryDataRouter initialEntries={[path]}>
      <Where />
      <Link to="/inventory">Inventory nav</Link>
      <Routes>
        <Route path="/templates/:id" element={<TemplateEditorPage />} />
        <Route path="/templates" element={<p>templates list page</p>} />
        <Route path="/inventory" element={<p>inventory page</p>} />
      </Routes>
    </MemoryDataRouter>,
  );
}

const question = () => screen.queryByRole("dialog", QUESTION);
const where = () => screen.getByTestId("where").textContent;
const nameInput = () => screen.getByLabelText("Name");

function beforeUnloadPrevented(): boolean {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

beforeEach(() => {
  act(() =>
    useAuthStore.setState({
      user: {
        id: "1",
        email: "a@b.c",
        username: "admin",
        full_name: "admin",
        contact_email: null,
        phone: null,
        is_active: true,
        role: "admin",
        created_at: "2026-01-01T00:00:00Z",
      },
    }),
  );
  mockUseTemplate.mockReturnValue({ data: PORT_TEMPLATE, isLoading: false, isError: false });
  mockCreateTemplate.mutateAsync.mockResolvedValue({ ...PORT_TEMPLATE, id: "tmpl-new" });
  mockUpdateTemplate.mutateAsync.mockResolvedValue(PORT_TEMPLATE);
});

afterEach(() => {
  vi.clearAllMocks();
  act(() => useAuthStore.setState({ user: null }));
});

describe("TemplateEditorPage unsaved changes: a new template (issue #1342)", () => {
  it("the blank form is clean: Back goes to the list at once", async () => {
    mockUseTemplate.mockReturnValue({ data: undefined, isLoading: false, isError: false });
    renderAt("/templates/new");
    expect(beforeUnloadPrevented()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("templates list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("a typed name asks before Back; Keep editing keeps it; Leave goes", async () => {
    mockUseTemplate.mockReturnValue({ data: undefined, isLoading: false, isError: false });
    renderAt("/templates/new");
    fireEvent.change(nameInput(), { target: { value: "QSFP" } });
    expect(beforeUnloadPrevented()).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    const dialog = await screen.findByRole("dialog", QUESTION);
    expect(dialog).toHaveTextContent(
      "This template has changes that are not saved. If you leave, they are lost.",
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(question()).not.toBeInTheDocument());
    expect(where()).toBe("/templates/new");
    expect(nameInput()).toHaveValue("QSFP");

    fireEvent.click(screen.getByRole("link", { name: "Inventory nav" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", QUESTION)).getByRole("button", { name: "Leave" }),
    );
    expect(await screen.findByText("inventory page")).toBeInTheDocument();
  });

  it("a successful create goes to the list without asking, though the form still read as unsaved", async () => {
    mockUseTemplate.mockReturnValue({ data: undefined, isLoading: false, isError: false });
    renderAt("/templates/new");
    fireEvent.change(screen.getByLabelText("Type"), { target: { value: "port" } });
    fireEvent.change(nameInput(), { target: { value: "QSFP" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("templates list page")).toBeInTheDocument();
    expect(mockCreateTemplate.mutateAsync).toHaveBeenCalledTimes(1);
    expect(toastSuccess).toHaveBeenCalledWith("Template created");
    expect(question()).not.toBeInTheDocument();
  });

  it("a refused create keeps the edits at stake", async () => {
    mockUseTemplate.mockReturnValue({ data: undefined, isLoading: false, isError: false });
    mockCreateTemplate.mutateAsync.mockRejectedValue(new Error("boom"));
    renderAt("/templates/new");
    fireEvent.change(screen.getByLabelText("Type"), { target: { value: "port" } });
    fireEvent.change(nameInput(), { target: { value: "QSFP" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastError.mock.calls.map(([m]) => toastText(m))).toContain(
        "No usable answer came back, so the template may have been saved. Check the Templates page before trying again.",
      ));
    expect(where()).toBe("/templates/new");
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();
  });
});

describe("TemplateEditorPage unsaved changes: an existing template (issue #1342)", () => {
  it("viewing, and editing with nothing changed, never ask", async () => {
    renderAt("/templates/tmpl-1");
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(nameInput()).toHaveValue("SFP28");
    expect(beforeUnloadPrevented()).toBe(false);
    fireEvent.click(screen.getByRole("link", { name: "Inventory nav" }));
    expect(await screen.findByText("inventory page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("an edit asks before leaving; the form's Cancel puts the template back and nothing is asked", async () => {
    renderAt("/templates/tmpl-1");
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(nameInput(), { target: { value: "SFP28 v2" } });
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", QUESTION)).getByRole("button", { name: "Keep editing" }),
    );
    await waitFor(() => expect(question()).not.toBeInTheDocument());
    expect(nameInput()).toHaveValue("SFP28 v2");

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(beforeUnloadPrevented()).toBe(false);
    // The form holds the template again, not the cancelled edit.
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(nameInput()).toHaveValue("SFP28");
    expect(beforeUnloadPrevented()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("templates list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  // The update answers what the server stored, and the template's read answers
  // the same from then on (the refetch after the update).
  function serverStores(stored: Record<string, unknown>) {
    mockUpdateTemplate.mutateAsync.mockImplementation(async ({ data }: { data: Record<string, unknown> }) => {
      const updated = {
        ...stored,
        ...Object.fromEntries(Object.entries(data).filter(([, v]) => v !== undefined)),
      };
      mockUseTemplate.mockReturnValue({ data: updated, isLoading: false, isError: false });
      return updated;
    });
  }

  it("after an update with a padded name the next Edit is clean before a keystroke", async () => {
    serverStores(PORT_TEMPLATE);
    renderAt("/templates/tmpl-1");
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(nameInput(), { target: { value: "  SFP28 v2  " } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Template updated"));
    expect(mockUpdateTemplate.mutateAsync.mock.calls[0][0].data.name).toBe("SFP28 v2");

    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(nameInput()).toHaveValue("SFP28 v2");
    expect(beforeUnloadPrevented()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("templates list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("after an update that cleared the description the next Edit is clean and empty before a keystroke", async () => {
    const described = { ...PORT_TEMPLATE, description: "Uplink optics" };
    mockUseTemplate.mockReturnValue({ data: described, isLoading: false, isError: false });
    serverStores(described);
    renderAt("/templates/tmpl-1");
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText("Description"), { target: { value: "  " } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Template updated"));
    // Issue #1654: a blank description is sent as null, which clears it.
    expect(mockUpdateTemplate.mutateAsync.mock.calls[0][0].data.description).toBeNull();
    // The view shows the cleared description as "-".
    expect(screen.getByText("Description").nextElementSibling).toHaveTextContent(/^-$/);

    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(screen.getByLabelText("Description")).toHaveValue("");
    expect(beforeUnloadPrevented()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("templates list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("a field's type changed and changed back is no edit (its null default and options read the same)", async () => {
    const withField = {
      ...PORT_TEMPLATE,
      sections: [
        {
          name: "Primary Values",
          fields: [{ key: "speed", label: "Speed", type: "string", required: false, default: null, options: null }],
        },
      ],
    };
    mockUseTemplate.mockReturnValue({ data: withField, isLoading: false, isError: false });
    renderAt("/templates/tmpl-1");
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    const fieldType = screen.getByDisplayValue("String");
    fireEvent.change(fieldType, { target: { value: "number" } });
    expect(beforeUnloadPrevented()).toBe(true);
    fireEvent.change(fieldType, { target: { value: "string" } });
    expect(beforeUnloadPrevented()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("templates list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("a successful update leaves edit mode, so leaving does not ask", async () => {
    renderAt("/templates/tmpl-1");
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(nameInput(), { target: { value: "SFP28 v2" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Template updated"));
    // The page toasts in the same task that leaves edit mode, but the render that
    // reads clean, and the effect that removes the listener, come after it: wait
    // for them (the unwaited read failed one full-suite run in three under load).
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("templates list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });
});
