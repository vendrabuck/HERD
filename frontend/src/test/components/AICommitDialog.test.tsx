import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect, vi, afterEach, beforeAll, beforeEach } from "vitest";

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
import {
  AICommitDialog,
  TOPOLOGY_NAME_MAX_LENGTH,
  WINDOW_CHANGED_NOTE,
} from "@/components/topology-editor/AICommitDialog";
import { AVAILABILITY_SETTLE_MS } from "@/hooks/useSettledAvailabilityRequest";
import { toLocalInputValue } from "@/lib/localDateTimeInput";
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

const PROPOSAL_WITH_ELEMENT: AIGenerateResponse = {
  ...PROPOSAL,
  edges: [{ source_role: "fw1", target_role: "mgmt-seg", layer: "L2" }],
  elements: [
    {
      role: "mgmt-seg",
      element_type: "vlan_segment",
      label: "Mgmt VLAN",
      attrs: { vlan_id: 100 },
    },
  ],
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

describe("AICommitDialog", () => {
  it("renders the commit form with a default topology name and device summary", () => {
    renderDialog();
    expect(screen.getByText("Commit AI proposal")).toBeInTheDocument();
    expect(
      screen.getByText(/1 devices, 0 edges\./i),
    ).toBeInTheDocument();
    const name = screen.getByLabelText("Topology name") as HTMLInputElement;
    expect(name.value).toMatch(/^AI: ha pair/);
  });

  it("toasts an error when topology name is empty", async () => {
    renderDialog();
    const name = screen.getByLabelText("Topology name") as HTMLInputElement;
    fireEvent.change(name, { target: { value: "   " } });
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Topology name is required"),
    );
  });

  it("toasts an error when end time is not after start time", async () => {
    renderDialog();
    const start = screen.getByLabelText("Start time") as HTMLInputElement;
    const end = screen.getByLabelText("End time") as HTMLInputElement;
    fireEvent.change(end, { target: { value: start.value } });
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "End time must be after start time",
      ),
    );
  });

  it("calls onCommitted with the successful response", async () => {
    const response = {
      topology_id: "t-new",
      reservation_id: "r-new",
      config_results: [],
    };
    server.use(
      http.post("/api/ai/commit", () => HttpResponse.json(response)),
    );
    const { onCommitted } = renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() => expect(onCommitted).toHaveBeenCalledWith(response));
    expect(toastSuccess).toHaveBeenCalledWith(
      "Topology and reservation created",
    );
  });

  // Issue #2066: the toast names each device whose config did not apply, by
  // its proposal role, with the commit answer's reason, and stays until
  // dismissed since the dialog closes and the editor moves on.
  it("names each failed device config's role and reason in a toast that stays until dismissed", async () => {
    server.use(
      http.post("/api/ai/commit", () =>
        HttpResponse.json({
          topology_id: "t-new",
          reservation_id: "r-new",
          config_results: [
            { role: "fw1", device_id: "d1", status: "failed", error: "Driver cannot configure this device" },
            { role: "sw<b>1</b>", device_id: "d2", status: "failed", error: null },
            { role: "rtr1", device_id: "d3", status: "success" },
          ],
        }),
      ),
    );
    const { onClose } = renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalled();
    const [body, options] = toastError.mock.calls[0];
    expect(options).toEqual({ className: "[overflow-wrap:anywhere]", duration: Infinity });
    const { container } = render(<>{(body as (t: { id: string }) => ReactNode)({ id: "toast-1" })}</>);
    expect(container.querySelector("b")).toBeNull();
    expect(container.textContent?.replace("\u00d7", "")).toBe(
      [
        "Topology created, but 2 device configs failed to apply:",
        "\u2068fw1\u2069: \u2068Driver cannot configure this device\u2069",
        "\u2068sw<b>1</b>\u2069: \u2068no reason given\u2069",
      ].join("\n"),
    );
  });

  it("forwards elements and their attachment edges in the commit body", async () => {
    let capturedBody: unknown;
    server.use(
      http.post("/api/ai/commit", async ({ request }) => {
        capturedBody = await request.json();
        return HttpResponse.json({
          topology_id: "t-new",
          reservation_id: "r-new",
          config_results: [],
        });
      }),
    );
    renderDialog(PROPOSAL_WITH_ELEMENT);
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() => expect(capturedBody).toBeDefined());
    expect(capturedBody).toMatchObject({
      elements: [
        {
          role: "mgmt-seg",
          element_type: "vlan_segment",
          label: "Mgmt VLAN",
          attrs: { vlan_id: 100 },
        },
      ],
      edges: [{ source_role: "fw1", target_role: "mgmt-seg", layer: "L2" }],
    });
  });

  it("toasts the backend detail when commit fails", async () => {
    server.use(
      http.post("/api/ai/commit", () =>
        HttpResponse.json({ detail: "device unavailable" }, { status: 409 }),
      ),
    );
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Commit failed: device unavailable",
      ),
    );
  });

  it("keeps a 502's words until dismissed, since they say what may be booked and where to look (issue #2260)", async () => {
    const detail =
      "The reservation may have been booked: no clear answer came from reservations, and the booking may still be running.";
    server.use(http.post("/api/ai/commit", () => HttpResponse.json({ detail }, { status: 502 })));
    const { onClose } = renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    const [body, options] = toastError.mock.calls[0];
    expect(options).toEqual({ duration: Infinity });
    const { container } = render(<>{(body as (t: { id: string }) => ReactNode)({ id: "toast-1" })}</>);
    expect(container.textContent).toContain(`Commit failed: ${detail}`);
    expect(onClose).not.toHaveBeenCalled();
  });

  // Issue #2140: a device lost to another booking is named as the proposal
  // names it; the reservations sentence, which names it by id, is not shown.
  const windowConflict = (deviceIds: string[]) =>
    HttpResponse.json(
      {
        detail: {
          error: "reservation_window_conflict",
          message: `Failed to create reservation: Time conflict: devices ['${deviceIds.join("', '")}'] already reserved in the requested window`,
          conflicts: deviceIds.map((device_id, i) => ({
            device_id,
            free_at: "2030-01-07T12:00:00Z",
            free_at_is_lower_bound: i > 0,
            busy: [{ start_time: "2030-01-07T10:00:00Z", end_time: "2030-01-07T12:00:00Z" }],
          })),
        },
      },
      { status: 409 },
    );
  const FREE = new Date("2030-01-07T12:00:00Z").toLocaleString();

  it("names a device lost to another booking by its proposed name, never its id (issue #2140)", async () => {
    server.use(http.post("/api/ai/commit", () => windowConflict(["d1"])));
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        `Commit refused: 1 device is booked in this window\n\u2068fw1\u2069: busy in this window, free from ${FREE}`,
        { className: "[overflow-wrap:anywhere]" },
      ),
    );
    const text = String(toastError.mock.calls.at(-1)?.[0]);
    expect(text).not.toContain("Time conflict");
    expect(text).not.toContain("d1");
  });

  it("names a refused device the proposal does not hold in words (issue #2140)", async () => {
    server.use(http.post("/api/ai/commit", () => windowConflict(["d1", "ffffffff-not-proposed"])));
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Commit refused: 2 devices are booked in this window\n" +
          `\u2068fw1\u2069: busy in this window, free from ${FREE}\n` +
          `Unknown device: busy in this window, free from ${FREE} at the earliest`,
        { className: "[overflow-wrap:anywhere]" },
      ),
    );
    expect(String(toastError.mock.calls.at(-1)?.[0])).not.toContain("ffffffff");
  });

  it("keeps the generic text for a 409 whose conflicts it cannot read (issue #2140)", async () => {
    server.use(
      http.post("/api/ai/commit", () =>
        HttpResponse.json(
          { detail: { error: "reservation_window_conflict", message: "Failed to create reservation: busy", conflicts: [] } },
          { status: 409 },
        ),
      ),
    );
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(String(toastError.mock.calls.at(-1)?.[0])).toMatch(/^Commit failed/);
  });

  it("renders nothing inside the modal when proposal is null", () => {
    renderDialog(null);
    expect(screen.queryByLabelText("Topology name")).not.toBeInTheDocument();
  });

  it("toasts a plain-words per-edge list for a structured topology_unwireable 422", async () => {
    server.use(
      http.post("/api/ai/commit", () =>
        HttpResponse.json(
          {
            detail: {
              error: "topology_unwireable",
              invalid_edges: [
                { edge_id: "e1", source_role: "fw-a", target_role: "sw-a", reason: "no_path" },
              ],
              message: "1 proposed connection cannot be wired with the current cabling",
            },
          },
          { status: 422 },
        ),
      ),
    );
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Commit failed: cannot wire this topology\n\u2068fw-a\u2069 to \u2068sw-a\u2069: no cable path",
        { className: "[overflow-wrap:anywhere]" },
      ),
    );
  });

  it("holds a role name with a stray U+2069, an open isolate, or a separator inside its isolate (issue #1854)", async () => {
    // The stray U+2069 is dropped, the U+000A is a space (no new line), the open U+2067 is closed.
    server.use(
      http.post("/api/ai/commit", () =>
        HttpResponse.json(
          {
            detail: {
              error: "topology_unwireable",
              invalid_edges: [
                { edge_id: "e1", source_role: "fw\u2069\u202E-a", target_role: "sw\n\u2067x", reason: "no_path" },
              ],
              message: "1 proposed connection cannot be wired with the current cabling",
            },
          },
          { status: 422 },
        ),
      ),
    );
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Commit failed: cannot wire this topology\n\u2068fw\u202E-a\u2069 to \u2068sw \u2067x\u2069\u2069: no cable path",
        { className: "[overflow-wrap:anywhere]" },
      ),
    );
  });

  it("falls back to the generic detail toast for a non-topology_unwireable 422", async () => {
    server.use(
      http.post("/api/ai/commit", () =>
        HttpResponse.json({ detail: "some other structured problem" }, { status: 422 }),
      ),
    );
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Commit failed: some other structured problem",
      ),
    );
  });
});


describe("AICommitDialog defaults (#1040)", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("defaults the window to one to five hours from now", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 2, 10, 10, 0));
    renderDialog();
    expect((screen.getByLabelText("Start time") as HTMLInputElement).value).toBe(
      "2026-03-10T11:00",
    );
    expect((screen.getByLabelText("End time") as HTMLInputElement).value).toBe(
      "2026-03-10T15:00",
    );
  });

  // Cabling holds a topology name to 100 characters, so a longer default made the
  // commit fail with a 422.
  describe("the default topology name", () => {
    const TIME = " (2026-03-10 10:00)";
    const nameWith = (purpose: string) => {
      vi.useFakeTimers({ toFake: ["Date"] });
      vi.setSystemTime(new Date(2026, 2, 10, 10, 0));
      renderDialog({ ...PROPOSAL, purpose });
      return (screen.getByLabelText("Topology name") as HTMLInputElement).value;
    };

    it("keeps a short purpose whole", () => {
      expect(nameWith("ha pair")).toBe("AI: ha pair" + TIME);
    });

    it("cuts a long purpose so the name fits in 100, keeping the prefix and the time", () => {
      const name = nameWith("p".repeat(300));
      expect(name.length).toBe(100);
      expect(name).toBe("AI: " + "p".repeat(100 - 4 - TIME.length) + TIME);
    });

    it("never splits a surrogate pair at the cut", () => {
      const room = 100 - 4 - TIME.length;
      const name = nameWith("a".repeat(room - 1) + "\u{1F600}tail");
      expect(name).toBe("AI: " + "a".repeat(room - 1) + TIME);
      expect(name).not.toMatch(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])/);
    });

    it("limits the name input to 100 characters", () => {
      renderDialog();
      expect(TOPOLOGY_NAME_MAX_LENGTH).toBe(100);
      expect((screen.getByLabelText("Topology name") as HTMLInputElement).maxLength).toBe(100);
    });
  });

  it("offers Apply device configs only when a resolved device has a non-empty config", () => {
    const withConfig = (config: Record<string, unknown> | null, resolved = true) => ({
      ...PROPOSAL,
      devices: [
        { ...PROPOSAL.devices[0], device: resolved ? PROPOSAL.devices[0].device : null, config },
      ],
    });
    const checkbox = () => screen.queryByRole("checkbox", { name: /Apply device configs/ });

    const { unmount } = renderDialog(withConfig(null));
    expect(checkbox()).toBeNull();
    unmount();

    const empty = renderDialog(withConfig({}));
    expect(checkbox()).toBeNull();
    empty.unmount();

    const unresolved = renderDialog(withConfig({ vlan: 10 }, false));
    expect(checkbox()).toBeNull();
    unresolved.unmount();

    renderDialog(withConfig({ vlan: 10 }));
    expect(checkbox()).not.toBeNull();
    expect(checkbox()).not.toBeChecked();
    // #1041: a non-admin with a device manage grant may apply configs too.
    expect(checkbox()).toHaveAccessibleName(/Needs admin, or a manage grant on each device/);
  });
});

// Issue #1939: the commit books a reservation over the typed window, so the
// dialog says which proposed devices another booking holds in it and when
// each is free again. The commit's own refusal arrives relayed as a sentence
// (the AI commit path is unchanged), so this check is what names a time.
describe("AICommitDialog availability (issue #1939)", () => {
  type Body = { device_ids: string[]; start_time: string; end_time: string };
  const FREE_AT = "2030-01-01T09:00:00Z";

  it("asks for the proposed devices over the default window and lists the busy one by name", async () => {
    const bodies: Body[] = [];
    server.use(
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as Body;
        bodies.push(body);
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) => ({
            device_id: id,
            exclusive: true,
            free: false,
            free_at: FREE_AT,
            free_at_is_lower_bound: false,
            busy: [{ start_time: "2029-12-31T00:00:00Z", end_time: FREE_AT }],
          })),
        });
      }),
    );
    renderDialog();
    const list = await screen.findByRole("list", { name: "Busy in this window" });
    expect(list.textContent).toBe(`fw1Busyfree from ${new Date(FREE_AT).toLocaleString()}`);
    // Announced: the list is inside the polite status region.
    expect(list.closest('[role="status"]')).not.toBeNull();
    expect(bodies[0].device_ids).toEqual(["d1"]);
    const start = screen.getByLabelText("Start time") as HTMLInputElement;
    const end = screen.getByLabelText("End time") as HTMLInputElement;
    expect(bodies[0].start_time).toBe(new Date(start.value).toISOString());
    expect(bodies[0].end_time).toBe(new Date(end.value).toISOString());
    expect(screen.getByRole("button", { name: "Commit" })).toBeEnabled();
  });

  it("asks nothing while the dialog is closed, and asks once it opens", async () => {
    // The page keeps the proposal, and so the form, mounted under a closed
    // dialog after Cancel.
    let calls = 0;
    server.use(
      http.post("/api/reservations/availability", async ({ request }) => {
        calls += 1;
        const body = (await request.json()) as Body;
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) => ({
            device_id: id,
            exclusive: true,
            free: true,
            free_at: null,
            free_at_is_lower_bound: false,
            busy: [],
          })),
        });
      }),
    );
    const client = createQueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const dialog = (open: boolean) => (
      <QueryClientProvider client={client}>
        <AICommitDialog open={open} proposal={PROPOSAL} onClose={vi.fn()} onCommitted={vi.fn()} />
      </QueryClientProvider>
    );
    const { rerender } = render(dialog(false));
    await new Promise((resolve) => setTimeout(resolve, 30));
    expect(calls).toBe(0);
    rerender(dialog(true));
    await waitFor(() => expect(calls).toBe(1));
  });

  // Issue #1968: the window the dialog opens with is asked about at once, with
  // no pause, and a window typed after that only once it has settled. Only
  // setTimeout and clearTimeout are faked; the clock moves only when the test
  // moves it.
  it("asks about the window it opens with at once, and about a typed window once it has settled", async () => {
    const realSetTimeout = globalThis.setTimeout;
    const flush = async () => {
      for (let i = 0; i < 20; i++) {
        await act(() => vi.advanceTimersByTimeAsync(0));
        await act(() => new Promise((resolve) => realSetTimeout(resolve, 0)));
      }
    };
    const bodies: Body[] = [];
    server.use(
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as Body;
        bodies.push(body);
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) => ({
            device_id: id,
            exclusive: true,
            free: true,
            free_at: null,
            free_at_is_lower_bound: false,
            busy: [],
          })),
        });
      }),
    );
    const client = createQueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const dialog = (open: boolean) => (
      <QueryClientProvider client={client}>
        <AICommitDialog open={open} proposal={PROPOSAL} onClose={vi.fn()} onCommitted={vi.fn()} />
      </QueryClientProvider>
    );
    // Date is faked too, at a fixed local midday in June, far from any zone's
    // daylight saving change: near a fall-back change the default end plus an
    // hour can read as the same local time, which would change nothing.
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
    vi.setSystemTime(new Date(2026, 5, 10, 12, 0));
    try {
      const { rerender } = render(dialog(false));
      await flush();
      expect(bodies).toHaveLength(0);
      rerender(dialog(true));
      await flush();
      expect(bodies).toHaveLength(1);
      const end = screen.getByLabelText("End time") as HTMLInputElement;
      expect(bodies[0].end_time).toBe(new Date(end.value).toISOString());

      const later = new Date(new Date(end.value).getTime() + 3600 * 1000);
      const laterLocal = new Date(later.getTime() - later.getTimezoneOffset() * 60000)
        .toISOString()
        .slice(0, 16);
      fireEvent.change(end, { target: { value: laterLocal } });
      await act(() => vi.advanceTimersByTimeAsync(AVAILABILITY_SETTLE_MS - 1));
      await flush();
      expect(bodies).toHaveLength(1);
      await act(() => vi.advanceTimersByTimeAsync(1));
      await flush();
      expect(bodies).toHaveLength(2);
      expect(bodies[1].end_time).toBe(new Date(laterLocal).toISOString());
    } finally {
      vi.useRealTimers();
    }
  });

  it("a failed check is said and does not block Commit", async () => {
    server.use(
      http.post("/api/reservations/availability", () =>
        HttpResponse.json(
          { detail: "Could not verify device visibility; availability was not checked. Retry the request." },
          { status: 503 },
        ),
      ),
    );
    renderDialog();
    expect(
      await screen.findByText(/Could not check availability for this window\. Could not verify device visibility/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Commit" })).toBeEnabled();
  });

  describe("the generation's window (issue #1948)", () => {
    const WINDOW = { start_time: "2030-05-01T10:00:00Z", end_time: "2030-05-01T14:30:00Z" };
    const PLANNED = { ...PROPOSAL, window: WINDOW };
    const plannedStart = toLocalInputValue(new Date(WINDOW.start_time));
    const plannedEnd = toLocalInputValue(new Date(WINDOW.end_time));

    it("starts the times from the window the devices were chosen for", () => {
      renderDialog(PLANNED);
      expect((screen.getByLabelText("Start time") as HTMLInputElement).value).toBe(plannedStart);
      expect((screen.getByLabelText("End time") as HTMLInputElement).value).toBe(plannedEnd);
      expect(screen.queryByText(WINDOW_CHANGED_NOTE)).not.toBeInTheDocument();
    });

    it("says the devices were chosen for the earlier window while either time differs", () => {
      renderDialog(PLANNED);
      const start = screen.getByLabelText("Start time");
      const end = screen.getByLabelText("End time");
      fireEvent.change(end, { target: { value: "2030-05-02T14:30" } });
      expect(screen.getByText(WINDOW_CHANGED_NOTE)).toBeInTheDocument();
      expect(WINDOW_CHANGED_NOTE).toBe(
        "Devices were chosen for the earlier window; the new window is checked when you commit.",
      );
      fireEvent.change(end, { target: { value: plannedEnd } });
      expect(screen.queryByText(WINDOW_CHANGED_NOTE)).not.toBeInTheDocument();
      fireEvent.change(start, { target: { value: "2030-04-30T10:00" } });
      expect(screen.getByText(WINDOW_CHANGED_NOTE)).toBeInTheDocument();
    });

    it("commits the changed window as instants", async () => {
      let body: { start_time?: string; end_time?: string } = {};
      server.use(
        http.post("/api/ai/commit", async ({ request }) => {
          body = (await request.json()) as typeof body;
          return HttpResponse.json({ topology_id: "t", reservation_id: "r", config_results: [] });
        }),
      );
      const { onCommitted } = renderDialog(PLANNED);
      fireEvent.change(screen.getByLabelText("End time"), {
        target: { value: "2030-05-02T14:30" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Commit" }));
      await waitFor(() => expect(onCommitted).toHaveBeenCalled());
      expect(body.start_time).toBe(new Date(WINDOW.start_time).toISOString());
      expect(body.end_time).toBe(new Date("2030-05-02T14:30").toISOString());
    });

    it("a proposal with no window starts from the defaults and never shows the note", () => {
      renderDialog({ ...PROPOSAL, window: null });
      const end = screen.getByLabelText("End time") as HTMLInputElement;
      fireEvent.change(end, { target: { value: "2031-01-01T00:00" } });
      expect(screen.queryByText(WINDOW_CHANGED_NOTE)).not.toBeInTheDocument();
    });

    it("commits the proposal's own instants while the times are untouched", async () => {
      // Seconds the minute inputs cannot hold: the booking is still exactly the
      // window the devices were chosen for.
      const precise = { start_time: "2030-05-01T10:00:30Z", end_time: "2030-05-01T14:30:45Z" };
      const asked: Body[] = [];
      let body: { start_time?: string; end_time?: string } = {};
      server.use(
        http.post("/api/reservations/availability", async ({ request }) => {
          const b = (await request.json()) as Body;
          asked.push(b);
          return HttpResponse.json({ start_time: b.start_time, end_time: b.end_time, devices: [] });
        }),
        http.post("/api/ai/commit", async ({ request }) => {
          body = (await request.json()) as typeof body;
          return HttpResponse.json({ topology_id: "t", reservation_id: "r", config_results: [] });
        }),
      );
      const { onCommitted } = renderDialog({ ...PROPOSAL, window: precise });
      fireEvent.click(screen.getByRole("button", { name: "Commit" }));
      await waitFor(() => expect(onCommitted).toHaveBeenCalled());
      expect(body.start_time).toBe("2030-05-01T10:00:30.000Z");
      expect(body.end_time).toBe("2030-05-01T14:30:45.000Z");
      await waitFor(() => expect(asked.length).toBeGreaterThan(0));
      expect(asked[0].start_time).toBe("2030-05-01T10:00:30.000Z");
      expect(asked[0].end_time).toBe("2030-05-01T14:30:45.000Z");
    });
  });

  // Issue #1948: the form's state belongs to the proposal it shows and to one
  // opening of the dialog; none of it may outlive either.
  describe("state that belongs to one proposal and one opening (issue #1948)", () => {
    const W1 = { start_time: "2030-05-01T10:00:00Z", end_time: "2030-05-01T14:00:00Z" };
    const W2 = { start_time: "2030-06-02T08:00:00Z", end_time: "2030-06-02T12:00:00Z" };

    function harness() {
      const client = createQueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
      });
      const dialog = (open: boolean, proposal: AIGenerateResponse | null) => (
        <QueryClientProvider client={client}>
          <AICommitDialog open={open} proposal={proposal} onClose={vi.fn()} onCommitted={vi.fn()} />
        </QueryClientProvider>
      );
      return dialog;
    }
    const start = () => screen.getByLabelText("Start time") as HTMLInputElement;
    const end = () => screen.getByLabelText("End time") as HTMLInputElement;

    afterEach(() => {
      vi.useRealTimers();
    });

    it("a second proposal arriving while the first is pending shows its own window, untouched", () => {
      const dialog = harness();
      const first = { ...PROPOSAL, window: W1 };
      const second = { ...PROPOSAL, window: W2 };
      const { rerender } = render(dialog(false, first));
      rerender(dialog(false, second));
      rerender(dialog(true, second));
      expect(start().value).toBe(toLocalInputValue(new Date(W2.start_time)));
      expect(end().value).toBe(toLocalInputValue(new Date(W2.end_time)));
      expect(screen.queryByText(WINDOW_CHANGED_NOTE)).not.toBeInTheDocument();
    });

    it("a second proposal arriving while the dialog is open replaces the window and drops the note", () => {
      const dialog = harness();
      const first = { ...PROPOSAL, window: W1 };
      const { rerender } = render(dialog(true, first));
      fireEvent.change(end(), { target: { value: "2030-05-03T09:00" } });
      expect(screen.getByText(WINDOW_CHANGED_NOTE)).toBeInTheDocument();
      rerender(dialog(true, { ...PROPOSAL, window: W2 }));
      expect(start().value).toBe(toLocalInputValue(new Date(W2.start_time)));
      expect(end().value).toBe(toLocalInputValue(new Date(W2.end_time)));
      expect(screen.queryByText(WINDOW_CHANGED_NOTE)).not.toBeInTheDocument();
    });

    it("a window changed and then cancelled is the proposal's window again on the next opening", () => {
      const dialog = harness();
      const proposal = { ...PROPOSAL, window: W1 };
      const { rerender } = render(dialog(true, proposal));
      fireEvent.change(start(), { target: { value: "2030-04-30T10:00" } });
      fireEvent.change(screen.getByLabelText("Topology name"), { target: { value: "mine" } });
      fireEvent.change(screen.getByLabelText("Purpose"), { target: { value: "typed" } });
      expect(screen.getByText(WINDOW_CHANGED_NOTE)).toBeInTheDocument();
      rerender(dialog(false, proposal));
      rerender(dialog(true, proposal));
      expect(start().value).toBe(toLocalInputValue(new Date(W1.start_time)));
      expect(screen.queryByText(WINDOW_CHANGED_NOTE)).not.toBeInTheDocument();
      expect((screen.getByLabelText("Topology name") as HTMLInputElement).value).toMatch(/^AI: ha pair \(/);
      expect((screen.getByLabelText("Purpose") as HTMLInputElement).value).toBe("ha pair");
    });

    it("a proposal with no window counts its defaults from each opening, not the first", () => {
      vi.useFakeTimers({ toFake: ["Date"] });
      vi.setSystemTime(new Date(2026, 2, 10, 10, 0));
      const dialog = harness();
      const proposal = { ...PROPOSAL, window: null };
      const { rerender } = render(dialog(true, proposal));
      expect(start().value).toBe("2026-03-10T11:00");
      rerender(dialog(false, proposal));
      vi.setSystemTime(new Date(2026, 2, 10, 13, 30));
      rerender(dialog(true, proposal));
      expect(start().value).toBe("2026-03-10T14:30");
      expect(end().value).toBe("2026-03-10T18:30");
      expect((screen.getByLabelText("Topology name") as HTMLInputElement).value).toBe(
        "AI: ha pair (2026-03-10 13:30)",
      );
    });
  });
});
