import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect, vi, beforeAll, beforeEach, afterEach } from "vitest";

beforeAll(() => {
  // jsdom has no real dialog behavior. showModal/close must toggle the `open`
  // property, otherwise a closed <dialog>'s descendants stay out of the
  // accessibility tree and getByRole("button", ...) cannot find them.
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});

// Capture toast calls so we can assert validation and success/error feedback
// without rendering the real toaster.
const { toastSuccess, toastError } = vi.hoisted(() => ({
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: { success: toastSuccess, error: toastError },
}));

import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { server } from "../mocks/server";
import { CreateReservationModal } from "@/components/reservations/CreateReservationModal";
import { AVAILABILITY_TIMEOUT_MS } from "@/api/reservations";
import { AVAILABILITY_SETTLE_MS } from "@/hooks/useSettledAvailabilityRequest";
import { toastText } from "../toastText";

function renderWithProviders(node: ReactNode) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={client}>{node}</QueryClientProvider>);
}

const DEVICE_IDS = ["d-1", "d-2"];

const DYNAMIC_TEMPLATE = {
  id: "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
  name: "Ubuntu VM",
  template_type: "dynamic",
};

function mockPurposeCategories(categories: string[] = ["qa_regression", "training"]) {
  server.use(
    http.get("/api/reservations/purpose-categories", () =>
      HttpResponse.json({ categories }),
    ),
  );
}

function mockPurposeCategoriesError() {
  server.use(
    http.get("/api/reservations/purpose-categories", () =>
      HttpResponse.json({ detail: "unavailable" }, { status: 500 }),
    ),
  );
}

function mockDynamicTemplates(items: Array<Record<string, unknown>> = [DYNAMIC_TEMPLATE]) {
  server.use(
    http.get("/api/inventory/templates", () =>
      HttpResponse.json({ items, total: items.length, skip: 0, limit: 500 }),
    ),
  );
}

function fillTimes(start: string, end: string) {
  fireEvent.change(screen.getByLabelText("Start time"), { target: { value: start } });
  fireEvent.change(screen.getByLabelText("End time"), { target: { value: end } });
}

async function addDynamicEntry() {
  const addButton = screen.getByRole("button", { name: "Add dynamic instance" });
  // The button stays disabled until the dynamic-template fetch resolves.
  await waitFor(() => expect(addButton).toBeEnabled());
  fireEvent.click(addButton);
}

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  // Both lists answer unless a test says otherwise: one that fails says so in the dialog.
  mockPurposeCategories();
  mockDynamicTemplates([]);
});

describe("CreateReservationModal", () => {
  it("renders the title, selected device count, and form fields", () => {
    renderWithProviders(
      <CreateReservationModal open deviceIds={DEVICE_IDS} onClose={() => {}} />,
    );

    expect(screen.getByText("Create Reservation")).toBeInTheDocument();
    expect(screen.getByText("2 devices selected")).toBeInTheDocument();
    expect(screen.getByLabelText("Start time")).toBeInTheDocument();
    expect(screen.getByLabelText("End time")).toBeInTheDocument();
    expect(screen.getByLabelText("Purpose (optional)")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeInTheDocument();
  });

  it("singularizes the device count label for a single device", () => {
    renderWithProviders(
      <CreateReservationModal open deviceIds={["only-1"]} onClose={() => {}} />,
    );
    expect(screen.getByText("1 device selected")).toBeInTheDocument();
  });

  it("rejects an end time that is not after the start time", async () => {
    let posted = false;
    server.use(
      http.post("/api/reservations/", () => {
        posted = true;
        return HttpResponse.json({ id: "r-1" });
      }),
    );

    const onClose = vi.fn();
    renderWithProviders(
      <CreateReservationModal open deviceIds={DEVICE_IDS} onClose={onClose} />,
    );

    // End equal to start is invalid (must be strictly after).
    fillTimes("2026-06-01T10:00", "2026-06-01T10:00");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("End time must be after start time"),
    );
    expect(posted).toBe(false);
    expect(onClose).not.toHaveBeenCalled();
  });

  it("posts the reservation, toasts success, and closes on a valid submit", async () => {
    let body: Record<string, unknown> | null = null;
    server.use(
      http.post("/api/reservations/", async ({ request }) => {
        body = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ id: "r-1" });
      }),
    );

    const onClose = vi.fn();
    renderWithProviders(
      <CreateReservationModal
        open
        deviceIds={DEVICE_IDS}
        topologyId="topo-9"
        onClose={onClose}
      />,
    );

    fillTimes("2026-06-01T10:00", "2026-06-01T12:00");
    fireEvent.change(screen.getByLabelText("Purpose (optional)"), {
      target: { value: "fw upgrade" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation created"));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(body).toMatchObject({
      device_ids: DEVICE_IDS,
      topology_id: "topo-9",
      purpose: "fw upgrade",
    });
    const sent = body as Record<string, unknown> | null;
    expect(sent?.start_time).toEqual(expect.any(String));
    expect(sent?.end_time).toEqual(expect.any(String));
    // A device-only booking keeps the pre-dynamic wire shape: the key is
    // omitted entirely, not sent as an empty array.
    expect(sent).not.toHaveProperty("dynamic_requests");
  });

  it("surfaces the server error detail when creation fails", async () => {
    server.use(
      http.post("/api/reservations/", () =>
        HttpResponse.json({ detail: "device already reserved" }, { status: 409 }),
      ),
    );

    const onClose = vi.fn();
    renderWithProviders(
      <CreateReservationModal open deviceIds={DEVICE_IDS} onClose={onClose} />,
    );

    fillTimes("2026-06-01T10:00", "2026-06-01T12:00");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("device already reserved"),
    );
    expect(onClose).not.toHaveBeenCalled();
  });

  // ADR 0014 phase 2 addendum (issue #34): a structured 422
  // topology_routing_intent_invalid body feeds its invalid_routes into the
  // caller's page state instead of the generic detail toast, matched on the
  // `error` field alone (never message text).
  it("feeds invalid_routes to onRoutingIntentInvalid and shows the routing-refused toast for a structured 422", async () => {
    const invalidRoutes = [
      { node_id: "n1", device_id: "d-1", index: 0, reason: "l3_bad_destination", detail: null },
      { node_id: "n2", device_id: "d-2", index: null, reason: "l3_switch_unattached", detail: null },
    ];
    server.use(
      http.post("/api/reservations/", () =>
        HttpResponse.json(
          {
            detail: {
              error: "topology_routing_intent_invalid",
              invalid_routes: invalidRoutes,
              message: "routing intent has 2 problems",
            },
          },
          { status: 422 },
        ),
      ),
    );

    const onClose = vi.fn();
    const onRoutingIntentInvalid = vi.fn();
    renderWithProviders(
      <CreateReservationModal
        open
        deviceIds={DEVICE_IDS}
        onClose={onClose}
        onRoutingIntentInvalid={onRoutingIntentInvalid}
      />,
    );

    fillTimes("2026-06-01T10:00", "2026-06-01T12:00");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Reservation refused: routing intent has 2 problems"),
    );
    expect(onRoutingIntentInvalid).toHaveBeenCalledWith(invalidRoutes);
    expect(onClose).not.toHaveBeenCalled();
  });

  // Review fix F1/round-2 G1 (issue #34): cabling's run_full_topology_validation
  // puts the RAW, unfiltered invalid_routes (blocking and informational
  // l3_duplicate_route entries together) in the response body; the toast
  // count must filter to blocking entries only, like the other two
  // toast-count sites (TopologyEditorPage.tsx's plain-save and fork-save
  // toasts) do.
  it("counts only blocking entries: one blocking plus one duplicate toasts '1 problem'", async () => {
    const invalidRoutes = [
      { node_id: "n1", device_id: "d-1", index: 0, reason: "l3_bad_destination", detail: null },
      { node_id: "n1", device_id: "d-1", index: 1, reason: "l3_duplicate_route", detail: null },
    ];
    server.use(
      http.post("/api/reservations/", () =>
        HttpResponse.json(
          {
            detail: {
              error: "topology_routing_intent_invalid",
              invalid_routes: invalidRoutes,
              message: "routing intent has 1 problem",
            },
          },
          { status: 422 },
        ),
      ),
    );

    const onClose = vi.fn();
    renderWithProviders(
      <CreateReservationModal open deviceIds={DEVICE_IDS} onClose={onClose} />,
    );

    fillTimes("2026-06-01T10:00", "2026-06-01T12:00");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Reservation refused: routing intent has 1 problem"),
    );
  });

  it("does not treat an unrelated object-shaped 422 detail as a routing-intent refusal", async () => {
    server.use(
      http.post("/api/reservations/", () =>
        HttpResponse.json({ detail: { error: "topology_device_not_member", device_ids: ["d-9"] } }, { status: 422 }),
      ),
    );
    const onRoutingIntentInvalid = vi.fn();
    renderWithProviders(
      <CreateReservationModal
        open
        deviceIds={DEVICE_IDS}
        onClose={() => {}}
        onRoutingIntentInvalid={onRoutingIntentInvalid}
      />,
    );

    fillTimes("2026-06-01T10:00", "2026-06-01T12:00");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    // Review fix F8/round-2 G3 (issue #34): the toast argument itself must
    // be a STRING, never the raw object, which throws inside the Toaster.
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(toastError.mock.calls[0][0]).toEqual(expect.any(String));
    // The narrowing is on `error`, never message text: a different
    // structured `error` value must not be mistaken for the routing-intent
    // refusal shape.
    expect(onRoutingIntentInvalid).not.toHaveBeenCalled();
  });

  it("names the topology's device a refused booking leaves out, by the listing and then by the caller's lookup (issue #2242)", async () => {
    const listed = [...DEVICE_IDS, "d-8"].map((id) => ({
      id,
      name: `listed-${id}`,
      topology_type: "PHYSICAL",
      status: "AVAILABLE",
    }));
    server.use(
      http.get("/api/inventory/devices", () =>
        HttpResponse.json({ items: listed, total: listed.length, skip: 0, limit: 500 }),
      ),
      http.post("/api/reservations/", () =>
        HttpResponse.json(
          { detail: { error: "topology_device_not_member", device_ids: ["d-8", "d-9", "d-10"] } },
          { status: 422 },
        ),
      ),
    );
    renderWithProviders(
      <CreateReservationModal
        open
        deviceIds={DEVICE_IDS}
        onClose={() => {}}
        topologyDeviceName={(id) => ({ "d-8": "stored-8", "d-9": "stored-9" })[id]}
      />,
    );
    fillTimes("2026-06-01T10:00", "2026-06-01T12:00");
    // The refusal is written with the names held when it arrives: ask again until the
    // listing has.
    await waitFor(() => {
      const create = screen.queryByRole("button", { name: "Create" });
      if (create) fireEvent.click(create);
      expect(toastError).toHaveBeenLastCalledWith(
        "Reservation refused: the saved topology holds 3 devices this booking leaves out\n" +
          "\u2068listed-d-8\u2069\n\u2068stored-9\u2069\nUnknown device\n" +
          "Book them too, or take them off the topology and save it first.",
        { className: BREAK_ANYWHERE_CLASS },
      );
    });
  });

  it("invokes onClose when the Cancel button is clicked", () => {
    const onClose = vi.fn();
    renderWithProviders(
      <CreateReservationModal open deviceIds={DEVICE_IDS} onClose={onClose} />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("disables Create when there are no devices and no dynamic requests", async () => {
    mockDynamicTemplates();
    renderWithProviders(
      <CreateReservationModal open deviceIds={[]} onClose={() => {}} />,
    );

    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();

    // Adding a dynamic entry satisfies the device-or-dynamic predicate.
    await addDynamicEntry();
    expect(screen.getByRole("button", { name: "Create" })).toBeEnabled();

    // Removing it disables submit again.
    fireEvent.click(screen.getByRole("button", { name: "Remove dynamic request 1" }));
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
  });

  it("submits a dynamic-only booking with empty device_ids and expanded dynamic_requests", async () => {
    mockDynamicTemplates();
    let body: Record<string, unknown> | null = null;
    server.use(
      http.post("/api/reservations/", async ({ request }) => {
        body = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ id: "r-2" });
      }),
    );

    const onClose = vi.fn();
    renderWithProviders(
      <CreateReservationModal open deviceIds={[]} onClose={onClose} />,
    );

    await addDynamicEntry();
    fireEvent.change(screen.getByLabelText("Instance count 1"), { target: { value: "2" } });
    fillTimes("2026-06-01T10:00", "2026-06-01T12:00");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation created"));
    expect(onClose).toHaveBeenCalledTimes(1);
    // A count of 2 expands into two repeated {template_id} items; the backend
    // reads N repetitions as a request for N instances.
    expect(body).toMatchObject({
      device_ids: [],
      dynamic_requests: [
        { template_id: DYNAMIC_TEMPLATE.id },
        { template_id: DYNAMIC_TEMPLATE.id },
      ],
    });
  });

  it("submits a mixed booking with both device_ids and dynamic_requests", async () => {
    mockDynamicTemplates();
    let body: Record<string, unknown> | null = null;
    server.use(
      http.post("/api/reservations/", async ({ request }) => {
        body = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ id: "r-3" });
      }),
    );

    renderWithProviders(
      <CreateReservationModal open deviceIds={DEVICE_IDS} onClose={() => {}} />,
    );

    await addDynamicEntry();
    fillTimes("2026-06-01T10:00", "2026-06-01T12:00");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation created"));
    expect(body).toMatchObject({
      device_ids: DEVICE_IDS,
      dynamic_requests: [{ template_id: DYNAMIC_TEMPLATE.id }],
    });
  });

  it("clamps the instance count to the 1..50 backend bounds", async () => {
    mockDynamicTemplates();
    renderWithProviders(
      <CreateReservationModal open deviceIds={[]} onClose={() => {}} />,
    );

    await addDynamicEntry();
    const count = screen.getByLabelText("Instance count 1");

    fireEvent.change(count, { target: { value: "999" } });
    expect(count).toHaveValue(50);

    fireEvent.change(count, { target: { value: "0" } });
    expect(count).toHaveValue(1);
  });

  it("disables Create and warns when the total dynamic requests exceed 50", async () => {
    mockDynamicTemplates();
    renderWithProviders(
      <CreateReservationModal open deviceIds={[]} onClose={() => {}} />,
    );

    // Two entries of 50 and 1: each is within the per-entry clamp, but the
    // total of 51 exceeds the backend's dynamic_requests max_length of 50.
    await addDynamicEntry();
    fireEvent.change(screen.getByLabelText("Instance count 1"), { target: { value: "50" } });
    await addDynamicEntry();

    expect(screen.getByRole("alert")).toHaveTextContent(
      "A reservation can include at most 50 dynamic instances",
    );
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();

    // Dropping back under the cap clears the warning and re-enables submit.
    fireEvent.change(screen.getByLabelText("Instance count 1"), { target: { value: "49" } });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeEnabled();
  });

  it("prefills dynamic entries from initialDynamicEntries and expands them on submit", async () => {
    mockDynamicTemplates();
    let body: Record<string, unknown> | null = null;
    server.use(
      http.post("/api/reservations/", async ({ request }) => {
        body = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ id: "r-4" });
      }),
    );

    renderWithProviders(
      <CreateReservationModal
        open
        deviceIds={["d-1"]}
        initialDynamicEntries={[{ templateId: DYNAMIC_TEMPLATE.id, count: 2 }]}
        onClose={() => {}}
      />,
    );

    // The prefill renders as a normal editable entry with its count.
    expect(screen.getByLabelText("Instance count 1")).toHaveValue(2);

    fillTimes("2026-06-01T10:00", "2026-06-01T12:00");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation created"));
    expect(body).toMatchObject({
      device_ids: ["d-1"],
      dynamic_requests: [
        { template_id: DYNAMIC_TEMPLATE.id },
        { template_id: DYNAMIC_TEMPLATE.id },
      ],
    });
  });

  it("clamps an out-of-bounds prefilled count", () => {
    mockDynamicTemplates();
    renderWithProviders(
      <CreateReservationModal
        open
        deviceIds={[]}
        initialDynamicEntries={[{ templateId: DYNAMIC_TEMPLATE.id, count: 0 }]}
        onClose={() => {}}
      />,
    );

    expect(screen.getByLabelText("Instance count 1")).toHaveValue(1);
  });

  it("disables the add button and shows a hint when no dynamic templates exist", async () => {
    mockDynamicTemplates([]);
    renderWithProviders(
      <CreateReservationModal open deviceIds={DEVICE_IDS} onClose={() => {}} />,
    );

    await waitFor(() =>
      expect(screen.getByText("No dynamic templates available")).toBeInTheDocument(),
    );
    expect(screen.getByRole("button", { name: "Add dynamic instance" })).toBeDisabled();
  });
});

// Lab purpose classification (issue #646 phase 1).
describe("CreateReservationModal window prefill and created hand-off (newcomer first booking)", () => {
  // Local wall-clock 10:00 on 2026-06-01: the default window is 11:00 to 15:00.
  const NOW = new Date(2026, 5, 1, 10, 0, 0);

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(NOW);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("starts with the AI dialogs' default window, one to five hours from now, when asked to prefill", () => {
    renderWithProviders(
      <CreateReservationModal open prefillWindow deviceIds={DEVICE_IDS} onClose={() => {}} />,
    );
    expect(screen.getByLabelText("Start time")).toHaveValue("2026-06-01T11:00");
    expect(screen.getByLabelText("End time")).toHaveValue("2026-06-01T15:00");
  });

  it("starts empty without prefillWindow, as the Reservations page opens it", () => {
    renderWithProviders(<CreateReservationModal open deviceIds={DEVICE_IDS} onClose={() => {}} />);
    expect(screen.getByLabelText("Start time")).toHaveValue("");
    expect(screen.getByLabelText("End time")).toHaveValue("");
  });

  it("never overwrites a time the user entered, on a later render or a later clock", () => {
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = render(
      <QueryClientProvider client={client}>
        <CreateReservationModal open prefillWindow deviceIds={DEVICE_IDS} onClose={() => {}} />
      </QueryClientProvider>,
    );
    fillTimes("2026-06-03T09:30", "2026-06-03T10:30");
    vi.setSystemTime(new Date(2026, 5, 2, 8, 0, 0));
    view.rerender(
      <QueryClientProvider client={client}>
        <CreateReservationModal open prefillWindow deviceIds={["d-1"]} onClose={() => {}} />
      </QueryClientProvider>,
    );
    expect(screen.getByLabelText("Start time")).toHaveValue("2026-06-03T09:30");
    expect(screen.getByLabelText("End time")).toHaveValue("2026-06-03T10:30");
  });

  it("books the prefilled window with no typing and hands the created reservation to onCreated instead of the plain toast", async () => {
    let body: Record<string, unknown> | null = null;
    const created = { id: "r-new", device_ids: DEVICE_IDS, status: "PENDING" };
    server.use(
      http.post("/api/reservations/", async ({ request }) => {
        body = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(created);
      }),
    );
    const onCreated = vi.fn();
    const onClose = vi.fn();
    renderWithProviders(
      <CreateReservationModal
        open
        prefillWindow
        deviceIds={DEVICE_IDS}
        onCreated={onCreated}
        onClose={onClose}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(created));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(body).toMatchObject({
      start_time: new Date(2026, 5, 1, 11, 0).toISOString(),
      end_time: new Date(2026, 5, 1, 15, 0).toISOString(),
    });
  });
});

describe("CreateReservationModal purpose category", () => {
  it("renders labels for the fetched categories, humanizing an unrecognized one", async () => {
    mockPurposeCategories(["qa_regression", "network_debug"]);
    renderWithProviders(
      <CreateReservationModal open deviceIds={DEVICE_IDS} onClose={() => {}} />,
    );

    const select = screen.getByLabelText("Purpose category (optional)");
    expect(within(select).getByText("Unclassified")).toBeInTheDocument();
    await waitFor(() =>
      expect(within(select).getByText("QA and regression")).toBeInTheDocument(),
    );
    // "network_debug" is not one of the seven shipped defaults; it is
    // humanized client-side from its snake_case value instead of hardcoded.
    expect(within(select).getByText("Network Debug")).toBeInTheDocument();
  });

  it("defaults to Unclassified and sends purpose_category: null", async () => {
    mockPurposeCategories();
    let body: Record<string, unknown> | null = null;
    server.use(
      http.post("/api/reservations/", async ({ request }) => {
        body = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ id: "r-1" });
      }),
    );

    renderWithProviders(
      <CreateReservationModal open deviceIds={DEVICE_IDS} onClose={() => {}} />,
    );
    fillTimes("2026-06-01T10:00", "2026-06-01T12:00");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation created"));
    expect(body).toMatchObject({ purpose_category: null });
  });

  it("sends the chosen category when one is picked", async () => {
    mockPurposeCategories(["qa_regression", "training"]);
    let body: Record<string, unknown> | null = null;
    server.use(
      http.post("/api/reservations/", async ({ request }) => {
        body = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ id: "r-1" });
      }),
    );

    renderWithProviders(
      <CreateReservationModal open deviceIds={DEVICE_IDS} onClose={() => {}} />,
    );
    const select = screen.getByLabelText("Purpose category (optional)");
    await waitFor(() => expect(within(select).getByText("Training")).toBeInTheDocument());
    fireEvent.change(select, { target: { value: "training" } });
    fillTimes("2026-06-01T10:00", "2026-06-01T12:00");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation created"));
    expect(body).toMatchObject({ purpose_category: "training" });
  });

  it("stays submittable, with Unclassified disabled, while the category fetch is loading", async () => {
    // A handler that never resolves keeps the query in its loading state for
    // the assertions below.
    server.use(
      http.get("/api/reservations/purpose-categories", () => new Promise(() => {})),
    );
    renderWithProviders(
      <CreateReservationModal open deviceIds={DEVICE_IDS} onClose={() => {}} />,
    );

    const select = screen.getByLabelText("Purpose category (optional)");
    expect(select).toBeDisabled();
    expect(within(select).getByText("Unclassified")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeEnabled();
  });

  it("stays submittable, with Unclassified disabled, when the category fetch fails", async () => {
    mockPurposeCategoriesError();
    renderWithProviders(
      <CreateReservationModal open deviceIds={DEVICE_IDS} onClose={() => {}} />,
    );

    const select = screen.getByLabelText("Purpose category (optional)");
    await waitFor(() => expect(select).toBeDisabled());
    expect(within(select).getByText("Unclassified")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeEnabled();
  });
});

// Issue #1939: once both times make a window, the dialog asks whether the
// selected devices are booked in it and lists each busy one with when it is
// free again; a failed check never blocks Create; a create still refused for
// the window lists the refused devices. Expectations use the same
// toLocaleString and new Date(local) the dialog uses, so any TZ passes.
describe("CreateReservationModal availability (issue #1939)", () => {
  const D1 = "11111111-0000-4000-8000-000000000001";
  const D2 = "11111111-0000-4000-8000-000000000002";
  const FREE_AT = "2030-03-01T15:00:00Z";
  const FREE_FROM = `free from ${new Date(FREE_AT).toLocaleString()}`;

  function names() {
    return http.get("/api/inventory/devices", () =>
      HttpResponse.json({
        items: [
          { id: D1, name: "router-alpha" },
          { id: D2, name: "switch-beta" },
        ],
        total: 2,
        skip: 0,
        limit: 500,
      }),
    );
  }

  type Body = { device_ids: string[]; start_time: string; end_time: string };

  // `holders` answers as the route answers an admin: each run names the
  // reservations that hold it. The dialog must show none of them.
  function answerBody(body: Body, busy: Record<string, boolean>, holders = false) {
    const run = holders
      ? { start_time: "2030-03-01T09:00:00Z", end_time: FREE_AT, reservation_ids: ["r-held-by-someone"] }
      : { start_time: "2030-03-01T09:00:00Z", end_time: FREE_AT };
    return {
      start_time: body.start_time,
      end_time: body.end_time,
      devices: body.device_ids.map((id) => ({
        device_id: id,
        exclusive: true,
        free: !(id in busy),
        free_at: id in busy ? FREE_AT : null,
        free_at_is_lower_bound: busy[id] ?? false,
        busy: id in busy ? [run] : [],
      })),
    };
  }

  function availability(busy: Record<string, boolean>, bodies: Body[] = [], holders = false) {
    return http.post("/api/reservations/availability", async ({ request }) => {
      const body = (await request.json()) as Body;
      bodies.push(body);
      return HttpResponse.json(answerBody(body, busy, holders));
    });
  }

  it("asks nothing until both times make a window, then asks for the selected devices over it", async () => {
    const bodies: Body[] = [];
    server.use(names(), availability({}, bodies));
    renderWithProviders(<CreateReservationModal open deviceIds={[D1, D2]} onClose={() => {}} />);
    fireEvent.change(screen.getByLabelText("Start time"), { target: { value: "2030-03-01T10:00" } });
    fireEvent.change(screen.getByLabelText("End time"), { target: { value: "2030-03-01T09:00" } });
    await new Promise((resolve) => setTimeout(resolve, 30));
    expect(bodies).toHaveLength(0);
    fireEvent.change(screen.getByLabelText("End time"), { target: { value: "2030-03-01T12:00" } });
    expect(await screen.findByText("None of the 2 devices is booked in this window.")).toBeInTheDocument();
    expect(bodies.at(-1)).toEqual({
      device_ids: [D1, D2],
      start_time: new Date("2030-03-01T10:00").toISOString(),
      end_time: new Date("2030-03-01T12:00").toISOString(),
    });
  });

  it("asks nothing for a dialog with no device (dynamic instances only)", async () => {
    const bodies: Body[] = [];
    server.use(availability({}, bodies));
    renderWithProviders(<CreateReservationModal open deviceIds={[]} onClose={() => {}} />);
    fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
    await new Promise((resolve) => setTimeout(resolve, 30));
    expect(bodies).toHaveLength(0);
  });

  it("lists each busy device by name with when it is free, never who holds it", async () => {
    // D3 is free and is not listed.
    const D3 = "11111111-0000-4000-8000-000000000003";
    server.use(names(), availability({ [D2]: false, [D1]: true }, [], true));
    renderWithProviders(<CreateReservationModal open deviceIds={[D1, D3, D2]} onClose={() => {}} />);
    fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
    const list = await screen.findByRole("list", { name: "Busy in this window" });
    await waitFor(() =>
      expect(within(list).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
        `router-alphaBusy${FREE_FROM} at the earliest`,
        `switch-betaBusy${FREE_FROM}`,
      ]),
    );
    expect(screen.getByText("Busy in this window (2)")).toBeInTheDocument();
    // The markup, attributes included, not only the visible text.
    expect(document.body.textContent).not.toContain("r-held-by-someone");
    expect(document.body.innerHTML).not.toContain("r-held-by-someone");
  });

  // A screen reader hears the answer whichever it is: the busy list takes the
  // checking line's place inside the same polite status region.
  it("puts the busy list in the status region that said it was checking", async () => {
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      names(),
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as Body;
        await held;
        return HttpResponse.json(answerBody(body, { [D2]: false }));
      }),
    );
    renderWithProviders(<CreateReservationModal open deviceIds={[D1, D2]} onClose={() => {}} />);
    fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
    const region = (await screen.findByText("Checking availability...")).closest('[role="status"]');
    expect(region).not.toBeNull();
    release();
    const list = await screen.findByRole("list", { name: "Busy in this window" });
    expect(region!.isConnected).toBe(true);
    expect(region).toContainElement(list);
    expect(region).not.toHaveTextContent("Checking availability...");
  });

  it("shows no busy list from the previous window while the next window is checked", async () => {
    let calls = 0;
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      names(),
      http.post("/api/reservations/availability", async ({ request }) => {
        calls += 1;
        const body = (await request.json()) as Body;
        if (calls > 1) await held;
        return HttpResponse.json(answerBody(body, { [D2]: false }));
      }),
    );
    renderWithProviders(<CreateReservationModal open deviceIds={[D1, D2]} onClose={() => {}} />);
    fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
    await screen.findByRole("list", { name: "Busy in this window" });
    fireEvent.change(screen.getByLabelText("End time"), { target: { value: "2030-03-01T13:00" } });
    await waitFor(() => expect(calls).toBe(2));
    expect(await screen.findByText("Checking availability...")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Busy in this window" })).not.toBeInTheDocument();
    expect(screen.queryByText("Busy")).not.toBeInTheDocument();
    release();
    expect(await screen.findByRole("list", { name: "Busy in this window" })).toBeInTheDocument();
  });

  it("an answer that leaves a selected device out is a failed check, never not booked", async () => {
    server.use(
      names(),
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as Body;
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: [
            { device_id: D1, exclusive: true, free: true, free_at: null, free_at_is_lower_bound: false, busy: [] },
          ],
        });
      }),
    );
    renderWithProviders(<CreateReservationModal open deviceIds={[D1, D2]} onClose={() => {}} />);
    fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
    expect(
      await screen.findByText(
        "Could not check availability for this window. The server's answer could not be read. You can still save; the server checks the devices when you do.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/is not booked in this window|is booked in this window\./)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry checking availability" })).toBeInTheDocument();
  });

  it("a failed check says so and Create still posts", async () => {
    let posted = false;
    server.use(
      names(),
      http.post("/api/reservations/availability", () =>
        HttpResponse.json(
          { detail: "You do not have access to one or more requested devices" },
          { status: 403 },
        ),
      ),
      http.post("/api/reservations/", () => {
        posted = true;
        return HttpResponse.json({ id: "r-1" });
      }),
    );
    const onClose = vi.fn();
    renderWithProviders(<CreateReservationModal open deviceIds={[D1]} onClose={onClose} />);
    fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
    expect(
      await screen.findByText(
        "Could not check availability for this window. You do not have access to one or more requested devices You can still save; the server checks the devices when you do.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(posted).toBe(true);
  });

  it("a create refused for the window lists the refused devices in the dialog", async () => {
    const sentence = `Time conflict: devices ['${D2}', '${D1}'] already reserved in the requested window`;
    server.use(
      names(),
      availability({}),
      http.post("/api/reservations/", () =>
        HttpResponse.json(
          {
            detail: sentence,
            conflicts: [
              {
                device_id: D2,
                free_at: FREE_AT,
                free_at_is_lower_bound: false,
                busy: [{ start_time: "2030-03-01T09:00:00Z", end_time: FREE_AT }],
              },
              {
                device_id: D1,
                free_at: FREE_AT,
                free_at_is_lower_bound: true,
                busy: [{ start_time: "2030-03-01T09:00:00Z", end_time: FREE_AT }],
              },
            ],
          },
          { status: 409 },
        ),
      ),
    );
    const onClose = vi.fn();
    renderWithProviders(<CreateReservationModal open deviceIds={[D1, D2]} onClose={onClose} />);
    fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
    await screen.findByText("None of the 2 devices is booked in this window.");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    const alert = await screen.findByRole("alert");
    const list = within(alert).getByRole("list", { name: "Not created: booked in this window" });
    // In the server's order; the lower bound is said as "at the earliest".
    expect(within(list).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      `switch-betaBusy${FREE_FROM}`,
      `router-alphaBusy${FREE_FROM} at the earliest`,
    ]);
    expect(toastError).toHaveBeenCalledWith("Reservation refused: 2 devices are booked in this window");
    expect(onClose).not.toHaveBeenCalled();
    // The preflight line gives way to the refusal until the window changes.
    expect(screen.queryByText("None of the 2 devices is booked in this window.")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("End time"), { target: { value: "2030-03-01T13:00" } });
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
  });

  it("lists a refused device whose entry has no times as busy, with no free time", async () => {
    server.use(
      names(),
      availability({}),
      http.post("/api/reservations/", () =>
        HttpResponse.json(
          { detail: "Time conflict", conflicts: [{ device_id: D2 }] },
          { status: 409 },
        ),
      ),
    );
    renderWithProviders(<CreateReservationModal open deviceIds={[D1, D2]} onClose={() => {}} />);
    fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
    await screen.findByText("None of the 2 devices is booked in this window.");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));
    const rows = within(await screen.findByRole("alert")).getAllByRole("listitem");
    expect(rows.map((li) => li.textContent)).toEqual(["switch-betaBusy"]);
  });

  // Issue #2140: a device the names read does not hold is named in words in
  // both busy lists, the window check's and a refused create's, never by its id.
  it("names a busy device the names read lacks Unknown device, never by its id", async () => {
    server.use(
      http.get("/api/inventory/devices", () =>
        HttpResponse.json({ items: [{ id: D1, name: "router-alpha" }], total: 1, skip: 0, limit: 500 }),
      ),
      availability({ [D2]: false }),
      http.post("/api/reservations/", () =>
        HttpResponse.json(
          {
            detail: `Time conflict: devices ['${D2}'] already reserved in the requested window`,
            conflicts: [
              {
                device_id: D2,
                free_at: FREE_AT,
                free_at_is_lower_bound: false,
                busy: [{ start_time: "2030-03-01T09:00:00Z", end_time: FREE_AT }],
              },
            ],
          },
          { status: 409 },
        ),
      ),
    );
    renderWithProviders(<CreateReservationModal open deviceIds={[D1, D2]} onClose={() => {}} />);
    fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
    const busy = await screen.findByRole("list", { name: "Busy in this window" });
    await waitFor(() =>
      expect(within(busy).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
        `Unknown deviceBusy${FREE_FROM}`,
      ]),
    );
    expect(document.body.textContent).not.toContain(D2.slice(0, 8));

    fireEvent.click(screen.getByRole("button", { name: "Create" }));
    const alert = await screen.findByRole("alert");
    const refusedList = within(alert).getByRole("list", { name: "Not created: booked in this window" });
    expect(within(refusedList).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      `Unknown deviceBusy${FREE_FROM}`,
    ]);
    expect(document.body.textContent).not.toContain(D2.slice(0, 8));
  });

  it("names a busy granted switch the listing lacks through the batch read (issue #2141)", async () => {
    const batchBodies: string[][] = [];
    server.use(
      http.get("/api/inventory/devices", () =>
        HttpResponse.json({ items: [{ id: D1, name: "router-alpha" }], total: 1, skip: 0, limit: 500 }),
      ),
      http.post("/api/inventory/devices/batch", async ({ request }) => {
        const { device_ids } = (await request.json()) as { device_ids: string[] };
        batchBodies.push([...device_ids].sort());
        const named: Record<string, string> = { [D2]: "core-sw-2" };
        return HttpResponse.json({
          items: device_ids
            .filter((id) => id in named)
            .map((id) => ({ id, name: named[id], template_name: "t" })),
        });
      }),
      availability({ [D2]: false }),
    );
    renderWithProviders(<CreateReservationModal open deviceIds={[D1, D2]} onClose={() => {}} />);
    fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
    const busy = await screen.findByRole("list", { name: "Busy in this window" });
    await waitFor(() =>
      expect(within(busy).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
        `core-sw-2Busy${FREE_FROM}`,
      ]),
    );
    expect(batchBodies).toEqual([[D2]]);
  });

  // Issue #1971: a check that never answers fails at the client bound like any
  // other failed check, with Retry, instead of checking for as long as the
  // dialog stays open. Only setTimeout and clearTimeout are faked, and the
  // clock moves only when the test moves it. `until` moves it by `step`
  // milliseconds a turn: 0 while the bound is being counted, 1 once it has
  // passed, since a zero-delay timer set while timers run (the query's
  // notification of its observers) is due one millisecond later under fake
  // timers.
  it("a check that never answers says it is checking until the bound, then that it failed, and Retry asks again", async () => {
    const realSetTimeout = globalThis.setTimeout;
    const until = async (done: () => boolean, step: number) => {
      for (let i = 0; i < 200 && !done(); i++) {
        await act(() => vi.advanceTimersByTimeAsync(step));
        await act(() => new Promise((resolve) => realSetTimeout(resolve, 0)));
      }
      expect(done()).toBe(true);
    };
    const failure =
      "Could not check availability for this window. The server did not answer. You can still save; the server checks the devices when you do.";
    let calls = 0;
    let answerNext = false;
    server.use(
      names(),
      http.post("/api/reservations/availability", async ({ request }) => {
        calls += 1;
        const body = (await request.json()) as Body;
        if (!answerNext) return new Promise<never>(() => {});
        return HttpResponse.json(answerBody(body, {}));
      }),
    );
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      renderWithProviders(<CreateReservationModal open deviceIds={[D1, D2]} onClose={() => {}} />);
      fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
      // The typed window is asked about once it has settled (issue #1968).
      await act(() => vi.advanceTimersByTimeAsync(AVAILABILITY_SETTLE_MS));
      await until(() => calls === 1, 0);
      await act(() => vi.advanceTimersByTimeAsync(AVAILABILITY_TIMEOUT_MS - 1));
      await act(() => new Promise((resolve) => realSetTimeout(resolve, 0)));
      expect(screen.getByText("Checking availability...")).toBeInTheDocument();
      expect(screen.queryByText(failure)).not.toBeInTheDocument();

      await act(() => vi.advanceTimersByTimeAsync(1));
      await until(() => screen.queryByText(failure) !== null, 1);
      expect(screen.queryByText("Checking availability...")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Create" })).toBeEnabled();

      answerNext = true;
      fireEvent.click(screen.getByRole("button", { name: "Retry checking availability" }));
      await until(() => screen.queryByText("None of the 2 devices is booked in this window.") !== null, 1);
      expect(calls).toBe(2);
      expect(screen.queryByText(failure)).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  // Issue #1968: a datetime-local input reports a value as each segment
  // changes, so a start year typed digit by digit passes through the years 2,
  // 20, and 202. The route refuses those windows as longer than the cap (the
  // stand-in below answers 422 for any start before the year 2000), and the
  // dialog asks only once the typed window has settled, so it never asks
  // about them and never shows a failed check while the year is typed.
  it("typing a start year digit by digit within the pause asks once, for the year typed, and shows no failed check", async () => {
    const realSetTimeout = globalThis.setTimeout;
    const flush = async () => {
      for (let i = 0; i < 20; i++) {
        await act(() => vi.advanceTimersByTimeAsync(0));
        await act(() => new Promise((resolve) => realSetTimeout(resolve, 0)));
      }
    };
    const bodies: Body[] = [];
    server.use(
      names(),
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as Body;
        bodies.push(body);
        if (new Date(body.start_time).getUTCFullYear() < 2000) {
          return HttpResponse.json(
            { detail: [{ type: "value_error", loc: ["body"], msg: "reservation duration exceeds the maximum of 2592000s" }] },
            { status: 422 },
          );
        }
        return HttpResponse.json(answerBody(body, {}));
      }),
    );
    const start = (year: string) => `${year}-03-01T11:00`;
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      renderWithProviders(<CreateReservationModal open deviceIds={[D1, D2]} onClose={() => {}} />);
      fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
      await act(() => vi.advanceTimersByTimeAsync(AVAILABILITY_SETTLE_MS));
      await flush();
      await act(() => vi.advanceTimersByTimeAsync(1));
      await flush();
      expect(bodies).toHaveLength(1);
      expect(screen.getByText("None of the 2 devices is booked in this window.")).toBeInTheDocument();

      // Each digit lands within the pause of the one before.
      for (const year of ["0002", "0020", "0203", "2030"]) {
        fireEvent.change(screen.getByLabelText("Start time"), { target: { value: start(year) } });
        await act(() => vi.advanceTimersByTimeAsync(AVAILABILITY_SETTLE_MS - 1));
        await flush();
        expect(bodies).toHaveLength(1);
        expect(screen.queryByText(/Could not check availability/)).not.toBeInTheDocument();
        // The previous window's answer is not shown for the new one.
        expect(screen.getByText("Checking availability...")).toBeInTheDocument();
      }
      await act(() => vi.advanceTimersByTimeAsync(1));
      await flush();
      await act(() => vi.advanceTimersByTimeAsync(1));
      await flush();
      expect(bodies.map((b) => b.start_time)).toEqual([
        new Date("2030-03-01T10:00").toISOString(),
        new Date(start("2030")).toISOString(),
      ]);
      expect(screen.getByText("None of the 2 devices is booked in this window.")).toBeInTheDocument();
      expect(screen.queryByText(/Could not check availability/)).not.toBeInTheDocument();

      // A change after the pause is a second question of its own.
      fireEvent.change(screen.getByLabelText("End time"), { target: { value: "2030-03-01T13:00" } });
      await act(() => vi.advanceTimersByTimeAsync(AVAILABILITY_SETTLE_MS));
      await flush();
      expect(bodies).toHaveLength(3);
      expect(bodies[2].end_time).toBe(new Date("2030-03-01T13:00").toISOString());
    } finally {
      vi.useRealTimers();
    }
  });

  it("hides a failed check of the previous window while the next window settles", async () => {
    const realSetTimeout = globalThis.setTimeout;
    const flush = async () => {
      for (let i = 0; i < 20; i++) {
        await act(() => vi.advanceTimersByTimeAsync(1));
        await act(() => new Promise((resolve) => realSetTimeout(resolve, 0)));
      }
    };
    server.use(
      names(),
      http.post("/api/reservations/availability", () =>
        HttpResponse.json(
          { detail: "Could not verify device visibility; availability was not checked. Retry the request." },
          { status: 503 },
        ),
      ),
    );
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      renderWithProviders(<CreateReservationModal open deviceIds={[D1]} onClose={() => {}} />);
      fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
      await act(() => vi.advanceTimersByTimeAsync(AVAILABILITY_SETTLE_MS));
      await flush();
      expect(screen.getByText(/Could not check availability for this window/)).toBeInTheDocument();
      fireEvent.change(screen.getByLabelText("End time"), { target: { value: "2030-03-01T13:00" } });
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(screen.queryByText(/Could not check availability for this window/)).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Retry checking availability" })).not.toBeInTheDocument();
      expect(screen.getByText("Checking availability...")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("a dialog reopened with a complete window shows its check without the pause", async () => {
    const realSetTimeout = globalThis.setTimeout;
    const flush = async () => {
      for (let i = 0; i < 20; i++) {
        await act(() => vi.advanceTimersByTimeAsync(0));
        await act(() => new Promise((resolve) => realSetTimeout(resolve, 0)));
      }
    };
    server.use(names(), availability({}));
    const client = createQueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const modal = (open: boolean) => (
      <QueryClientProvider client={client}>
        <CreateReservationModal open={open} deviceIds={[D1, D2]} onClose={() => {}} />
      </QueryClientProvider>
    );
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      const { rerender } = render(modal(true));
      fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
      await act(() => vi.advanceTimersByTimeAsync(AVAILABILITY_SETTLE_MS));
      await flush();
      await act(() => vi.advanceTimersByTimeAsync(1));
      await flush();
      expect(screen.getByText("None of the 2 devices is booked in this window.")).toBeInTheDocument();
      rerender(modal(false));
      await act(() => vi.advanceTimersByTimeAsync(AVAILABILITY_SETTLE_MS));
      rerender(modal(true));
      await flush();
      expect(screen.getByText("None of the 2 devices is booked in this window.")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("a window typed after a refused create waits for the pause like any other change", async () => {
    const sentence = `Time conflict: devices ['${D1}'] already reserved in the requested window`;
    const bodies: Body[] = [];
    server.use(
      names(),
      availability({}, bodies),
      http.post("/api/reservations/", () => HttpResponse.json({ detail: sentence, conflicts: [
        { device_id: D1, free_at: FREE_AT, free_at_is_lower_bound: false, busy: [{ start_time: "2030-03-01T09:00:00Z", end_time: FREE_AT }] },
      ] }, { status: 409 })),
    );
    renderWithProviders(<CreateReservationModal open deviceIds={[D1, D2]} onClose={() => {}} />);
    fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
    await screen.findByText("None of the 2 devices is booked in this window.");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));
    await screen.findByRole("alert");
    const asked = bodies.length;
    const realSetTimeout = globalThis.setTimeout;
    const flush = async () => {
      for (let i = 0; i < 20; i++) {
        await act(() => vi.advanceTimersByTimeAsync(0));
        await act(() => new Promise((resolve) => realSetTimeout(resolve, 0)));
      }
    };
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      fireEvent.change(screen.getByLabelText("Start time"), { target: { value: "0002-03-01T10:00" } });
      await flush();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(screen.getByText("Checking availability...")).toBeInTheDocument();
      expect(bodies).toHaveLength(asked);
      fireEvent.change(screen.getByLabelText("Start time"), { target: { value: "2030-03-01T11:00" } });
      await act(() => vi.advanceTimersByTimeAsync(AVAILABILITY_SETTLE_MS));
      await flush();
      await act(() => vi.advanceTimersByTimeAsync(1));
      await flush();
      expect(screen.getByText("None of the 2 devices is booked in this window.")).toBeInTheDocument();
      expect(bodies.slice(asked).map((b) => b.start_time)).toEqual([new Date("2030-03-01T11:00").toISOString()]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("names a device the server did not find, not by the id in its sentence (issue #2152)", async () => {
    server.use(
      names(),
      availability({}),
      http.post("/api/reservations/", () =>
        HttpResponse.json(
          { detail: `Device ${D2} not found in inventory`, missing_device_ids: [D2] },
          { status: 422 },
        ),
      ),
    );
    renderWithProviders(<CreateReservationModal open deviceIds={[D1, D2]} onClose={() => {}} />);
    fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
    // The names may still be out at the first press; the last toast has them.
    await waitFor(() => {
      fireEvent.click(screen.getByRole("button", { name: "Create" }));
      expect(toastError).toHaveBeenLastCalledWith(
        "Reservation refused: 1 device was not found. It was deleted, or you cannot see it.\n\u2068switch-beta\u2069",
        { className: BREAK_ANYWHERE_CLASS },
      );
    });
    for (const [text] of toastError.mock.calls) expect(text).not.toContain(D2);
  });

  it("names a dynamic template the server did not find, from the list it was picked in (issue #2152)", async () => {
    mockDynamicTemplates();
    server.use(
      http.post("/api/reservations/", () =>
        HttpResponse.json(
          {
            detail: `Template ${DYNAMIC_TEMPLATE.id} not found in inventory`,
            missing_template_ids: [DYNAMIC_TEMPLATE.id],
          },
          { status: 422 },
        ),
      ),
    );
    renderWithProviders(<CreateReservationModal open deviceIds={[]} onClose={() => {}} />);
    await addDynamicEntry();
    fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        `Reservation refused: 1 template was not found. It was deleted, or you cannot see it.\n\u2068${DYNAMIC_TEMPLATE.name}\u2069`,
        { className: BREAK_ANYWHERE_CLASS },
      ),
    );
  });

  it("an older server's plain 409 keeps the sentence toast and lists nothing", async () => {
    const sentence = `Time conflict: devices ['${D2}'] already reserved in the requested window`;
    server.use(
      names(),
      availability({}),
      http.post("/api/reservations/", () => HttpResponse.json({ detail: sentence }, { status: 409 })),
    );
    renderWithProviders(<CreateReservationModal open deviceIds={[D1, D2]} onClose={() => {}} />);
    fillTimes("2030-03-01T10:00", "2030-03-01T12:00");
    fireEvent.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(sentence));
    expect(screen.queryByRole("list", { name: "Not created: booked in this window" })).not.toBeInTheDocument();
  });
});

describe("CreateReservationModal beforeCreate: the caller's check before a booking is sent (issue #2343)", () => {
  function openWithCheck(
    beforeCreate: (isAwaited: () => boolean) => Promise<number | null>,
    // What the server answers each booking with; the last answer stands for the rest.
    ...answers: { status: number; body: object }[]
  ) {
    const sent: Record<string, unknown>[] = [];
    server.use(
      http.post("/api/reservations/", async ({ request }) => {
        sent.push((await request.json()) as Record<string, unknown>);
        const answer = answers[Math.min(sent.length, answers.length) - 1];
        return HttpResponse.json(answer?.body ?? { id: "r-1" }, { status: answer?.status ?? 201 });
      }),
    );
    const onClose = vi.fn();
    const view = renderWithProviders(
      <CreateReservationModal open deviceIds={DEVICE_IDS} prefillWindow beforeCreate={beforeCreate} onClose={onClose} />,
    );
    return { sent, onClose, view, create: screen.getByRole("button", { name: "Create" }) };
  }

  it("waits for it, asks once for two presses, and then books once", async () => {
    let answer!: (revision: number | null) => void;
    const check = vi.fn(() => new Promise<number | null>((resolve) => (answer = resolve)));
    const { sent, onClose, create } = openWithCheck(check);
    act(() => {
      create.click();
      create.click();
    });
    expect(check).toHaveBeenCalledTimes(1);
    expect(create).toBeDisabled();
    expect(create).toHaveAttribute("aria-busy", "true");
    expect(create).toHaveTextContent("Creating...");
    expect(sent).toEqual([]);
    await act(async () => answer(5));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({ topology_revision: 5 });
  });

  it("books nothing when it answers null, and may be pressed again", async () => {
    const check = vi.fn().mockResolvedValue(null);
    const { sent, onClose, create } = openWithCheck(check);
    fireEvent.click(create);
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);
    await waitFor(() => expect(check).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(create).toBeEnabled());
    expect(sent).toEqual([]);
    expect(onClose).not.toHaveBeenCalled();
  });

  it("says that it failed, books nothing, and may be pressed again", async () => {
    const check = vi.fn().mockRejectedValueOnce(new Error("no answer")).mockResolvedValue(5);
    const { sent, onClose, create } = openWithCheck(check);
    fireEvent.click(create);
    await waitFor(() => expect(toastError.mock.calls.map(([m]) => toastText(m))).toContain(
        "No usable answer came back, so the reservation may have been created. Check the Reservations page before trying again.",
      ));
    await waitFor(() => expect(create).toBeEnabled());
    expect(sent).toEqual([]);
    fireEvent.click(create);
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(sent).toHaveLength(1);
  });

  it("books nothing when the dialog is gone before it answers", async () => {
    let answer!: (revision: number | null) => void;
    const { sent, view, create } = openWithCheck(() => new Promise<number | null>((resolve) => (answer = resolve)));
    fireEvent.click(create);
    view.unmount();
    await act(async () => answer(5));
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(sent).toEqual([]);
  });

  // Issue #2427 (TOPO-UI-43): the topology was written between the check and the booking.
  const CHANGED = {
    status: 409,
    body: {
      detail: {
        error: "topology_changed",
        message: "The topology 'Rack 4' was changed after it was read, so nothing was booked",
        current_revision: 6,
      },
    },
  };
  const BOOKED = { status: 201, body: { id: "r-1" } };

  it("asks again when the topology was changed since, and books once with the revision it reads then", async () => {
    const check = vi.fn().mockResolvedValueOnce(5).mockResolvedValueOnce(6);
    const { sent, onClose, create } = openWithCheck(check, CHANGED, BOOKED);
    fireEvent.click(create);
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(sent.map((body) => body.topology_revision)).toEqual([5, 6]);
    expect({ ...sent[1], topology_revision: 5 }).toEqual(sent[0]);
    expect(toastError).not.toHaveBeenCalled();
    expect(toastSuccess).toHaveBeenCalledTimes(1);
  });

  it("names revision 0, of a topology nobody has saved", async () => {
    const { sent, onClose, create } = openWithCheck(vi.fn().mockResolvedValue(0));
    fireEvent.click(create);
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(sent.map((body) => body.topology_revision)).toEqual([0]);
  });

  it("sends no second booking when the check then answers null", async () => {
    const check = vi.fn().mockResolvedValueOnce(5).mockResolvedValueOnce(null);
    const { sent, onClose, create } = openWithCheck(check, CHANGED);
    fireEvent.click(create);
    await waitFor(() => expect(check).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(create).toBeEnabled());
    expect(sent).toHaveLength(1);
    expect(onClose).not.toHaveBeenCalled();
    // The caller has said why.
    expect(toastError).not.toHaveBeenCalled();
  });

  it("books by itself a second time and never a third, and may be pressed again", async () => {
    const check = vi.fn().mockResolvedValueOnce(5).mockResolvedValueOnce(6).mockResolvedValue(7);
    const { sent, onClose, create } = openWithCheck(check, CHANGED, CHANGED, BOOKED);
    fireEvent.click(create);
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(toastError).toHaveBeenCalledWith(CHANGED.body.detail.message);
    await waitFor(() => expect(create).toBeEnabled());
    expect(sent).toHaveLength(2);
    expect(check).toHaveBeenCalledTimes(2);
    expect(onClose).not.toHaveBeenCalled();

    fireEvent.click(create);
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(sent.map((body) => body.topology_revision)).toEqual([5, 6, 7]);
  });

  it.each([
    ["a time conflict", "Time conflict", { status: 409, body: { detail: "Time conflict" } }],
    [
      "a topology that is gone",
      "It was deleted",
      { status: 409, body: { detail: { error: "topology_gone", message: "It was deleted", current_revision: null } } },
    ],
    [
      "cabling not answering",
      "Cabling validation returned 500",
      { status: 503, body: { detail: "Cabling validation returned 500" } },
    ],
  ])("a booking refused for %s is said and not sent again", async (_why, said, answer) => {
    const check = vi.fn().mockResolvedValue(5);
    const { sent, onClose, create } = openWithCheck(check, answer);
    fireEvent.click(create);
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(toastError).toHaveBeenCalledWith(said);
    await waitFor(() => expect(create).toBeEnabled());
    expect([sent.length, check.mock.calls.length]).toEqual([1, 1]);
    expect(onClose).not.toHaveBeenCalled();
  });

  it("asks and books nothing more when the dialog is gone before the first booking is refused", async () => {
    const check = vi.fn().mockResolvedValue(5);
    const { sent, view, create } = openWithCheck(check, CHANGED, BOOKED);
    let refuse!: () => void;
    const held = new Promise<void>((resolve) => (refuse = resolve));
    server.use(
      http.post("/api/reservations/", async ({ request }) => {
        sent.push((await request.json()) as Record<string, unknown>);
        await held;
        return HttpResponse.json(CHANGED.body, { status: 409 });
      }),
    );
    fireEvent.click(create);
    await waitFor(() => expect(sent).toHaveLength(1));
    view.unmount();
    await act(async () => refuse());
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect([sent.length, check.mock.calls.length]).toEqual([1, 1]);
  });

  it("names no revision for a caller that has no check", async () => {
    const { sent, view } = openWithCheck(vi.fn());
    view.unmount();
    renderWithProviders(<CreateReservationModal open deviceIds={DEVICE_IDS} prefillWindow onClose={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).not.toHaveProperty("topology_revision");
  });
});
