import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

// The toast surface, spied so the tests can read every text a toast was given.
const toastSuccess = vi.fn();
const toastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: {
    success: (...args: unknown[]) => toastSuccess(...args),
    error: (...args: unknown[]) => toastError(...args),
  },
}));

// The real auth store, so client.ts's request interceptor works and the
// secret-absence checks read the real store.
import { useAuthStore } from "@/stores/authStore";
import { server } from "../mocks/server";
import { flushPending } from "../flushPending";
import { MemoryDataRouter } from "../dataRouter";
import { placesHoldingSecret, startLeakWatch, stopLeakWatch, type LeakWatch } from "../secretLeaks";
import { WebhooksPage } from "@/pages/admin/WebhooksPage";

const SECRET = "Wq7-webhook-signing-key-shown-exactly-once-3Rv";
const STAMP = "2030-01-01T00:00:00Z";
const RECEIVER = "https://receiver.example.com/hook";

const EVENTS = [
  "reservation.created",
  "reservation.updated",
  "reservation.cancelled",
  "reservation.completed",
  "reservation.failed",
  "reservation.expiring_soon",
  "device.health_transition",
];

function webhook(overrides: Record<string, unknown>) {
  return {
    id: "w-1",
    target_url: RECEIVER,
    event_types: ["reservation.created"],
    is_active: true,
    description: "billing-receiver",
    created_by: "u-admin",
    created_at: STAMP,
    ...overrides,
  };
}

function delivery(overrides: Record<string, unknown>) {
  return {
    id: "d-1",
    subscription_id: "w-1",
    event_id: "evt-1",
    event_type: "reservation.created",
    status: "delivered",
    attempts: 1,
    response_status: 200,
    last_error: null,
    created_at: STAMP,
    delivered_at: STAMP,
    ...overrides,
  };
}

type Hook = ReturnType<typeof webhook>;

let webhooks: Hook[] = [];
let posts: unknown[] = [];
let patches: { id: string; body: unknown }[] = [];
let deletes: string[] = [];
let deliveryReads: string[] = [];
let receiverHits = 0;
let ledger: Record<string, unknown> = {};
let registerAnswer: () => Response | Promise<Response>;
let client: QueryClient;

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname + location.search + location.hash}</output>;
}

// An in-app navigation away from the page, as a nav link would send it.
function LeaveButton() {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate("/elsewhere")}>
      go elsewhere
    </button>
  );
}

// A data router, as the app uses: the register dialog's leave guard calls useBlocker.
function renderPage() {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={["/admin/webhooks"]}>
        <Routes>
          <Route path="/admin/webhooks" element={<WebhooksPage />} />
          <Route path="/elsewhere" element={<p>elsewhere page</p>} />
        </Routes>
        <LocationProbe />
        <LeaveButton />
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
}

let leakWatch: LeakWatch;

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  webhooks = [];
  posts = [];
  patches = [];
  deletes = [];
  deliveryReads = [];
  receiverHits = 0;
  ledger = {};
  window.localStorage.clear();
  window.sessionStorage.clear();
  registerAnswer = () => {
    const body = posts[posts.length - 1] as Record<string, unknown>;
    const created = webhook({
      id: "w-new",
      target_url: body.target_url,
      event_types: body.event_types,
      description: body.description ?? null,
    });
    webhooks = [created, ...webhooks];
    return HttpResponse.json({ ...created, secret: SECRET }, { status: 201 });
  };
  useAuthStore.setState({
    user: { id: "viewer", role: "admin", username: "viewer", email: "v@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
  server.use(
    http.get("/api/v1/webhooks", () => HttpResponse.json(webhooks)),
    http.post("/api/v1/webhooks", async ({ request }) => {
      posts.push(await request.json());
      return registerAnswer();
    }),
    http.patch("/api/v1/webhooks/:id", async ({ request, params }) => {
      const body = (await request.json()) as { is_active: boolean };
      patches.push({ id: String(params.id), body });
      webhooks = webhooks.map((w) => (w.id === params.id ? { ...w, is_active: body.is_active } : w));
      return HttpResponse.json(webhooks.find((w) => w.id === params.id));
    }),
    http.delete("/api/v1/webhooks/:id", ({ params }) => {
      deletes.push(String(params.id));
      webhooks = webhooks.filter((w) => w.id !== params.id);
      return new HttpResponse(null, { status: 204 });
    }),
    http.get("/api/v1/webhooks/:id/deliveries", ({ request, params }) => {
      deliveryReads.push(request.url);
      const answer = ledger[String(params.id)];
      return answer instanceof Response ? answer : HttpResponse.json(answer ?? []);
    }),
    // The receiver itself: the page must never request it.
    http.all(`${RECEIVER}*`, () => {
      receiverHits += 1;
      return new HttpResponse(null, { status: 204 });
    }),
  );
  leakWatch = startLeakWatch();
});

afterEach(() => {
  stopLeakWatch(leakWatch);
});

/** Every place INTEG-UI-8 forbids the signing key that a test can read, read now. */
function placesHoldingKey(): string[] {
  return placesHoldingSecret(SECRET, {
    client,
    toastCalls: [...toastSuccess.mock.calls, ...toastError.mock.calls],
    watch: leakWatch,
  });
}

async function openRegister() {
  fireEvent.click(await screen.findByRole("button", { name: "Register Webhook" }));
  return screen.findByRole("dialog", { name: "Register webhook" });
}

function fillForm(dialog: HTMLElement, values: { url?: string; events?: string[]; description?: string }) {
  if (values.url !== undefined) {
    fireEvent.change(within(dialog).getByLabelText("Target URL"), { target: { value: values.url } });
  }
  for (const name of values.events ?? []) {
    fireEvent.click(within(dialog).getByRole("checkbox", { name }));
  }
  if (values.description !== undefined) {
    fireEvent.change(within(dialog).getByLabelText("Description (optional)"), {
      target: { value: values.description },
    });
  }
}

async function registerWebhook() {
  const dialog = await openRegister();
  fillForm(dialog, { url: RECEIVER, events: ["reservation.failed", "reservation.created"], description: "ops-hook" });
  fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
  return screen.findByRole("dialog", { name: "Webhook registered" });
}

// The facts shown beside the new key, by their labels.
function summary(shown: HTMLElement): Record<string, string> {
  const facts: Record<string, string> = {};
  for (const term of shown.querySelectorAll("dt")) {
    facts[term.textContent ?? ""] = term.nextElementSibling?.textContent ?? "";
  }
  return facts;
}

// Hold the next register answer until the returned function is called.
function holdRegister(): () => Promise<void> {
  let release: () => void = () => {};
  const answer = registerAnswer;
  registerAnswer = async () => {
    await new Promise<void>((resolve) => {
      release = resolve;
    });
    return answer();
  };
  return () =>
    act(async () => {
      release();
    });
}

const QUESTION = { name: "Leave without saving?" };

function beforeUnloadPrevented(): boolean {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

function rowOf(urlOrDescription: string): HTMLElement {
  return screen.getByRole("cell", { name: urlOrDescription }).closest("tr") as HTMLElement;
}

const LATE_TEXT =
  'Webhook "slow-hook" was registered but its signing key could not be shown. Delete it and register it again.';

describe("WebhooksPage list (INTEG-UI-6)", () => {
  it("renders one row per webhook in the route's order, its state, and actions named for it", async () => {
    // Served in no order of state or creation time: the page keeps the route's.
    webhooks = [
      webhook({ id: "w-a", description: "active-hook", created_at: "2030-01-02T00:00:00Z" }),
      webhook({ id: "w-p", description: "paused-hook", is_active: false, event_types: EVENTS }),
      webhook({ id: "w-u", description: null, target_url: "http://plain.example.net/x" }),
      webhook({ id: "w-s", description: "   ", target_url: "http://spaces.example.net/y" }),
    ];
    renderPage();
    const table = await screen.findByRole("table");
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent)).toEqual([
      "Target URL",
      "Description",
      "Events",
      "Status",
      "Created",
      "Actions",
    ]);
    const bodyRows = within(table).getAllByRole("row").slice(1);
    expect(bodyRows.map((r) => within(r).getAllByRole("cell")[0].textContent)).toEqual([
      RECEIVER,
      RECEIVER,
      "http://plain.example.net/x",
      "http://spaces.example.net/y",
    ]);
    expect(within(rowOf("active-hook")).getByText("Active")).toBeInTheDocument();
    expect(within(rowOf("paused-hook")).getByText("Paused")).toBeInTheDocument();
    expect(within(within(rowOf("paused-hook")).getAllByRole("cell")[2]).getAllByRole("listitem").map((li) => li.textContent)).toEqual(EVENTS);

    // Each action is named for its webhook: the description, else the URL.
    const names: [string, string][] = [
      ["active-hook", "active-hook"],
      ["paused-hook", "paused-hook"],
      ["http://plain.example.net/x", "http://plain.example.net/x"],
      ["http://spaces.example.net/y", "http://spaces.example.net/y"],
    ];
    for (const [cell, name] of names) {
      const row = cell.startsWith("http") ? (screen.getByText(cell).closest("tr") as HTMLElement) : rowOf(cell);
      expect(within(row).getByRole("button", { name: `Show deliveries of webhook ${name}` })).toBeInTheDocument();
      expect(within(row).getByRole("button", { name: `Delete webhook ${name}` })).toBeInTheDocument();
    }
    expect(within(rowOf("active-hook")).getByRole("button", { name: "Pause webhook active-hook" })).toBeInTheDocument();
    expect(within(rowOf("active-hook")).queryByRole("button", { name: /^Resume/ })).not.toBeInTheDocument();
    expect(within(rowOf("paused-hook")).getByRole("button", { name: "Resume webhook paused-hook" })).toBeInTheDocument();
    expect(within(rowOf("paused-hook")).queryByRole("button", { name: /^Pause/ })).not.toBeInTheDocument();
  });

  it("renders a target URL as text, never as a link, and never requests it", async () => {
    webhooks = [webhook({ id: "w-a", description: "active-hook" })];
    renderPage();
    await screen.findByRole("table");
    expect(screen.queryAllByRole("link")).toEqual([]);
    expect(document.querySelector(`[href*="receiver.example.com"], [src*="receiver.example.com"]`)).toBe(null);
    fireEvent.click(screen.getByRole("button", { name: "Show deliveries of webhook active-hook" }));
    await screen.findByText("No deliveries yet");
    await flushPending();
    expect(receiverHits).toBe(0);
  });

  it("an empty list shows the empty state, not a table", async () => {
    renderPage();
    expect(await screen.findByText("No webhooks yet")).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });
});

describe("WebhooksPage one-time signing key (INTEG-UI-8)", () => {
  it("shows the key once with copy and the warning, and holds it nowhere else, before or after close", async () => {
    renderPage();
    await screen.findByText("No webhooks yet");
    const shown = await registerWebhook();

    // Ticked last-to-first, sent in the order the form lists them; no secret.
    expect(posts).toEqual([
      { target_url: RECEIVER, event_types: ["reservation.created", "reservation.failed"], description: "ops-hook" },
    ]);
    expect(within(shown).getByRole("textbox", { name: "Signing key" })).toHaveValue(SECRET);
    expect(within(shown).getByRole("textbox", { name: "Signing key" })).toHaveAttribute("autocomplete", "off");
    expect(within(shown).getByRole("button", { name: "Copy signing key" })).toHaveFocus();
    expect(within(shown).getByText(/You will not see it again/)).toBeInTheDocument();
    expect(summary(shown)).toEqual({
      "Target URL": RECEIVER,
      Events: "reservation.created, reservation.failed",
      Description: "ops-hook",
    });
    expect(toastSuccess).toHaveBeenCalledWith("Webhook registered");
    // The list refetched and shows the new row, without the key.
    expect(await screen.findByRole("cell", { name: "ops-hook" })).toBeInTheDocument();
    expect(screen.getByRole("table").textContent).not.toContain(SECRET);

    // While it is on screen, the dialog is the only holder.
    expect(placesHoldingKey()).toEqual([]);

    fireEvent.click(within(shown).getByRole("button", { name: "Done" }));
    expect(screen.queryByRole("dialog", { name: "Webhook registered" })).not.toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain(SECRET);
    expect(placesHoldingKey()).toEqual([]);

    // Reopening starts an empty form; the key does not come back.
    const again = await openRegister();
    expect(within(again).getByLabelText("Target URL")).toHaveValue("");
    expect(within(again).getByLabelText("Description (optional)")).toHaveValue("");
    expect(within(again).getAllByRole("checkbox").filter((c) => (c as HTMLInputElement).checked)).toEqual([]);
    expect(document.body.innerHTML).not.toContain(SECRET);
  });

  it.each([
    ["Done", (d: HTMLElement) => fireEvent.click(within(d).getByRole("button", { name: "Done" }))],
    ["the close button", (d: HTMLElement) => fireEvent.click(within(d).getByRole("button", { name: "Close dialog" }))],
    ["Escape", (d: HTMLElement) => fireEvent(d, new Event("cancel", { cancelable: true }))],
  ])("closing with %s drops the key from the document", async (_how, close) => {
    renderPage();
    const shown = await registerWebhook();
    expect(document.body.innerHTML).toContain(SECRET);
    close(shown);
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(document.body.innerHTML).not.toContain(SECRET);
    expect(placesHoldingKey()).toEqual([]);
  });

  it("does not close while the register request is in flight, so its answer is still shown", async () => {
    const release = holdRegister();
    renderPage();
    const dialog = await openRegister();
    fillForm(dialog, { url: RECEIVER, events: ["reservation.created"], description: "slow-hook" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    const registering = await within(dialog).findByRole("button", { name: "Registering..." });
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled();
    // A second click cannot send a second request.
    expect(registering).toBeDisabled();
    fireEvent.click(registering);

    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close dialog" }));
    expect(screen.getByRole("dialog", { name: "Register webhook" })).toBeInTheDocument();

    await release();
    const shown = await screen.findByRole("dialog", { name: "Webhook registered" });
    expect(within(shown).getByRole("textbox", { name: "Signing key" })).toHaveValue(SECRET);
    expect(posts).toHaveLength(1);
  });

  it("an answer that lands after the page unmounted is reported as registered but not shown, never as a success", async () => {
    const release = holdRegister();
    const view = renderPage();
    const dialog = await openRegister();
    fillForm(dialog, { url: RECEIVER, events: ["reservation.created"], description: "slow-hook" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await within(dialog).findByRole("button", { name: "Registering..." });

    view.unmount();
    await release();
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(LATE_TEXT));
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(posts).toHaveLength(1);
    // The list is marked for a refetch, so the row shows when the page is back.
    expect(client.getQueryState(["webhooks"])?.isInvalidated).toBe(true);
    expect(placesHoldingKey()).toEqual([]);
  });
});

describe("WebhooksPage register form mirrors the server (INTEG-UI-7)", () => {
  it("offers the seven event names, none ticked, and sends no description when it is empty", async () => {
    renderPage();
    const dialog = await openRegister();
    expect(within(dialog).getAllByRole("checkbox").map((c) => c.closest("label")?.textContent)).toEqual(EVENTS);
    expect(within(dialog).getAllByRole("checkbox").every((c) => !(c as HTMLInputElement).checked)).toBe(true);
    expect(within(dialog).getByRole("group", { name: "Events" })).toBeInTheDocument();
    fillForm(dialog, { url: "http://x", events: ["device.health_transition"] });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await screen.findByRole("dialog", { name: "Webhook registered" });
    expect(posts).toEqual([{ target_url: "http://x", event_types: ["device.health_transition"] }]);
  });

  it("unticking an event leaves it out of the body", async () => {
    renderPage();
    const dialog = await openRegister();
    fillForm(dialog, { url: "http://x", events: ["reservation.created", "reservation.updated", "reservation.created"] });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await screen.findByRole("dialog", { name: "Webhook registered" });
    expect(posts).toEqual([{ target_url: "http://x", event_types: ["reservation.updated"] }]);
  });

  it.each([
    ["an empty URL", { events: ["reservation.created"] }, "Target URL is required"],
    ["an upper-case scheme", { url: "HTTP://x", events: ["reservation.created"] }, "Target URL must start with http:// or https://"],
    ["no event", { url: "http://x" }, "Choose at least one event"],
    [
      "a description over 1024 characters",
      { url: "http://x", events: ["reservation.created"], description: "d".repeat(1025) },
      "Description is at most 1024 characters",
    ],
  ])("%s is refused in a toast, with no request", async (_case, values, message) => {
    renderPage();
    const dialog = await openRegister();
    fillForm(dialog, values);
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await flushPending();
    expect(toastError).toHaveBeenCalledWith(message);
    expect(posts).toEqual([]);
    expect(screen.getByRole("dialog", { name: "Register webhook" })).toBeInTheDocument();
  });

  it("a URL of 2048 code points in 4086 UTF-16 units is sent, since the server counts code points", async () => {
    const url = "https://h/" + "\u{1D400}".repeat(2038);
    expect(url.length).toBe(4086);
    renderPage();
    const dialog = await openRegister();
    fillForm(dialog, { url, events: ["reservation.created"] });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await screen.findByRole("dialog", { name: "Webhook registered" });
    expect(posts).toEqual([{ target_url: url, event_types: ["reservation.created"] }]);
    expect(toastError).not.toHaveBeenCalled();
  });

  it.each([
    [
      "a 422 for a host that is not public",
      422,
      { detail: "target_url must resolve to a public address" },
      "target_url must resolve to a public address",
    ],
    [
      "a 422 validation list",
      422,
      { detail: [{ type: "value_error", loc: ["body", "target_url"], msg: "Value error, target_url must be an http or https URL" }] },
      "target_url: Value error, target_url must be an http or https URL",
    ],
    ["a 503 when the key cannot be stored", 503, { detail: "Secrets service unavailable" }, "Secrets service unavailable"],
    ["a 403", 403, { detail: "Admin or superadmin role required" }, "Admin or superadmin role required"],
  ])("%s shows the server's text and keeps the form", async (_case, status, body, text) => {
    registerAnswer = () => HttpResponse.json(body, { status });
    renderPage();
    const dialog = await openRegister();
    fillForm(dialog, { url: "https://kept.example.com", events: ["reservation.created"] });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(text));
    expect(screen.getByRole("dialog", { name: "Register webhook" })).toBeInTheDocument();
    expect(within(dialog).getByLabelText("Target URL")).toHaveValue("https://kept.example.com");
    expect(within(dialog).getByRole("checkbox", { name: "reservation.created" })).toBeChecked();
    expect(toastSuccess).not.toHaveBeenCalled();
  });
});

describe("WebhooksPage pause, resume, and delete (INTEG-UI-6)", () => {
  beforeEach(() => {
    webhooks = [webhook({ id: "w-1", description: "billing-receiver" })];
  });

  async function confirmIn(title: string, button: string) {
    fireEvent.click(within(screen.getByRole("dialog", { name: title })).getByRole("button", { name: button }));
  }

  it("Pause asks first, and Cancel sends nothing", async () => {
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Pause webhook billing-receiver" }));
    const confirm = screen.getByRole("dialog", { name: "Pause webhook" });
    expect(confirm).toHaveAccessibleDescription(/^Pause "billing-receiver"\? It gets no event from now on/);
    fireEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    await flushPending();
    expect(patches).toEqual([]);
    expect(screen.queryByRole("dialog", { name: "Pause webhook" })).not.toBeInTheDocument();
  });

  it("Pause sends is_active false, toasts, and the row turns Paused with Resume", async () => {
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Pause webhook billing-receiver" }));
    await confirmIn("Pause webhook", "Pause");
    await waitFor(() => expect(patches).toEqual([{ id: "w-1", body: { is_active: false } }]));
    expect(toastSuccess).toHaveBeenCalledWith("Webhook paused");
    expect(await screen.findByText("Paused")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Resume webhook billing-receiver" })).toBeInTheDocument();
  });

  it("Resume sends is_active true without asking, toasts, and the row turns Active", async () => {
    webhooks = [webhook({ id: "w-1", description: "billing-receiver", is_active: false })];
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Resume webhook billing-receiver" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await waitFor(() => expect(patches).toEqual([{ id: "w-1", body: { is_active: true } }]));
    expect(toastSuccess).toHaveBeenCalledWith("Webhook resumed");
    expect(await screen.findByText("Active")).toBeInTheDocument();
  });

  it("a resume refused for a webhook with no signing key shows the server's text and stays Paused", async () => {
    webhooks = [webhook({ id: "w-1", description: "billing-receiver", is_active: false })];
    server.use(
      http.patch("/api/v1/webhooks/:id", () =>
        HttpResponse.json(
          { detail: "This subscription has no signing key; delete it and register it again" },
          { status: 409 },
        ),
      ),
    );
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Resume webhook billing-receiver" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("This subscription has no signing key; delete it and register it again"),
    );
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(screen.getByText("Paused")).toBeInTheDocument();
  });

  it("Delete asks first, and Cancel sends nothing", async () => {
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Delete webhook billing-receiver" }));
    const confirm = screen.getByRole("dialog", { name: "Delete webhook" });
    expect(confirm).toHaveAccessibleDescription(
      /^Delete "billing-receiver"\? Its delivery history and its signing key are deleted with it/,
    );
    fireEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    await flushPending();
    expect(deletes).toEqual([]);
  });

  it("Delete deletes that webhook, toasts, and the row is gone", async () => {
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Delete webhook billing-receiver" }));
    await confirmIn("Delete webhook", "Delete");
    await waitFor(() => expect(deletes).toEqual(["w-1"]));
    expect(toastSuccess).toHaveBeenCalledWith("Webhook deleted");
    expect(await screen.findByText("No webhooks yet")).toBeInTheDocument();
  });

  it.each([
    [
      409,
      "The signing key of this subscription is in use elsewhere in the secrets service; release it there first, then delete the subscription again",
    ],
    [503, "Secrets service unavailable"],
    [404, "Webhook not found"],
  ])("a delete refused with %s shows the server's text and keeps the row", async (status, detail) => {
    server.use(http.delete("/api/v1/webhooks/:id", () => HttpResponse.json({ detail }, { status })));
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Delete webhook billing-receiver" }));
    await confirmIn("Delete webhook", "Delete");
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(detail));
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(screen.getByRole("cell", { name: "billing-receiver" })).toBeInTheDocument();
  });
});

describe("WebhooksPage deliveries (INTEG-UI-9)", () => {
  beforeEach(() => {
    webhooks = [webhook({ id: "w-1", description: "billing-receiver" })];
  });

  async function openDeliveries() {
    fireEvent.click(await screen.findByRole("button", { name: "Show deliveries of webhook billing-receiver" }));
    return screen.findByRole("dialog", { name: "Deliveries of billing-receiver" });
  }

  it("lists the ledger the route answers, newest first as served, with each failure's text", async () => {
    ledger["w-1"] = [
      delivery({ id: "d-3", event_id: "evt-3", status: "dead", attempts: 4, response_status: 500, last_error: "upstream answered HTTP 500", delivered_at: null }),
      delivery({ id: "d-2", event_id: "evt-2", status: "failed", attempts: 0, response_status: null, last_error: "destination not allowed", delivered_at: null }),
      delivery({ id: "d-1", event_id: "evt-1" }),
    ];
    renderPage();
    const dialog = await openDeliveries();
    const table = await within(dialog).findByRole("table");
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent)).toEqual([
      "Event",
      "Status",
      "Attempts",
      "Response",
      "Last Error",
      "Created",
      "Delivered",
    ]);
    const rows = within(table).getAllByRole("row").slice(1);
    const cells = (r: HTMLElement) => within(r).getAllByRole("cell").map((c) => c.textContent);
    const created = new Date(STAMP).toLocaleString();
    expect(rows.map(cells)).toEqual([
      ["reservation.createdevt-3", "dead", "4", "500", "upstream answered HTTP 500", created, "Not delivered"],
      ["reservation.createdevt-2", "failed", "0", "None", "destination not allowed", created, "Not delivered"],
      ["reservation.createdevt-1", "delivered", "1", "200", "", created, created],
    ]);
    expect(within(dialog).getByText("1 dead, 1 failed, 1 delivered")).toBeInTheDocument();
    expect(deliveryReads).toHaveLength(1);
    const url = new URL(deliveryReads[0]);
    expect(url.pathname).toBe("/api/v1/webhooks/w-1/deliveries");
    expect(url.searchParams.get("limit")).toBe("100");
  });

  it("an empty ledger shows the empty state", async () => {
    renderPage();
    const dialog = await openDeliveries();
    expect(await within(dialog).findByText("No deliveries yet")).toBeInTheDocument();
    expect(within(dialog).queryByRole("table")).not.toBeInTheDocument();
  });

  it("a failed read shows the server's reason with Retry, which loads the ledger", async () => {
    ledger["w-1"] = HttpResponse.json({ detail: "Webhook not found" }, { status: 404 });
    renderPage();
    const dialog = await openDeliveries();
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Could not load deliveries. Webhook not found");
    ledger["w-1"] = [delivery({})];
    fireEvent.click(within(dialog).getByRole("button", { name: "Retry loading deliveries" }));
    expect(await within(dialog).findByRole("table")).toBeInTheDocument();
  });

  it.each([
    [100, true],
    [99, false],
  ])("an answer of %i rows says older ones are not listed: %s", async (count, says) => {
    ledger["w-1"] = Array.from({ length: count }, (_, i) => delivery({ id: `d-${i}`, event_id: `evt-${i}` }));
    renderPage();
    const dialog = await openDeliveries();
    await within(dialog).findByRole("table");
    expect(within(dialog).queryByText(/older ones, if any, are not listed/) !== null).toBe(says);
    expect(within(dialog).getByText(new RegExp(`${count} delivered$`))).toBeInTheDocument();
  });

  it("Refresh reads the ledger again; a failed refresh keeps the rows and says so", async () => {
    ledger["w-1"] = [delivery({})];
    renderPage();
    const dialog = await openDeliveries();
    await within(dialog).findByRole("table");
    ledger["w-1"] = [delivery({}), delivery({ id: "d-2", event_id: "evt-2", status: "dead" })];
    fireEvent.click(within(dialog).getByRole("button", { name: "Refresh" }));
    expect(await within(dialog).findByText("evt-2")).toBeInTheDocument();
    expect(deliveryReads).toHaveLength(2);

    ledger["w-1"] = HttpResponse.json({ detail: "integration is down" }, { status: 503 });
    fireEvent.click(within(dialog).getByRole("button", { name: "Refresh" }));
    expect(await within(dialog).findByRole("status")).toHaveTextContent("Could not refresh deliveries. integration is down");
    expect(within(dialog).getByText("evt-2")).toBeInTheDocument();
  });

  it("closing the dialog and opening another webhook's reads that webhook's ledger", async () => {
    webhooks = [webhook({ id: "w-1", description: "billing-receiver" }), webhook({ id: "w-2", description: "ops-receiver" })];
    ledger["w-1"] = [delivery({ event_id: "only-in-w1" })];
    ledger["w-2"] = [delivery({ subscription_id: "w-2", event_id: "only-in-w2" })];
    renderPage();
    const first = await openDeliveries();
    expect(await within(first).findByText("only-in-w1")).toBeInTheDocument();
    fireEvent.click(within(first).getByRole("button", { name: "Close dialog" }));
    fireEvent.click(screen.getByRole("button", { name: "Show deliveries of webhook ops-receiver" }));
    const second = await screen.findByRole("dialog", { name: "Deliveries of ops-receiver" });
    expect(await within(second).findByText("only-in-w2")).toBeInTheDocument();
    expect(within(second).queryByText("only-in-w1")).not.toBeInTheDocument();
  });
});

describe("WebhooksPage asks before leaving while a signing key is at stake (INTEG-UI-8)", () => {
  it("asks while the request is out and while the key is shown; Keep editing stays", async () => {
    const release = holdRegister();
    renderPage();
    const dialog = await openRegister();
    fillForm(dialog, { url: RECEIVER, events: ["reservation.created"], description: "slow-hook" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await within(dialog).findByRole("button", { name: "Registering..." });

    expect(beforeUnloadPrevented()).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "go elsewhere" }));
    const whileOut = await screen.findByRole("dialog", QUESTION);
    expect(whileOut).toHaveAccessibleDescription(
      "A webhook is being registered. If you leave now, it is registered but its signing key is never shown, and you will have to delete it and register it again.",
    );
    fireEvent.click(within(whileOut).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog", QUESTION)).not.toBeInTheDocument());
    expect(screen.getByTestId("location")).toHaveTextContent("/admin/webhooks");

    await release();
    const shown = await screen.findByRole("dialog", { name: "Webhook registered" });
    expect(beforeUnloadPrevented()).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "go elsewhere" }));
    const whileShown = await screen.findByRole("dialog", QUESTION);
    expect(whileShown).toHaveAccessibleDescription(
      "This signing key is shown only once. If you leave, you will not see it again.",
    );
    fireEvent.click(within(whileShown).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog", QUESTION)).not.toBeInTheDocument());
    expect(screen.getByTestId("location")).toHaveTextContent("/admin/webhooks");
    expect(within(shown).getByRole("textbox", { name: "Signing key" })).toHaveValue(SECRET);
  });

  it("Leave while the request is out goes, and the late answer is reported as registered but not shown", async () => {
    const release = holdRegister();
    renderPage();
    const dialog = await openRegister();
    fillForm(dialog, { url: RECEIVER, events: ["reservation.created"], description: "slow-hook" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await within(dialog).findByRole("button", { name: "Registering..." });

    fireEvent.click(screen.getByRole("button", { name: "go elsewhere" }));
    fireEvent.click(within(await screen.findByRole("dialog", QUESTION)).getByRole("button", { name: "Leave" }));
    expect(await screen.findByText("elsewhere page")).toBeInTheDocument();

    await release();
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(LATE_TEXT));
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(document.body.innerHTML).not.toContain(SECRET);
    expect(placesHoldingKey()).toEqual([]);
  });

  // Each state in which nothing is at stake, set up on a rendered page.
  const NOTHING_AT_STAKE: Record<string, () => Promise<void>> = {
    "with the dialog closed": async () => {},
    "with a filled form": async () => {
      const dialog = await openRegister();
      fillForm(dialog, { url: RECEIVER, events: ["reservation.created"] });
    },
    "after Done": async () => {
      const shown = await registerWebhook();
      fireEvent.click(within(shown).getByRole("button", { name: "Done" }));
    },
    "after a refused register": async () => {
      registerAnswer = () =>
        HttpResponse.json({ detail: "target_url must resolve to a public address" }, { status: 422 });
      const dialog = await openRegister();
      fillForm(dialog, { url: RECEIVER, events: ["reservation.created"] });
      fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
      await waitFor(() => expect(toastError).toHaveBeenCalledWith("target_url must resolve to a public address"));
      await within(dialog).findByRole("button", { name: "Register" });
    },
    "with the deliveries dialog open": async () => {
      webhooks = [webhook({ id: "w-1", description: "billing-receiver" })];
      await client.invalidateQueries({ queryKey: ["webhooks"] });
      fireEvent.click(await screen.findByRole("button", { name: "Show deliveries of webhook billing-receiver" }));
      await screen.findByRole("dialog", { name: "Deliveries of billing-receiver" });
    },
  };

  it.each(Object.keys(NOTHING_AT_STAKE))("does not ask %s", async (state) => {
    renderPage();
    await screen.findByText("No webhooks yet");
    await NOTHING_AT_STAKE[state]();
    expect(beforeUnloadPrevented()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "go elsewhere" }));
    expect(await screen.findByText("elsewhere page")).toBeInTheDocument();
    expect(screen.queryByRole("dialog", QUESTION)).not.toBeInTheDocument();
  });
});
