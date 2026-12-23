import { http, HttpResponse } from "msw";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest";

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = function () {
    this.setAttribute("open", "");
  };
  HTMLDialogElement.prototype.close = function () {
    this.removeAttribute("open");
  };
});

const { toastError, toastSuccess } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
}));

vi.mock("react-hot-toast", () => ({
  default: { error: toastError, success: toastSuccess },
}));

import { server } from "../mocks/server";
import { AICommitDialog } from "@/components/topology-editor/AICommitDialog";
import type { AIGenerateResponse } from "@/types/ai.types";

const PROPOSAL: AIGenerateResponse = {
  purpose: "ha pair",
  notes: "",
  file_summaries: [],
  devices: [
    {
      role: "fw1",
      template_name: "PA",
      topology_type: "PHYSICAL",
      device: {
        id: "d1",
        name: "fw1",
        template_id: "t1",
        template_name: "PA",
        template_icon: null,
        template_vendor: null,
        template_model: null,
        template_part_number: null,
        topology_type: "PHYSICAL",
        status: "AVAILABLE",
        field_data: {},
        field_data_withheld: false,
        exclusive: false,
        driver_id: null,
        driver_name: null,
        driver_sha256: null,
        driver_filename: null,
        connection_type: "Management",
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
        created_by: null,
        created_by_name: null,
        modified_by: null,
        modified_by_name: null,
        poll_interval_seconds: null,
        resolved_poll_interval_seconds: null,
      },
      config: null,
    },
  ],
  edges: [],
  elements: [],
};

function renderDialog(
  proposal: AIGenerateResponse | null = PROPOSAL,
  onCommitted = vi.fn(),
  onClose = vi.fn(),
) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrap = (children: ReactNode) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return {
    onCommitted,
    onClose,
    ...render(
      wrap(
        <AICommitDialog
          open={true}
          proposal={proposal}
          onClose={onClose}
          onCommitted={onCommitted}
        />,
      ),
    ),
  };
}

beforeEach(() => {
  toastError.mockClear();
  toastSuccess.mockClear();
});

// The error toast is a render function (it stays until dismissed, AI-UI-22):
// render its body and read the text, without the Dismiss button's glyph.
function toastText(): string {
  const [body] = toastError.mock.calls[0];
  const { container } = render(<>{(body as (t: { id: string }) => ReactNode)({ id: "toast-1" })}</>);
  return (container.textContent ?? "").replace("\u00d7", "");
}

const I = (text: string) => `\u2068${text}\u2069`;

// Issue #2042: the commit's answer can now say a push got no answer (`unknown`) or
// was not attempted before the commit's time limit (`skipped` with an error).
describe("AICommitDialog config results", () => {
  const commitAnswering = (config_results: unknown[]) =>
    server.use(
      http.post("/api/ai/commit", () =>
        HttpResponse.json({ topology_id: "t", reservation_id: "r", config_results }),
      ),
    );

  it("does not call a push with no answer failed", async () => {
    commitAnswering([
      { role: "fw1", device_id: "d1", status: "unknown", error: "no answer from execution" },
    ]);
    const { onCommitted } = renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() => expect(onCommitted).toHaveBeenCalled());
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(toastText()).toBe(
      "Topology created, but 1 device config could not be confirmed and may have been applied, so check it:\n" +
        `${I("fw1")}: ${I("no answer from execution")}`,
    );
    expect(toastText()).not.toContain("failed");
    expect(toastSuccess).not.toHaveBeenCalled();
  });

  // Issue #2220: execution answered, and the answer could not be read. The clause above
  // the reason must hold for this way of reaching `unknown` as well.
  it("does not call a push whose answer could not be read failed", async () => {
    const reason =
      "not confirmed: execution's answer could not be read, and the configure may have been " +
      "applied; check the device";
    commitAnswering([{ role: "fw1", device_id: "d1", status: "unknown", error: reason }]);
    const { onCommitted } = renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() => expect(onCommitted).toHaveBeenCalled());
    expect(toastText()).toBe(
      "Topology created, but 1 device config could not be confirmed and may have been applied, so check it:\n" +
        `${I("fw1")}: ${I(reason)}`,
    );
    expect(toastText()).not.toContain("failed");
    expect(toastText()).not.toContain("no answer");
  });

  it("names a device the time limit left unattempted, but not one without a config", async () => {
    commitAnswering([
      { role: "fw1", device_id: "d1", status: "success", run_id: "run-1" },
      {
        role: "fw2",
        device_id: "d2",
        status: "skipped",
        error: "not attempted: the commit's 300s configuration limit passed first",
      },
      { role: "fw3", device_id: "d3", status: "skipped" },
    ]);
    const { onCommitted } = renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() => expect(onCommitted).toHaveBeenCalled());
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(toastText()).toBe(
      "Topology created, but 1 device config was not attempted before the time limit:\n" +
        `${I("fw2")}: ${I("not attempted: the commit's 300s configuration limit passed first")}`,
    );
  });

  it("keeps the success toast when every device applied or had no config", async () => {
    commitAnswering([
      { role: "fw1", device_id: "d1", status: "success", run_id: "run-1" },
      { role: "fw3", device_id: "d3", status: "skipped" },
    ]);
    const { onCommitted } = renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() => expect(onCommitted).toHaveBeenCalled());
    expect(toastSuccess).toHaveBeenCalledWith("Topology and reservation created");
    expect(toastError).not.toHaveBeenCalled();
  });

  it("keeps the failed sentence for a push execution refused", async () => {
    commitAnswering([
      { role: "fw1", device_id: "d1", status: "failed", error: "Admin access required" },
    ]);
    const { onCommitted } = renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() => expect(onCommitted).toHaveBeenCalled());
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(toastText()).toBe(
      `Topology created, but 1 device config failed to apply:\n${I("fw1")}: ${I("Admin access required")}`,
    );
  });
});
