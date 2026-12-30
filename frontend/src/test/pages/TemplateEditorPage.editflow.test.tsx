import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { AxiosError, type AxiosResponse } from "axios";

// Mock react-router-dom; id is controlled per test via mockParamsId.
const mockNavigate = vi.fn();
let mockParamsId = "tmpl-1";
// useNavigate and useParams only; the page's unsaved-changes guard (issue
// #1342) needs the real useBlocker under a data router (renderEditor).
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal<typeof import("react-router-dom")>()),
  useNavigate: () => mockNavigate,
  useParams: () => ({ id: mockParamsId }),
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
let mockUser: { id: string; role: string } | null = { id: "1", role: "admin" };
vi.mock("@/stores/authStore", () => ({
  useAuthStore: (selector: (s: { user: typeof mockUser }) => unknown) =>
    selector({ user: mockUser }),
}));

// Mock template hooks
const mockUseTemplate = vi.fn();
const mockCreateTemplate = { mutateAsync: vi.fn(), isPending: false };
const mockUpdateTemplate = { mutateAsync: vi.fn(), isPending: false };
vi.mock("@/api/templates", () => ({
  useTemplate: (...args: unknown[]) => mockUseTemplate(...args),
  useCreateTemplate: () => mockCreateTemplate,
  useUpdateTemplate: () => mockUpdateTemplate,
}));

// Mock driver hooks
const mockUseDrivers = vi.fn();
vi.mock("@/api/drivers", () => ({
  useDrivers: () => mockUseDrivers(),
}));

// Mock hypervisor hooks
const mockUseHypervisors = vi.fn();
vi.mock("@/api/hypervisors", () => ({
  useHypervisors: () => mockUseHypervisors(),
}));

// Mock AI hooks
const mockUseAIStatus = vi.fn();
const mockSuggestIdentity = { mutateAsync: vi.fn(), isPending: false };
vi.mock("@/api/ai", () => ({
  useAIStatus: () => mockUseAIStatus(),
  useSuggestTemplateIdentity: () => mockSuggestIdentity,
}));

import { TemplateEditorPage } from "@/pages/TemplateEditorPage";
import { MemoryDataRouter } from "../dataRouter";
import { INHERITED_MEMBER_NAMES } from "../inheritedMemberNames";
import { toastText } from "../toastText";

function renderEditor() {
  return render(
    <MemoryDataRouter>
      <TemplateEditorPage />
    </MemoryDataRouter>,
  );
}

const DEVICE_DRIVER = {
  id: "d1",
  name: "Junos Driver",
  description: "fw",
  connection_type: "Management",
  filename: "junos.zip",
  size_bytes: 1024,
  sha256: "abc",
  uploaded_by: "admin",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

const EXISTING_DEVICE_TEMPLATE = {
  id: "tmpl-1",
  name: "Edge Router",
  template_type: "device",
  driver_id: "d1",
  driver_name: "Junos Driver",
  connection_type: "Management",
  hypervisor_id: null,
  exclusive: true,
  icon: null,
  description: "existing description",
  vendor: "Cisco",
  model: "ISR4451",
  part_number: "ISR4451-X/K9",
  poll_interval_seconds: 60,
  sections: [
    {
      name: "General",
      fields: [{ key: "hostname", label: "Hostname", type: "string", required: true }],
    },
  ],
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-05T00:00:00Z",
};

function selectSave() {
  return screen.getByRole("button", { name: "Save" });
}

beforeEach(() => {
  vi.clearAllMocks();
  mockParamsId = "tmpl-1";
  mockUser = { id: "1", role: "admin" };
  mockUseTemplate.mockReturnValue({ data: EXISTING_DEVICE_TEMPLATE, isLoading: false });
  mockUseDrivers.mockReturnValue({ data: [DEVICE_DRIVER] });
  mockUseHypervisors.mockReturnValue({ data: [] });
  mockUseAIStatus.mockReturnValue({ data: { enabled: false } });
  mockCreateTemplate.mutateAsync.mockResolvedValue({});
  mockUpdateTemplate.mutateAsync.mockResolvedValue({});
});

describe("TemplateEditorPage loading and not-found states", () => {
  it("shows a loading message while an existing template is loading", () => {
    mockUseTemplate.mockReturnValue({ data: undefined, isLoading: true });
    renderEditor();
    expect(screen.getByText("Loading template...")).toBeInTheDocument();
  });

  it("shows the not-found message when the fetch answered 404", () => {
    const error = new AxiosError("Request failed", "ERR_BAD_REQUEST", undefined, undefined, {
      status: 404,
      data: { detail: "Template not found" },
    } as AxiosResponse);
    mockUseTemplate.mockReturnValue({ data: undefined, isLoading: false, isError: true, error });
    renderEditor();
    expect(screen.getByText("Template not found")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
  });

  it("shows a load error with Retry, and no editor, when the fetch failed otherwise (#1320)", () => {
    const refetch = vi.fn();
    const error = new AxiosError("Request failed", "ERR_BAD_RESPONSE", undefined, undefined, {
      status: 503,
      data: { detail: "inventory is restarting" },
    } as AxiosResponse);
    mockUseTemplate.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error,
      refetch,
    });
    renderEditor();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Could not load this template. inventory is restarting",
    );
    expect(screen.queryByText("Template not found")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry loading this template" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });
});

describe("TemplateEditorPage view mode (existing template, not editing)", () => {
  it("renders the read-only summary fields", () => {
    renderEditor();
    expect(screen.getByText("Template Details")).toBeInTheDocument();
    expect(screen.getByText("Edge Router")).toBeInTheDocument();
    expect(screen.getByText("existing description")).toBeInTheDocument();
    // The driver's name sits in its own <bdi> (issue #1854).
    const driver = screen.getByText((_content, element) => element?.tagName === "P" && element.textContent === "Junos Driver (Management)");
    expect(Array.from(driver.querySelectorAll("bdi"), (b) => b.textContent)).toEqual(["Junos Driver"]);
    expect(driver.querySelector("bdi")).toHaveClass("[overflow-wrap:anywhere]");
    expect(screen.getByText("Cisco")).toBeInTheDocument();
    expect(screen.getByText("ISR4451")).toBeInTheDocument();
    expect(screen.getByText("ISR4451-X/K9")).toBeInTheDocument();
    expect(screen.getByText("60s")).toBeInTheDocument();
  });

  it("renders section fields in the summary table with type labels and required flags", () => {
    renderEditor();
    expect(screen.getByText("General")).toBeInTheDocument();
    expect(screen.getByText("hostname")).toBeInTheDocument();
    expect(screen.getByText("Hostname")).toBeInTheDocument();
    expect(screen.getByText("Yes")).toBeInTheDocument();
  });

  it("shows 'Not polled' when poll_interval_seconds is null", () => {
    mockUseTemplate.mockReturnValue({
      data: { ...EXISTING_DEVICE_TEMPLATE, poll_interval_seconds: null },
      isLoading: false,
    });
    renderEditor();
    expect(screen.getByText("Not polled")).toBeInTheDocument();
  });

  it("shows Edit button for an admin and none of the create-mode form fields", () => {
    renderEditor();
    expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument();
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
  });

  it("hides the Edit button for a non-admin", () => {
    mockUser = { id: "1", role: "user" };
    renderEditor();
    expect(screen.queryByRole("button", { name: "Edit" })).not.toBeInTheDocument();
  });

  it("clicking Back navigates to the templates list", () => {
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(mockNavigate).toHaveBeenCalledWith("/templates");
  });
});

describe("TemplateEditorPage edit mode: entering, cancel, and save/update", () => {
  it("clicking Edit switches to the form and pre-fills fields from the existing template", () => {
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(screen.getByLabelText("Name")).toHaveValue("Edge Router");
    expect(screen.getByLabelText("Vendor *")).toHaveValue("Cisco");
    expect(screen.getByLabelText("Model *")).toHaveValue("ISR4451");
  });

  it("Type select is disabled once editing an existing template", () => {
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(screen.getByLabelText("Type")).toBeDisabled();
  });

  it("Cancel restores fields to the existing template's values and exits edit mode", () => {
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Mutated Name" } });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
    expect(screen.getByText("Edge Router")).toBeInTheDocument();
  });

  it("Save on an existing template calls update (not create) with id and no template_type in the payload", async () => {
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Edge Router v2" } });
    fireEvent.click(selectSave());

    await waitFor(() => expect(mockUpdateTemplate.mutateAsync).toHaveBeenCalledTimes(1));
    expect(mockCreateTemplate.mutateAsync).not.toHaveBeenCalled();
    const call = mockUpdateTemplate.mutateAsync.mock.calls[0][0];
    expect(call.id).toBe("tmpl-1");
    expect(call.data.name).toBe("Edge Router v2");
    expect(call.data).not.toHaveProperty("template_type");
    await waitFor(() => expect(mockToastSuccess).toHaveBeenCalledWith("Template updated"));
  });

  // Issue #1654: the whole update body of an untouched existing template; a
  // test that clears one field compares against this with that field changed.
  const UNTOUCHED_BODY = {
    name: "Edge Router",
    driver_id: "d1",
    hypervisor_id: null,
    exclusive: true,
    icon: null,
    description: "existing description",
    vendor: "Cisco",
    model: "ISR4451",
    part_number: "ISR4451-X/K9",
    sections: EXISTING_DEVICE_TEMPLATE.sections,
    poll_interval_seconds: 60,
  };

  it("an untouched description is sent as stored, with every other key as stored (#1654)", async () => {
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.click(selectSave());
    await waitFor(() => expect(mockUpdateTemplate.mutateAsync).toHaveBeenCalledTimes(1));
    expect(mockUpdateTemplate.mutateAsync.mock.calls[0][0]).toEqual({ id: "tmpl-1", data: UNTOUCHED_BODY });
  });

  it("clearing the description on edit sends null and leaves every other key as before (#1654)", async () => {
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText("Description"), { target: { value: "" } });
    fireEvent.click(selectSave());
    await waitFor(() => expect(mockUpdateTemplate.mutateAsync).toHaveBeenCalledTimes(1));
    const call = mockUpdateTemplate.mutateAsync.mock.calls[0][0];
    // toEqual would read an undefined key as absent; the key must be present and null.
    expect(call.data).toHaveProperty("description", null);
    expect(call).toEqual({ id: "tmpl-1", data: { ...UNTOUCHED_BODY, description: null } });
  });

  it("a successful update exits edit mode without navigating away", async () => {
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.click(selectSave());
    await waitFor(() => expect(mockUpdateTemplate.mutateAsync).toHaveBeenCalledTimes(1));
    expect(mockNavigate).not.toHaveBeenCalled();
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
  });

  it("surfaces the backend detail toast on a failed save", async () => {
    mockUpdateTemplate.mutateAsync.mockRejectedValueOnce({
      response: { status: 409, data: { detail: "name already taken" } },
    });
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.click(selectSave());
    await waitFor(() => expect(mockToastError).toHaveBeenCalledWith("name already taken"));
  });

  it("shows which stored fields the sections of a template opened without any still miss, and keeps the form", async () => {
    const detail =
      "The devices and ports of this template store fields that the new sections do not " +
      "define; define each one, with the type password for a password, then save the " +
      "template again. Missing: admin_password, host";
    mockUseTemplate.mockReturnValue({
      data: { ...EXISTING_DEVICE_TEMPLATE, sections: [] },
      isLoading: false,
    });
    mockUpdateTemplate.mutateAsync.mockRejectedValueOnce({
      response: { status: 409, data: { detail } },
    });
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.click(screen.getByRole("button", { name: "+ Add Section" }));
    fireEvent.change(screen.getByPlaceholderText("Section name"), { target: { value: "Access" } });
    fireEvent.click(selectSave());
    await waitFor(() => expect(mockToastError).toHaveBeenCalledWith(detail));
    expect(mockUpdateTemplate.mutateAsync.mock.calls[0][0].data.sections).toMatchObject([
      { name: "Access" },
    ]);
    expect(screen.getByPlaceholderText("Section name")).toHaveValue("Access");
  });

  it("falls back to a generic save-failure message with no response detail", async () => {
    mockUpdateTemplate.mutateAsync.mockRejectedValueOnce(new Error("network down"));
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.click(selectSave());
    await waitFor(() =>
      expect(mockToastError.mock.calls.map(([m]) => toastText(m))).toContain(
        "No usable answer came back, so the template may have been saved. Check the Templates page before trying again.",
      ),
    );
  });
});

describe("TemplateEditorPage validation on save", () => {
  it("blocks save with 'Name is required' when the name is blank", () => {
    mockParamsId = "new";
    mockUseTemplate.mockReturnValue({ data: undefined, isLoading: false });
    renderEditor();
    fireEvent.change(screen.getByLabelText("Vendor *"), { target: { value: "Cisco" } });
    fireEvent.change(screen.getByLabelText("Model *"), { target: { value: "X" } });
    fireEvent.change(screen.getByLabelText("Driver"), { target: { value: "d1" } });
    fireEvent.click(selectSave());
    expect(mockToastError).toHaveBeenCalledWith("Name is required");
    expect(mockCreateTemplate.mutateAsync).not.toHaveBeenCalled();
  });

  it("blocks save with the vendor/model message when identity is missing", () => {
    mockParamsId = "new";
    mockUseTemplate.mockReturnValue({ data: undefined, isLoading: false });
    renderEditor();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "New Tmpl" } });
    fireEvent.change(screen.getByLabelText("Driver"), { target: { value: "d1" } });
    // Save is disabled while !identityValid on create, so the button click is
    // a no-op; assert disabled instead of the toast for this path.
    expect(selectSave()).toBeDisabled();
  });

  it("blocks save with 'At least one section is required' once all sections are removed", () => {
    mockParamsId = "new";
    mockUseTemplate.mockReturnValue({ data: undefined, isLoading: false });
    renderEditor();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "New Tmpl" } });
    fireEvent.change(screen.getByLabelText("Vendor *"), { target: { value: "Cisco" } });
    fireEvent.change(screen.getByLabelText("Model *"), { target: { value: "X" } });
    fireEvent.change(screen.getByLabelText("Driver"), { target: { value: "d1" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Remove Section" })[0]);
    fireEvent.click(screen.getAllByRole("button", { name: "Remove Section" })[0]);
    fireEvent.click(selectSave());
    expect(mockToastError).toHaveBeenCalledWith("At least one section is required");
  });

  it("rejects a poll interval below the 30-second floor", () => {
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText("Health-poll interval (seconds)"), {
      target: { value: "10" },
    });
    fireEvent.click(selectSave());
    expect(mockToastError).toHaveBeenCalledWith(
      "Poll interval must be a whole number >= 30 (or blank for none)",
    );
    expect(mockUpdateTemplate.mutateAsync).not.toHaveBeenCalled();
  });

  it("rejects a non-integer poll interval", () => {
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText("Health-poll interval (seconds)"), {
      target: { value: "45.5" },
    });
    fireEvent.click(selectSave());
    expect(mockToastError).toHaveBeenCalledWith(
      "Poll interval must be a whole number >= 30 (or blank for none)",
    );
  });

  it("accepts a blank poll interval as null (no polling)", async () => {
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText("Health-poll interval (seconds)"), {
      target: { value: "" },
    });
    fireEvent.click(selectSave());
    await waitFor(() => expect(mockUpdateTemplate.mutateAsync).toHaveBeenCalledTimes(1));
    expect(mockUpdateTemplate.mutateAsync.mock.calls[0][0].data.poll_interval_seconds).toBeNull();
  });
});

describe("TemplateEditorPage section and field CRUD", () => {
  beforeEach(() => {
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  });

  it("adds a new empty section via + Add Section", () => {
    fireEvent.click(screen.getByRole("button", { name: "+ Add Section" }));
    const sectionNameInputs = screen.getAllByPlaceholderText("Section name");
    expect(sectionNameInputs).toHaveLength(2);
  });

  it("renaming a section updates its name input value", () => {
    const sectionInput = screen.getByPlaceholderText("Section name");
    fireEvent.change(sectionInput, { target: { value: "Renamed Section" } });
    expect(sectionInput).toHaveValue("Renamed Section");
  });

  it("removing a section removes its field rows too", () => {
    expect(screen.getByPlaceholderText("Key")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Remove Section" }));
    expect(screen.queryByPlaceholderText("Key")).not.toBeInTheDocument();
  });

  it("+ Add Field appends a blank field row to the section", () => {
    expect(screen.getAllByPlaceholderText("Key")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "+ Add Field" }));
    expect(screen.getAllByPlaceholderText("Key")).toHaveLength(2);
    // The new row starts blank.
    expect(screen.getAllByPlaceholderText("Key")[1]).toHaveValue("");
  });

  it("editing a field's key updates that row without affecting other fields", () => {
    fireEvent.click(screen.getByRole("button", { name: "+ Add Field" }));
    const keyInputs = screen.getAllByPlaceholderText("Key");
    fireEvent.change(keyInputs[1], { target: { value: "serial_number" } });
    expect(keyInputs[0]).toHaveValue("hostname");
    expect(screen.getAllByPlaceholderText("Key")[1]).toHaveValue("serial_number");
  });

  it("removing a field via its row Remove button drops only that row", () => {
    fireEvent.click(screen.getByRole("button", { name: "+ Add Field" }));
    fireEvent.change(screen.getAllByPlaceholderText("Key")[1], {
      target: { value: "serial_number" },
    });
    fireEvent.click(screen.getAllByTitle("Remove field")[0]);
    const remaining = screen.getAllByPlaceholderText("Key");
    expect(remaining).toHaveLength(1);
    expect(remaining[0]).toHaveValue("serial_number");
  });

  it("saving carries edited section/field state through to the update payload", async () => {
    fireEvent.click(screen.getByRole("button", { name: "+ Add Field" }));
    fireEvent.change(screen.getAllByPlaceholderText("Key")[1], { target: { value: "serial" } });
    fireEvent.change(screen.getAllByPlaceholderText("Label")[1], { target: { value: "Serial" } });
    fireEvent.click(selectSave());

    await waitFor(() => expect(mockUpdateTemplate.mutateAsync).toHaveBeenCalledTimes(1));
    const sections = mockUpdateTemplate.mutateAsync.mock.calls[0][0].data.sections;
    expect(sections[0].fields).toHaveLength(2);
    expect(sections[0].fields[1]).toMatchObject({ key: "serial", label: "Serial" });
  });
});

describe("TemplateEditorPage dynamic-vs-physical field toggling", () => {
  beforeEach(() => {
    mockParamsId = "new";
    mockUseTemplate.mockReturnValue({ data: undefined, isLoading: false });
    mockUseHypervisors.mockReturnValue({
      data: [
        {
          id: "h1",
          name: "Proxmox Lab",
          description: null,
          endpoint: "https://proxmox.local:8006",
          hypervisor_type: "proxmox",
          secret_id: "s1",
          enabled: true,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
          modified_by: null,
        },
      ],
    });
    mockUseDrivers.mockReturnValue({
      data: [
        DEVICE_DRIVER,
        {
          id: "d2",
          name: "Proxmox Recipe",
          description: "recipe",
          connection_type: "Hypervisor",
          filename: "proxmox.tar.gz",
          size_bytes: 1,
          sha256: "x",
          uploaded_by: "admin",
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
        },
      ],
    });
  });

  it("Hardware Identity block is present for device type and absent for dynamic", () => {
    renderEditor();
    expect(screen.getByText("Hardware Identity")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Type"), { target: { value: "dynamic" } });
    expect(screen.queryByText("Hardware Identity")).not.toBeInTheDocument();
  });

  it("shows the amber hint when no Hypervisor-type drivers are uploaded", () => {
    mockUseDrivers.mockReturnValue({ data: [DEVICE_DRIVER] });
    renderEditor();
    fireEvent.change(screen.getByLabelText("Type"), { target: { value: "dynamic" } });
    expect(
      screen.getByText(/No Hypervisor-type drivers uploaded yet/),
    ).toBeInTheDocument();
  });

  it("shows the amber hint when no hypervisors are registered", () => {
    mockUseHypervisors.mockReturnValue({ data: [] });
    renderEditor();
    fireEvent.change(screen.getByLabelText("Type"), { target: { value: "dynamic" } });
    expect(screen.getByText(/No hypervisors registered/)).toBeInTheDocument();
  });

  it("a fully valid dynamic template creates with driver_id and hypervisor_id, no vendor/model required", async () => {
    renderEditor();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Ubuntu VM" } });
    fireEvent.change(screen.getByLabelText("Type"), { target: { value: "dynamic" } });
    fireEvent.change(screen.getByLabelText("Recipe Driver"), { target: { value: "d2" } });
    fireEvent.change(screen.getByLabelText("Hypervisor"), { target: { value: "h1" } });
    fireEvent.click(selectSave());

    await waitFor(() => expect(mockCreateTemplate.mutateAsync).toHaveBeenCalledTimes(1));
    expect(mockCreateTemplate.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "Ubuntu VM",
        template_type: "dynamic",
        driver_id: "d2",
        hypervisor_id: "h1",
        vendor: undefined,
        model: undefined,
      }),
    );
    await waitFor(() => expect(mockNavigate).toHaveBeenCalledWith("/templates"));
  });
});

describe("TemplateEditorPage AI suggest-identity", () => {
  beforeEach(() => {
    mockUseAIStatus.mockReturnValue({ data: { enabled: true } });
  });

  it("shows the Suggest with AI button only when AI is enabled", () => {
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(screen.getByRole("button", { name: "Suggest with AI" })).toBeInTheDocument();
  });

  it("hides Suggest with AI when the status reports disabled", () => {
    mockUseAIStatus.mockReturnValue({ data: { enabled: false } });
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(screen.queryByRole("button", { name: "Suggest with AI" })).not.toBeInTheDocument();
  });

  it("blocks suggest with a toast when the name is blank", async () => {
    mockParamsId = "new";
    mockUseTemplate.mockReturnValue({ data: undefined, isLoading: false });
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Suggest with AI" }));
    expect(mockToastError).toHaveBeenCalledWith(
      "Enter a template name first; the AI uses it as the main signal.",
    );
    expect(mockSuggestIdentity.mutateAsync).not.toHaveBeenCalled();
  });

  it("applies the suggested vendor/model/part_number and toasts a success summary", async () => {
    mockSuggestIdentity.mutateAsync.mockResolvedValue({
      vendor: "Arista",
      model: "7050X3",
      part_number: "DCS-7050SX3-48YC8",
      confidence: "high",
    });
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.click(screen.getByRole("button", { name: "Suggest with AI" }));

    await waitFor(() => expect(screen.getByLabelText("Vendor *")).toHaveValue("Arista"));
    expect(screen.getByLabelText("Model *")).toHaveValue("7050X3");
    expect(screen.getByLabelText("Part Number")).toHaveValue("DCS-7050SX3-48YC8");
    // The vendor and model are isolated, and the toast breaks a long one (issue #1854).
    expect(mockToastSuccess.mock.calls).toEqual([
      ["Suggested: \u2068Arista\u2069, \u20687050X3\u2069 (confidence: high)", { className: "[overflow-wrap:anywhere]" }],
    ]);
  });

  it("holds a suggested vendor and model with a stray U+2069, an open isolate, or a separator inside their isolates (issue #1854)", async () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    mockSuggestIdentity.mutateAsync.mockResolvedValue({
      vendor: "Ari\u2069\u202Esta",
      model: "70\u2029\u2067X",
      part_number: null,
      confidence: "high",
    });
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.click(screen.getByRole("button", { name: "Suggest with AI" }));
    await waitFor(() => expect(mockToastSuccess).toHaveBeenCalled());
    expect(mockToastSuccess.mock.calls).toEqual([
      [
        "Suggested: \u2068Ari\u202Esta\u2069, \u206870 \u2067X\u2069\u2069 (confidence: high)",
        { className: "[overflow-wrap:anywhere]" },
      ],
    ]);
    // The form fields keep the raw text.
    expect(screen.getByLabelText("Vendor *")).toHaveValue("Ari\u2069\u202Esta");
  });

  it("does not overwrite part number when the suggestion omits it", async () => {
    mockSuggestIdentity.mutateAsync.mockResolvedValue({
      vendor: "Arista",
      model: "7050X3",
      part_number: null,
      confidence: "medium",
    });
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText("Part Number"), { target: { value: "kept-value" } });
    fireEvent.click(screen.getByRole("button", { name: "Suggest with AI" }));

    await waitFor(() => expect(screen.getByLabelText("Vendor *")).toHaveValue("Arista"));
    expect(screen.getByLabelText("Part Number")).toHaveValue("kept-value");
  });

  it("surfaces the backend detail toast on a suggest failure", async () => {
    mockSuggestIdentity.mutateAsync.mockRejectedValueOnce({
      response: { data: { detail: "AI provider unavailable" } },
    });
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.click(screen.getByRole("button", { name: "Suggest with AI" }));
    await waitFor(() =>
      expect(mockToastError).toHaveBeenCalledWith("AI provider unavailable"),
    );
  });
});

describe("TemplateEditorPage icon upload", () => {
  beforeEach(() => {
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  });

  it("rejects a file over 256 KB with a toast and does not set the icon", () => {
    const bigFile = new File([new Uint8Array(256 * 1024 + 1)], "big.png", {
      type: "image/png",
    });
    fireEvent.change(screen.getByLabelText("Icon"), { target: { files: [bigFile] } });
    expect(mockToastError).toHaveBeenCalledWith("Icon must be under 256 KB");
    expect(screen.queryByAltText("Template icon")).not.toBeInTheDocument();
  });

});

describe("TemplateEditorPage icon remove", () => {
  it("Remove clears a previously set icon and hides the preview", () => {
    mockUseTemplate.mockReturnValue({
      data: { ...EXISTING_DEVICE_TEMPLATE, icon: "data:image/png;base64,abc123" },
      isLoading: false,
    });
    renderEditor();
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(screen.getByAltText("Template icon")).toBeInTheDocument();
    // The icon Remove button sits beside the file input; other same-labelled
    // Remove buttons belong to field rows (title="Remove field") and are
    // matched away here by their distinct accessible name role query below.
    const iconRemove = screen
      .getAllByRole("button", { name: "Remove" })
      .find((btn) => btn.getAttribute("title") !== "Remove field")!;
    fireEvent.click(iconRemove);
    expect(screen.queryByAltText("Template icon")).not.toBeInTheDocument();
  });
});

// Issue #1772: the view mode's Type column shows a type it has no label for as
// the type itself; a type named like an inherited object member is no
// different from any other unlisted type.
describe("TemplateEditorPage view mode, field types named like inherited members", () => {
  it.each(INHERITED_MEMBER_NAMES)("shows the type %s as itself, as it shows an unlisted type", (name) => {
    mockUseTemplate.mockReturnValue({
      data: {
        ...EXISTING_DEVICE_TEMPLATE,
        sections: [
          {
            name: "General",
            fields: [
              { key: "member_field", label: "Member", type: name, required: false },
              { key: "other_field", label: "Other", type: "unlisted_type", required: false },
            ],
          },
        ],
      },
      isLoading: false,
    });
    renderEditor();
    const typeCell = (label: string) =>
      screen.getByText(label, { exact: true }).nextElementSibling as HTMLElement;
    expect(typeCell("Other").textContent).toBe("unlisted_type");
    expect(typeCell("Member").textContent).toBe(name);
  });
});
