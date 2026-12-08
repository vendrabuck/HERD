import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

// The toast surface, spied so the tests can read every text a toast was given.
const toastSuccess = vi.fn();
const toastError = vi.fn();
const toastDismiss = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: {
    success: (...args: unknown[]) => toastSuccess(...args),
    error: (...args: unknown[]) => toastError(...args),
    dismiss: (...args: unknown[]) => toastDismiss(...args),
  },
}));

// The real auth store, so client.ts's request interceptor works and the
// secret-absence checks read the real store.
import { useAuthStore } from "@/stores/authStore";
import { server } from "../mocks/server";
import { flushPending } from "../flushPending";
import { MemoryDataRouter } from "../dataRouter";
import { placesHoldingSecret, startLeakWatch, stopLeakWatch, type LeakWatch } from "../secretLeaks";
import { TEST_TOAST, renderedToast, toastText } from "../toastText";
import { WebhooksPage } from "@/pages/admin/WebhooksPage";
import formCases from "../fixtures/webhookFormCases.json";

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
    delete_pending: false,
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

// The router location as text, its state included: the memory router never
// writes window.history, so this is where a secret put in router state shows.
function LocationProbe() {
  const location = useLocation();
  return (
    <output data-testid="location">
      {location.pathname + location.search + location.hash + " " + JSON.stringify(location.state ?? null)}
    </output>
  );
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
  client = createQueryClient({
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
  toastDismiss.mockClear();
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
function placesHoldingKey(secret = SECRET): string[] {
  return placesHoldingSecret(secret, {
    client,
    toastCalls: [...toastSuccess.mock.calls, ...toastError.mock.calls],
    watch: leakWatch,
    shownField: "Signing key",
  });
}

/** Each error toast's text (a render function's rendered text, its Dismiss left out) and options. */
function errorToasts(): { text: string; options: unknown }[] {
  return toastError.mock.calls.map(([message, options]) => ({ text: toastText(message), options }));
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

// The name sits between U+2068 and U+2069, the plain-text form of <bdi>.
const LATE_TEXT =
  'Webhook "\u2068slow-hook\u2069" was registered but its signing key could not be shown. Delete it and register it again.';
// The toasts that say a webhook may exist unseen never time out.
const UNTIL_DISMISSED = { duration: Infinity };
// The late-answer toast also breaks a long name inside the toast.
const LATE_OPTIONS = { className: "[overflow-wrap:anywhere]", duration: Infinity };
const LOST_TEXT =
  "No usable answer came back, so the webhook may have been registered without its signing key being shown. Check the list before registering it again, and delete it if it is there.";
const LATE_TOAST = { text: LATE_TEXT, options: LATE_OPTIONS };
const LOST_TOAST = { text: LOST_TEXT, options: UNTIL_DISMISSED };

/** The toast's message renders a button named Dismiss, which dismisses that toast. */
function expectDismissible(message: unknown) {
  const view = render(<>{renderedToast(message)}</>);
  toastDismiss.mockClear();
  fireEvent.click(within(view.container).getByRole("button", { name: "Dismiss" }));
  expect(toastDismiss.mock.calls).toEqual([[TEST_TOAST.id]]);
  view.unmount();
}

/** No link, and nothing the browser would fetch, names the receiver's host anywhere in the document. */
function expectNoLinkToReceiver() {
  expect(screen.queryAllByRole("link", { hidden: true })).toEqual([]);
  expect(document.querySelector(`[href*="receiver.example.com"], [src*="receiver.example.com"]`)).toBe(null);
}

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

  it("the target URL is never a link in the key summary, the deliveries dialog, the confirm dialogs, or a toast", async () => {
    // No description, so the URL is the webhook's name wherever one is shown.
    webhooks = [webhook({ id: "w-a", description: null })];
    renderPage();
    await screen.findByRole("table");

    // The register step, the URL in the summary beside the key.
    const dialog = await openRegister();
    fillForm(dialog, { url: RECEIVER, events: ["reservation.created"] });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    const shown = await screen.findByRole("dialog", { name: "Webhook registered" });
    expect(summary(shown)["Target URL"]).toBe(RECEIVER);
    expectNoLinkToReceiver();
    fireEvent.click(within(shown).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.getAllByRole("button", { name: `Delete webhook ${RECEIVER}` })).toHaveLength(2));

    // The deliveries dialog: its title and its sentence name the URL.
    fireEvent.click(screen.getAllByRole("button", { name: `Show deliveries of webhook ${RECEIVER}` })[1]);
    const deliveries = await screen.findByRole("dialog", { name: `Deliveries of ${RECEIVER}` });
    await within(deliveries).findByText("No deliveries yet");
    expect(within(deliveries).getAllByText(RECEIVER).length).toBeGreaterThan(0);
    expectNoLinkToReceiver();
    fireEvent.click(within(deliveries).getByRole("button", { name: "Close dialog" }));

    // The pause and delete confirmations name it in their descriptions.
    fireEvent.click(screen.getAllByRole("button", { name: `Pause webhook ${RECEIVER}` })[1]);
    expect(screen.getByRole("dialog", { name: "Pause webhook" })).toHaveAccessibleDescription(
      expect.stringContaining(`Pause "${RECEIVER}"?`),
    );
    expectNoLinkToReceiver();
    fireEvent.click(within(screen.getByRole("dialog", { name: "Pause webhook" })).getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getAllByRole("button", { name: `Delete webhook ${RECEIVER}` })[1]);
    expect(screen.getByRole("dialog", { name: "Delete webhook" })).toHaveAccessibleDescription(
      expect.stringContaining(`Delete "${RECEIVER}"?`),
    );
    expectNoLinkToReceiver();
    await flushPending();
    expect(receiverHits).toBe(0);
  });

  it("the late-answer toast that names a webhook by its URL holds it as text, never a link", async () => {
    const release = holdRegister();
    const view = renderPage();
    const dialog = await openRegister();
    fillForm(dialog, { url: RECEIVER, events: ["reservation.created"] });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await within(dialog).findByRole("button", { name: "Registering..." });
    view.unmount();
    await release();
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    const [message] = toastError.mock.calls[0];
    expect(toastText(message)).toContain(`"\u2068${RECEIVER}\u2069"`);
    const shown = render(<>{renderedToast(message)}</>);
    expect(shown.container.textContent).toContain(RECEIVER);
    expect(within(shown.container).queryAllByRole("link")).toEqual([]);
    expect(shown.container.querySelector("[href], [src]")).toBe(null);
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

  it("a key holding characters that markup escapes is held nowhere else either", async () => {
    // Serialized markup writes & < > and " as entities, so only the escaped
    // form of this value is in the document's markup.
    const MARKUP_SECRET = 'Zq9&key<with>"markup"-7Kp';
    const answer = registerAnswer;
    registerAnswer = async () => {
      const body = (await (await answer()).json()) as Record<string, unknown>;
      return HttpResponse.json({ ...body, secret: MARKUP_SECRET }, { status: 201 });
    };
    renderPage();
    const shown = await registerWebhook();
    expect(within(shown).getByRole("textbox", { name: "Signing key" })).toHaveValue(MARKUP_SECRET);
    expect(document.documentElement.outerHTML).not.toContain(MARKUP_SECRET);
    expect(document.documentElement.outerHTML).toContain("Zq9&amp;key&lt;with&gt;&quot;markup&quot;-7Kp");
    expect(placesHoldingKey(MARKUP_SECRET)).toEqual([]);
    fireEvent.click(within(shown).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Webhook registered" })).not.toBeInTheDocument());
    expect(placesHoldingKey(MARKUP_SECRET)).toEqual([]);
  });

  it("the summary beside the key says None for a webhook registered without a description", async () => {
    renderPage();
    const dialog = await openRegister();
    fillForm(dialog, { url: RECEIVER, events: ["reservation.updated"] });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    const shown = await screen.findByRole("dialog", { name: "Webhook registered" });
    expect(posts).toEqual([{ target_url: RECEIVER, event_types: ["reservation.updated"] }]);
    expect(summary(shown)).toEqual({ "Target URL": RECEIVER, Events: "reservation.updated", Description: "None" });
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

  it("stays open through repeated Escapes and a native close while the request is out, and shows its answer", async () => {
    const release = holdRegister();
    renderPage();
    const dialog = (await openRegister()) as HTMLDialogElement;
    fillForm(dialog, { url: RECEIVER, events: ["reservation.created"], description: "slow-hook" });
    const register = within(dialog).getByRole("button", { name: "Register" });
    register.focus();
    fireEvent.click(register);
    // The same element, disabled: a focused element removed from the dialog
    // would fire no focusout, and the dialog would not take focus back.
    expect(
      await within(dialog).findByRole("button", { name: "Registering..." }),
      "a replaced button would fire no focusout, so focus would not come back",
    ).toBe(register);

    // Chrome moves focus from the focused Register button to the body once it
    // is disabled, with a focusout toward nothing; jsdom does the same in its
    // focus fixup, at the next tick of its rendering-update timer (a 1000/60 ms
    // setInterval that runs while a fixup or an animation frame callback is
    // pending), so where focus is in between depends on timing (#1790). The
    // dialog takes focus back, and Escape then targets it.
    await waitFor(() => expect(document.activeElement).toBe(dialog));
    for (let i = 0; i < 3; i += 1) {
      expect(fireEvent.keyDown(document.activeElement as Element, { key: "Escape" })).toBe(false);
    }
    expect(dialog.open).toBe(true);
    // What Chrome does on a repeated Escape with no click between: it closes
    // the dialog itself, with no cancelable `cancel` first. jsdom has no close
    // watcher, so close() from outside stands in for it.
    dialog.close();
    await waitFor(() => expect(dialog.open).toBe(true));
    expect(screen.getByRole("dialog", { name: "Register webhook" })).toBe(dialog);

    await release();
    const shown = await screen.findByRole("dialog", { name: "Webhook registered" });
    expect(shown).toBe(dialog);
    expect(dialog.open).toBe(true);
    expect(within(shown).getByRole("textbox", { name: "Signing key" })).toHaveValue(SECRET);
    expect(posts).toHaveLength(1);
    expect(toastError).not.toHaveBeenCalled();

    // Done closes it, and Register Webhook opens an empty form again.
    fireEvent.click(within(shown).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(dialog.open).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "Register Webhook" }));
    const again = await screen.findByRole("dialog", { name: "Register webhook" });
    expect(again).toBe(dialog);
    expect(within(again).getByLabelText("Target URL")).toHaveValue("");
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
    await waitFor(() => expect(errorToasts()).toEqual([LATE_TOAST]));
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(posts).toHaveLength(1);
    // The list is marked for a refetch, so the row shows when the page is back.
    expect(client.getQueryState(["webhooks"])?.isInvalidated).toBe(true);
    expect(placesHoldingKey()).toEqual([]);
  });

  it("the late-answer toast stays until dismissed, and its Dismiss button closes it", async () => {
    const release = holdRegister();
    const view = renderPage();
    const dialog = await openRegister();
    fillForm(dialog, { url: RECEIVER, events: ["reservation.created"], description: "slow-hook" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await within(dialog).findByRole("button", { name: "Registering..." });
    view.unmount();
    await release();
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    const [message, options] = toastError.mock.calls[0];
    expect(options).toEqual(LATE_OPTIONS);
    expectDismissible(message);
  });
});

describe("WebhooksPage names a webhook by operator text (INTEG-UI-6)", () => {
  // A URL with a right-to-left override and no break opportunity for 300 characters.
  const RLO_URL = "https://rlo.example.com/" + "\u202e" + "x".repeat(300);

  // The <bdi> that holds the name inside `container`, and the text around it.
  function isolatedName(container: HTMLElement): { bdi: HTMLElement; outside: string } {
    const bdis = container.querySelectorAll("bdi");
    expect(bdis).toHaveLength(1);
    const bdi = bdis[0] as HTMLElement;
    const copy = container.cloneNode(true) as HTMLElement;
    copy.querySelector("bdi")?.remove();
    return { bdi, outside: copy.textContent ?? "" };
  }

  it("the confirmations and the deliveries title isolate the name in a <bdi> that breaks anywhere, and cut nothing", async () => {
    webhooks = [webhook({ id: "w-r", description: null, target_url: RLO_URL })];
    renderPage();
    await screen.findByRole("table");

    fireEvent.click(screen.getByRole("button", { name: `Pause webhook ${RLO_URL}` }));
    const pause = screen.getByRole("dialog", { name: "Pause webhook" });
    const pauseText = document.getElementById(pause.getAttribute("aria-describedby") ?? "") as HTMLElement;
    const inPause = isolatedName(pauseText);
    expect(inPause.bdi.textContent).toBe(RLO_URL);
    expect(inPause.bdi).toHaveClass("[overflow-wrap:anywhere]");
    expect(inPause.outside).not.toContain("\u202e");
    expect(inPause.outside).toMatch(/^Pause ""\? It gets no event from now on/);
    fireEvent.click(within(pause).getByRole("button", { name: "Cancel" }));

    fireEvent.click(screen.getByRole("button", { name: `Delete webhook ${RLO_URL}` }));
    const del = screen.getByRole("dialog", { name: "Delete webhook" });
    const delText = document.getElementById(del.getAttribute("aria-describedby") ?? "") as HTMLElement;
    const inDelete = isolatedName(delText);
    expect(inDelete.bdi.textContent).toBe(RLO_URL);
    expect(inDelete.bdi).toHaveClass("[overflow-wrap:anywhere]");
    expect(inDelete.outside).toMatch(/^Delete ""\? Its delivery history/);
    fireEvent.click(within(del).getByRole("button", { name: "Cancel" }));

    fireEvent.click(screen.getByRole("button", { name: `Show deliveries of webhook ${RLO_URL}` }));
    const deliveries = await screen.findByRole("dialog", { name: `Deliveries of ${RLO_URL}` });
    const title = document.getElementById(deliveries.getAttribute("aria-labelledby") ?? "") as HTMLElement;
    const inTitle = isolatedName(title);
    expect(inTitle.bdi.textContent).toBe(RLO_URL);
    expect(inTitle.bdi).toHaveClass("[overflow-wrap:anywhere]");
    expect(inTitle.outside).toBe("Deliveries of ");
    // The sentence that names the URL holds it in a <bdi> of its own, broken anywhere.
    const sentence = within(deliveries).getByText(/^One row per event sent to/);
    const inSentence = isolatedName(sentence);
    expect(inSentence.bdi.textContent).toBe(RLO_URL);
    expect(inSentence.bdi).toHaveClass("break-all");
    expect(inSentence.outside).not.toContain("\u202e");
  });

  it("a name holding a stray U+2069, an open isolate, or a separator is contained in every <bdi> that shows it", async () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed (issue #1841).
    const url = "https://x.example.com/a\u2069\u202Eb\u2029\u2067c";
    const shown = "https://x.example.com/a\u202Eb \u2067c\u2069";
    webhooks = [
      webhook({ id: "w-u", description: null, target_url: url }),
      webhook({ id: "w-d", description: "hook\u2069\u202E-2", target_url: RECEIVER }),
    ];
    renderPage();
    await screen.findByRole("table");

    fireEvent.click(screen.getByRole("button", { name: `Pause webhook ${url}` }));
    const pause = screen.getByRole("dialog", { name: "Pause webhook" });
    const pauseText = document.getElementById(pause.getAttribute("aria-describedby") ?? "") as HTMLElement;
    expect(isolatedName(pauseText).bdi.textContent).toBe(shown);
    fireEvent.click(within(pause).getByRole("button", { name: "Cancel" }));

    fireEvent.click(screen.getByRole("button", { name: "Delete webhook hook\u2069\u202E-2" }));
    const del = screen.getByRole("dialog", { name: "Delete webhook" });
    const delText = document.getElementById(del.getAttribute("aria-describedby") ?? "") as HTMLElement;
    expect(isolatedName(delText).bdi.textContent).toBe("hook\u202E-2");
    fireEvent.click(within(del).getByRole("button", { name: "Cancel" }));

    fireEvent.click(screen.getByRole("button", { name: `Show deliveries of webhook ${url}` }));
    const deliveries = await screen.findByRole("dialog", { name: `Deliveries of ${shown}` });
    const title = document.getElementById(deliveries.getAttribute("aria-labelledby") ?? "") as HTMLElement;
    expect(isolatedName(title).bdi.textContent).toBe(shown);
    const sentence = within(deliveries).getByText(/^One row per event sent to/);
    expect(isolatedName(sentence).bdi.textContent).toBe(shown);
  });

  it("each row action's label is plain text that ends with the name, so nothing of it follows the name", async () => {
    webhooks = [
      webhook({ id: "w-r", description: null, target_url: RLO_URL }),
      webhook({ id: "w-d", description: "\u202ebackwards-desc", is_active: false }),
    ];
    renderPage();
    await screen.findByRole("table");
    const labels = [...document.querySelectorAll("tbody button")].map((b) => b.getAttribute("aria-label") ?? "");
    expect(labels).toEqual([
      `Show deliveries of webhook ${RLO_URL}`,
      `Pause webhook ${RLO_URL}`,
      `Delete webhook ${RLO_URL}`,
      "Show deliveries of webhook \u202ebackwards-desc",
      "Resume webhook \u202ebackwards-desc",
      "Delete webhook \u202ebackwards-desc",
    ]);
  });

  it("the late-answer toast isolates the name between U+2068 and U+2069 and breaks it anywhere", async () => {
    const release = holdRegister();
    const view = renderPage();
    const dialog = await openRegister();
    fillForm(dialog, { url: RLO_URL, events: ["reservation.created"] });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await within(dialog).findByRole("button", { name: "Registering..." });
    view.unmount();
    await release();
    await waitFor(() =>
      expect(errorToasts()).toEqual([
        {
          text: `Webhook "\u2068${RLO_URL}\u2069" was registered but its signing key could not be shown. Delete it and register it again.`,
          options: LATE_OPTIONS,
        },
      ]),
    );
  });
});

describe("WebhooksPage register answer lost or unusable (INTEG-UI-8)", () => {
  // The server registers the webhook, then the page gets no usable answer.
  function registerThen(answer: () => Response): void {
    const create = registerAnswer;
    registerAnswer = async () => {
      await create();
      return answer();
    };
  }

  const LOST: [string, () => Response][] = [
    ["a network error", () => HttpResponse.error()],
    ["a 500 from the service", () => new HttpResponse("Internal Server Error", { status: 500 })],
    ["a 502 from the gateway", () => new HttpResponse("Bad Gateway", { status: 502 })],
    ["a 504 from the gateway", () => new HttpResponse("Gateway Timeout", { status: 504 })],
    [
      "an unreadable 2xx",
      () => new HttpResponse("<!doctype html><title>x</title>", { status: 201, headers: { "Content-Type": "text/html" } }),
    ],
    ["a 201 of {}", () => HttpResponse.json({}, { status: 201 })],
    [
      "a 201 whose key is not a string",
      () => HttpResponse.json({ ...webhooks[0], secret: 42 }, { status: 201 }),
    ],
    [
      "a 201 with the key but events that are not a list",
      () => HttpResponse.json({ ...webhooks[0], event_types: "reservation.created", secret: SECRET }, { status: 201 }),
    ],
  ];

  it.each(LOST)(
    "after %s the page says it may have been registered, keeps the form, and the refetched list shows the row",
    async (_case, answer) => {
      registerThen(answer);
      renderPage();
      await screen.findByText("No webhooks yet");
      const dialog = await openRegister();
      fillForm(dialog, { url: RECEIVER, events: ["reservation.created"], description: "lost-hook" });
      fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));

      await waitFor(() => expect(errorToasts()).toEqual([LOST_TOAST]));
      expect(toastSuccess).not.toHaveBeenCalled();
      // Refetched whatever the outcome: the row the server created shows.
      expect(await screen.findByRole("cell", { name: "lost-hook" })).toBeInTheDocument();
      // The form stays, as typed, and nothing holds the key.
      expect(screen.getByRole("dialog", { name: "Register webhook" })).toBe(dialog);
      expect(within(dialog).getByLabelText("Target URL")).toHaveValue(RECEIVER);
      expect(within(dialog).getByLabelText("Description (optional)")).toHaveValue("lost-hook");
      expect(within(dialog).getByRole("button", { name: "Register" })).toBeEnabled();
      expect(document.body.innerHTML).not.toContain(SECRET);
      expect(placesHoldingKey()).toEqual([]);
    },
  );

  it("the may-have-been-registered toast stays until dismissed, and its Dismiss button closes it", async () => {
    registerThen(() => HttpResponse.error());
    renderPage();
    await screen.findByText("No webhooks yet");
    const dialog = await openRegister();
    fillForm(dialog, { url: RECEIVER, events: ["reservation.created"], description: "lost-hook" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    const [message, options] = toastError.mock.calls[0];
    expect(options).toEqual(UNTIL_DISMISSED);
    expect(toastText(message)).toBe(LOST_TEXT);
    expectDismissible(message);
  });

  it("a retry after a lost answer is the admin's choice, and the row is on the page before they make it", async () => {
    registerThen(() => HttpResponse.error());
    renderPage();
    await screen.findByText("No webhooks yet");
    const dialog = await openRegister();
    fillForm(dialog, { url: RECEIVER, events: ["reservation.created"], description: "lost-hook" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await waitFor(() => expect(errorToasts()).toEqual([LOST_TOAST]));
    expect(await screen.findByRole("cell", { name: "lost-hook" })).toBeInTheDocument();
    expect(posts).toHaveLength(1);

    // The admin registers again anyway: the page sends it, and shows the key.
    registerAnswer = () => {
      const created = webhook({ id: "w-second", description: "lost-hook" });
      webhooks = [created, ...webhooks];
      return HttpResponse.json({ ...created, secret: SECRET }, { status: 201 });
    };
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    const shown = await screen.findByRole("dialog", { name: "Webhook registered" });
    expect(within(shown).getByRole("textbox", { name: "Signing key" })).toHaveValue(SECRET);
    expect(posts).toHaveLength(2);
    await waitFor(() => expect(screen.getAllByRole("cell", { name: "lost-hook" })).toHaveLength(2));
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
    ["a URL containing NUL", "target_url: Value holds a NUL character, which no database column takes"],
    ["a lone surrogate", "body: Input should be a valid string, unable to parse raw data as a unicode string"],
  ])("%s is sent, and the server's refusal reaches the admin", async (name, text) => {
    // A case the form sends and the server refuses (webhookFormCases.json): the form
    // stays as lax as it is, and the server's own answer is shown.
    const refused = formCases.cases.find((c) => c.case === name) as {
      form: { target_url: string };
      body: unknown;
      server_answer: { status: number; body: { detail: { loc: string[]; msg: string }[] } };
    };
    registerAnswer = () => HttpResponse.json(refused.server_answer.body, { status: refused.server_answer.status });
    renderPage();
    const dialog = await openRegister();
    fillForm(dialog, { url: refused.form.target_url, events: ["reservation.created"] });
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(text));
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(posts).toEqual([refused.body]);
    expect(screen.getByRole("dialog", { name: "Register webhook" })).toBeInTheDocument();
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
    ["a 413 with no detail", 413, {}, "Failed to register webhook"],
    ["a 503 from the gateway with no detail", 503, {}, "Failed to register webhook"],
  ])("%s shows the server's text and keeps the form", async (_case, status, body, text) => {
    registerAnswer = () => HttpResponse.json(body, { status });
    renderPage();
    const dialog = await openRegister();
    fillForm(dialog, { url: "https://kept.example.com", events: ["reservation.created"] });
    const listReads = client.getQueryState(["webhooks"])?.dataUpdateCount ?? 0;
    fireEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(text));
    // A refusal the server wrote: never "may have been registered".
    expect(toastError).toHaveBeenCalledTimes(1);
    // The list is refetched whatever the outcome.
    await waitFor(() => expect(client.getQueryState(["webhooks"])?.dataUpdateCount).toBe(listReads + 1));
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
      "The signing key of this subscription is the credential of at least one hypervisor in inventory; point each such hypervisor at another secret or delete it, then delete the subscription again",
    ],
    [503, "Secrets service unavailable"],
  ])("a delete refused with %s shows the server's text, closes the confirmation, and keeps the row", async (status, detail) => {
    server.use(http.delete("/api/v1/webhooks/:id", () => HttpResponse.json({ detail }, { status })));
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Delete webhook billing-receiver" }));
    await confirmIn("Delete webhook", "Delete");
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(detail));
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog", { name: "Delete webhook" })).not.toBeInTheDocument();
    await flushPending();
    expect(screen.getByRole("cell", { name: "billing-receiver" })).toBeInTheDocument();
  });

  it.each([
    ["a 500", () => new HttpResponse("oops", { status: 500 })],
    ["a gateway 504", () => new HttpResponse("Gateway Timeout", { status: 504 })],
    ["a network error", () => HttpResponse.error()],
  ])("a delete with no usable answer (%s) says it may have happened, until dismissed, and refetches the list", async (_case, answer) => {
    server.use(http.delete("/api/v1/webhooks/:id", answer));
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Delete webhook billing-receiver" }));
    // The delete happened after all: the refetched list shows it.
    webhooks = [];
    await confirmIn("Delete webhook", "Delete");
    await waitFor(() =>
      expect(errorToasts()).toEqual([
        {
          text: "No usable answer came back, so the webhook may have been deleted. Check the list before trying again.",
          options: UNTIL_DISMISSED,
        },
      ]),
    );
    expectDismissible(toastError.mock.calls[0][0]);
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(await screen.findByText("No webhooks yet")).toBeInTheDocument();
  });

  it("a refused delete refetches the list too", async () => {
    server.use(
      http.delete("/api/v1/webhooks/:id", () => HttpResponse.json({ detail: "Secrets service unavailable" }, { status: 503 })),
    );
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Delete webhook billing-receiver" }));
    const reads = client.getQueryState(["webhooks"])?.dataUpdateCount ?? 0;
    await confirmIn("Delete webhook", "Delete");
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Secrets service unavailable"));
    await waitFor(() => expect(client.getQueryState(["webhooks"])?.dataUpdateCount).toBe(reads + 1));
  });

  it.each([true, false])(
    "a webhook whose delete did not finish (is_active %s) shows Delete unfinished and what to do, and offers only Delete",
    async (isActive) => {
      webhooks = [webhook({ id: "w-1", description: "billing-receiver", is_active: isActive, delete_pending: true })];
      renderPage();
      await screen.findByRole("cell", { name: "billing-receiver" });
      const status = within(rowOf("billing-receiver")).getAllByRole("cell")[3];
      expect(status.textContent).toBe("Delete unfinishedIt receives no events. Delete it again to finish.");
      expect(within(rowOf("billing-receiver")).getAllByRole("button").map((b) => b.textContent)).toEqual([
        "Deliveries",
        "Delete",
      ]);
    },
  );

  it("a delete refused with 503 leaves the row Delete unfinished in the refetched list, and Delete again removes it", async () => {
    let refuse = true;
    server.use(
      http.delete("/api/v1/webhooks/:id", ({ params }) => {
        deletes.push(String(params.id));
        if (refuse) {
          webhooks = webhooks.map((w) => (w.id === params.id ? { ...w, delete_pending: true } : w));
          return HttpResponse.json({ detail: "Secrets service unavailable" }, { status: 503 });
        }
        webhooks = webhooks.filter((w) => w.id !== params.id);
        return new HttpResponse(null, { status: 204 });
      }),
    );
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Delete webhook billing-receiver" }));
    await confirmIn("Delete webhook", "Delete");
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Secrets service unavailable"));
    expect(await screen.findByText("Delete unfinished")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Pause webhook billing-receiver" })).not.toBeInTheDocument();

    refuse = false;
    fireEvent.click(screen.getByRole("button", { name: "Delete webhook billing-receiver" }));
    await confirmIn("Delete webhook", "Delete");
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Webhook deleted"));
    expect(deletes).toEqual(["w-1", "w-1"]);
    expect(await screen.findByText("No webhooks yet")).toBeInTheDocument();
  });

  it("a pause refused by the server shows its text, closes the confirmation, and keeps the row Active", async () => {
    server.use(
      http.patch("/api/v1/webhooks/:id", () => HttpResponse.json({ detail: "integration is down" }, { status: 503 })),
    );
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Pause webhook billing-receiver" }));
    await confirmIn("Pause webhook", "Pause");
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("integration is down"));
    expect(screen.queryByRole("dialog", { name: "Pause webhook" })).not.toBeInTheDocument();
    expect(screen.getByText("Active")).toBeInTheDocument();
  });

  // Another admin deleted the webhook after this page listed it: every
  // request about it answers 404 and the page's row is stale.
  const STALE: [string, () => Promise<void>][] = [
    [
      "pause",
      async () => {
        fireEvent.click(await screen.findByRole("button", { name: "Pause webhook billing-receiver" }));
        await confirmIn("Pause webhook", "Pause");
      },
    ],
    [
      "resume",
      async () => {
        fireEvent.click(await screen.findByRole("button", { name: "Resume webhook billing-receiver" }));
      },
    ],
    [
      "delete",
      async () => {
        fireEvent.click(await screen.findByRole("button", { name: "Delete webhook billing-receiver" }));
        await confirmIn("Delete webhook", "Delete");
      },
    ],
  ];

  it.each(STALE)("a %s answered 404 shows the server's text and refetches the list, so the stale row goes", async (action, act) => {
    webhooks = [webhook({ id: "w-1", description: "billing-receiver", is_active: action !== "resume" })];
    const notFound = () => HttpResponse.json({ detail: "Webhook not found" }, { status: 404 });
    server.use(http.patch("/api/v1/webhooks/:id", notFound), http.delete("/api/v1/webhooks/:id", notFound));
    renderPage();
    await screen.findByRole("cell", { name: "billing-receiver" });
    webhooks = [];
    await act();
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Webhook not found"));
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(await screen.findByText("No webhooks yet")).toBeInTheDocument();
  });

  it("a refusal other than 404 does not refetch the list", async () => {
    server.use(
      http.patch("/api/v1/webhooks/:id", () => HttpResponse.json({ detail: "integration is down" }, { status: 503 })),
    );
    renderPage();
    await screen.findByRole("cell", { name: "billing-receiver" });
    const reads = client.getQueryState(["webhooks"])?.dataUpdateCount;
    fireEvent.click(screen.getByRole("button", { name: "Pause webhook billing-receiver" }));
    await confirmIn("Pause webhook", "Pause");
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("integration is down"));
    await flushPending();
    expect(client.getQueryState(["webhooks"])?.dataUpdateCount).toBe(reads);
  });

  it("while a resume is out the row's Resume waits, so a double click sends one request", async () => {
    webhooks = [webhook({ id: "w-1", description: "billing-receiver", is_active: false })];
    let release: () => void = () => {};
    server.use(
      http.patch("/api/v1/webhooks/:id", async ({ request, params }) => {
        const body = (await request.json()) as { is_active: boolean };
        patches.push({ id: String(params.id), body });
        await new Promise<void>((resolve) => {
          release = resolve;
        });
        webhooks = webhooks.map((w) => ({ ...w, is_active: body.is_active }));
        return HttpResponse.json(webhooks[0]);
      }),
    );
    renderPage();
    const resume = await screen.findByRole("button", { name: "Resume webhook billing-receiver" });
    fireEvent.click(resume);
    fireEvent.click(resume);
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(resume).toBeDisabled();
    // Deliveries and Delete stay available.
    expect(screen.getByRole("button", { name: "Show deliveries of webhook billing-receiver" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Delete webhook billing-receiver" })).toBeEnabled();
    fireEvent.click(resume);
    await act(async () => {
      release();
    });
    expect(await screen.findByText("Active")).toBeInTheDocument();
    expect(patches).toEqual([{ id: "w-1", body: { is_active: true } }]);
  });

  it("after a resume the server took, the row's actions wait for the list read it starts (issue #1799)", async () => {
    webhooks = [webhook({ id: "w-1", description: "billing-receiver", is_active: false })];
    let releaseRead: () => void = () => {};
    let holdReads = false;
    server.use(
      http.get("/api/v1/webhooks", async () => {
        if (holdReads) await new Promise<void>((resolve) => (releaseRead = resolve));
        return HttpResponse.json(webhooks);
      }),
    );
    renderPage();
    const resume = await screen.findByRole("button", { name: "Resume webhook billing-receiver" });
    holdReads = true;
    fireEvent.click(resume);
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Webhook resumed"));
    // The resume settled; the list still shows the webhook as paused, and its
    // Resume and Delete are held (aria-disabled, their clicks ignored) until
    // the read lands.
    expect(resume).toHaveAttribute("aria-disabled", "true");
    expect(resume).toBeEnabled();
    expect(screen.getByRole("button", { name: "Delete webhook billing-receiver" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    fireEvent.click(resume);
    fireEvent.click(screen.getByRole("button", { name: "Delete webhook billing-receiver" }));
    expect(screen.queryByRole("dialog", { name: "Delete webhook" })).not.toBeInTheDocument();
    await act(async () => {
      releaseRead();
    });
    const pause = await screen.findByRole("button", { name: "Pause webhook billing-receiver" });
    expect(pause).not.toHaveAttribute("aria-disabled");
    expect(patches).toEqual([{ id: "w-1", body: { is_active: true } }]);
  });

  it("after a pause the server took, the row's Pause waits for the list read it starts: its click opens no confirmation (issue #1799)", async () => {
    webhooks = [webhook({ id: "w-1", description: "billing-receiver", is_active: true })];
    let releaseRead: () => void = () => {};
    let holdReads = false;
    server.use(
      http.get("/api/v1/webhooks", async () => {
        if (holdReads) await new Promise<void>((resolve) => (releaseRead = resolve));
        return HttpResponse.json(webhooks);
      }),
    );
    renderPage();
    const pause = await screen.findByRole("button", { name: "Pause webhook billing-receiver" });
    holdReads = true;
    fireEvent.click(pause);
    await confirmIn("Pause webhook", "Pause");
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Webhook paused"));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Pause webhook" })).not.toBeInTheDocument());
    // The pause settled; the list still shows the webhook as active, and its
    // Pause is held (aria-disabled, its click ignored) until the read lands.
    expect(pause).toHaveAttribute("aria-disabled", "true");
    expect(pause).toBeEnabled();
    fireEvent.click(pause);
    expect(screen.queryByRole("dialog", { name: "Pause webhook" })).not.toBeInTheDocument();
    await act(async () => {
      releaseRead();
    });
    const resume = await screen.findByRole("button", { name: "Resume webhook billing-receiver" });
    expect(resume).not.toHaveAttribute("aria-disabled");
    expect(patches).toEqual([{ id: "w-1", body: { is_active: false } }]);
  });

  // The PATCH or DELETE is held until the returned function is called.
  function holdRowRequests(): () => Promise<void> {
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.patch("/api/v1/webhooks/:id", async ({ request, params }) => {
        const body = (await request.json()) as { is_active: boolean };
        patches.push({ id: String(params.id), body });
        await held;
        webhooks = webhooks.map((w) => (w.id === params.id ? { ...w, is_active: body.is_active } : w));
        return HttpResponse.json(webhooks.find((w) => w.id === params.id));
      }),
      http.delete("/api/v1/webhooks/:id", async ({ params }) => {
        deletes.push(String(params.id));
        await held;
        webhooks = webhooks.filter((w) => w.id !== params.id);
        return new HttpResponse(null, { status: 204 });
      }),
    );
    return () =>
      act(async () => {
        release();
      });
  }

  it.each([
    ["Pause", "Pause webhook", () => patches],
    ["Delete", "Delete webhook", () => deletes],
  ])("a double click on %s's confirm sends one request; both buttons wait for the answer", async (action, title, sent) => {
    const release = holdRowRequests();
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: `${action} webhook billing-receiver` }));
    const confirm = screen.getByRole("dialog", { name: title });
    const button = within(confirm).getByRole("button", { name: action });
    fireEvent.click(button);
    fireEvent.click(button);
    await waitFor(() => expect(sent()).toHaveLength(1));
    expect(button).toBeDisabled();
    expect(within(confirm).getByRole("button", { name: "Cancel" })).toBeDisabled();
    // Neither Escape nor a third click while it is out reads as a cancel or sends again.
    fireEvent.keyDown(confirm, { key: "Escape" });
    fireEvent.click(button);
    await flushPending();
    expect(screen.getByRole("dialog", { name: title })).toBe(confirm);
    await release();
    await waitFor(() => expect(screen.queryByRole("dialog", { name: title })).not.toBeInTheDocument());
    expect(sent()).toHaveLength(1);
    expect(toastSuccess).toHaveBeenCalledTimes(1);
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

  it("beside a delivery whose signing key is gone, the row says to delete the webhook and register it again", async () => {
    ledger["w-1"] = [
      delivery({ id: "d-2", event_id: "evt-2", status: "failed", attempts: 0, response_status: null, last_error: "signing key not found", delivered_at: null }),
      delivery({ id: "d-1", event_id: "evt-1", status: "failed", attempts: 0, response_status: null, last_error: "signing key unavailable", delivered_at: null }),
    ];
    renderPage();
    const dialog = await openDeliveries();
    const table = await within(dialog).findByRole("table");
    const lastErrors = within(table)
      .getAllByRole("row")
      .slice(1)
      .map((r) => within(r).getAllByRole("cell")[4].textContent);
    expect(lastErrors).toEqual([
      "signing key not foundIts signing key is gone: delete this webhook and register it again.",
      "signing key unavailable",
    ]);
  });

  it("an empty ledger shows the empty state", async () => {
    renderPage();
    const dialog = await openDeliveries();
    expect(await within(dialog).findByText("No deliveries yet")).toBeInTheDocument();
    expect(within(dialog).queryByRole("table")).not.toBeInTheDocument();
  });

  it("a read answered 404 shows the server's reason and refetches the list, so the stale row goes", async () => {
    renderPage();
    await screen.findByRole("cell", { name: "billing-receiver" });
    // Another admin deletes it; this page still lists it.
    webhooks = [];
    ledger["w-1"] = HttpResponse.json({ detail: "Webhook not found" }, { status: 404 });
    const dialog = await openDeliveries();
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Could not load deliveries. Webhook not found");
    expect(await screen.findByText("No webhooks yet")).toBeInTheDocument();
    // The ledger is read once: the 404 starts no further reads of it.
    await flushPending();
    expect(deliveryReads).toHaveLength(1);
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
    await waitFor(() => expect(errorToasts()).toEqual([LATE_TOAST]));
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
