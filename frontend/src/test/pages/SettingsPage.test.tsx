import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider, onlineManager } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";

const { toastError, toastKept, toastSuccess } = vi.hoisted(() => ({
  toastError: vi.fn(),
  // An error that stays until it is dismissed.
  toastKept: vi.fn(),
  toastSuccess: vi.fn(),
}));

vi.mock("react-hot-toast", () => ({
  default: { error: toastError, success: toastSuccess, remove: () => {} },
}));

vi.mock("@/lib/toastUntilDismissed", () => ({
  toastErrorUntilDismissed: (text: string) => toastKept(text),
}));

import { fakeJwt } from "../fixtures/jwt";
import { server } from "../mocks/server";
import { PREFERENCES_TIMEOUT_MS } from "@/api/userProfile";
import { SettingsPage } from "@/pages/SettingsPage";
import { useAuthStore } from "@/stores/authStore";
import type { User } from "@/types/auth.types";

function renderWithProviders(node: ReactNode, client?: QueryClient) {
  const qc =
    client ??
    createQueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
  return render(<QueryClientProvider client={qc}>{node}</QueryClientProvider>);
}

const ME: User = {
  id: "me-1",
  email: "ada@login.example.com",
  username: "ada",
  full_name: "Ada Lovelace",
  contact_email: null,
  phone: "555 0100",
  is_active: true,
  role: "user",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

const DEFAULT_PREFS = {
  channels: { in_app: true },
  events: {
    "reservation.created": true,
    "reservation.updated": false,
    "reservation.cancelled": true,
    "reservation.completed": true,
  },
};

const SAVE_ANSWER_LOST =
  "No usable answer came back, so your changes may or may not have been saved. Check your choices in Settings, then save again.";

beforeEach(() => {
  toastError.mockClear();
  toastKept.mockClear();
  toastSuccess.mockClear();
  useAuthStore.setState({ isAuthenticated: false, user: null });
});

describe("SettingsPage", () => {
  it("shows a loading state then renders all event toggles", async () => {
    server.use(
      http.get("/api/notifications/notifications/preferences", () =>
        HttpResponse.json(DEFAULT_PREFS),
      ),
    );
    renderWithProviders(<SettingsPage />);
    expect(screen.getByText(/Loading preferences/i)).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByText("Notifications")).toBeInTheDocument(),
    );
    expect(screen.getByText("Reservation confirmed")).toBeInTheDocument();
    expect(screen.getByText("Reservation updated")).toBeInTheDocument();
    expect(screen.getByText("Reservation cancelled")).toBeInTheDocument();
    expect(screen.getByText("Reservation completed")).toBeInTheDocument();
    expect(screen.getByText("Reservation expiring soon")).toBeInTheDocument();
    expect(screen.getByText("Reservation failed")).toBeInTheDocument();
    expect(screen.getByText("Wiring not set up")).toBeInTheDocument();
    expect(screen.getByText("Device health changes")).toBeInTheDocument();
  });

  it("renders inside its own scroll container, Save included (#1260)", async () => {
    // AppLayout clips the Outlet (flex-1 overflow-hidden), so the page's
    // outermost element must scroll or the Notifications Save button below
    // the fold cannot be reached.
    server.use(
      http.get("/api/notifications/notifications/preferences", () =>
        HttpResponse.json(DEFAULT_PREFS),
      ),
    );
    const { container } = renderWithProviders(<SettingsPage />);
    const save = await screen.findByRole("button", { name: "Save" });
    const outer = container.firstElementChild as HTMLElement;
    expect(outer).toHaveClass("h-full", "overflow-y-auto");
    expect(outer).toContainElement(save);
    expect(outer).toContainElement(screen.getByRole("heading", { name: "Settings", level: 1 }));
  });

  it("shows the failed event on by default and sends an opt-out explicitly", async () => {
    // Issue #1077: DEFAULT_PREFS predates reservation.failed, so the toggle
    // starts checked; unchecking it must send the key as false.
    let captured: unknown = null;
    server.use(
      http.get("/api/notifications/notifications/preferences", () =>
        HttpResponse.json(DEFAULT_PREFS),
      ),
      http.put(
        "/api/notifications/notifications/preferences",
        async ({ request }) => {
          const body = await request.json();
          captured = body;
          return HttpResponse.json(body);
        },
      ),
    );
    renderWithProviders(<SettingsPage />);
    await waitFor(() =>
      expect(screen.getByText("Notifications")).toBeInTheDocument(),
    );
    const failed = screen.getByLabelText("Reservation failed") as HTMLInputElement;
    expect(failed.checked).toBe(true);
    fireEvent.click(failed);
    expect(failed.checked).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(toastSuccess).toHaveBeenCalledWith("Preferences saved"),
    );
    const body = captured as { events: Record<string, boolean> };
    expect(body.events["reservation.failed"]).toBe(false);
  });

  it("shows the wiring refusal event on by default and sends an opt-out explicitly", async () => {
    // RES-FORK-23: DEFAULT_PREFS predates reservation.wiring_refused, so the
    // toggle starts checked; unchecking it must send the key as false.
    let captured: unknown = null;
    server.use(
      http.get("/api/notifications/notifications/preferences", () =>
        HttpResponse.json(DEFAULT_PREFS),
      ),
      http.put(
        "/api/notifications/notifications/preferences",
        async ({ request }) => {
          const body = await request.json();
          captured = body;
          return HttpResponse.json(body);
        },
      ),
    );
    renderWithProviders(<SettingsPage />);
    await waitFor(() =>
      expect(screen.getByText("Notifications")).toBeInTheDocument(),
    );
    const refused = screen.getByLabelText("Wiring not set up") as HTMLInputElement;
    expect(refused.checked).toBe(true);
    fireEvent.click(refused);
    expect(refused.checked).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(toastSuccess).toHaveBeenCalledWith("Preferences saved"),
    );
    const body = captured as { events: Record<string, boolean> };
    expect(body.events["reservation.wiring_refused"]).toBe(false);
  });

  it("toggling the device health event sends device.health_transition in the payload", async () => {
    let captured: unknown = null;
    server.use(
      http.get("/api/notifications/notifications/preferences", () =>
        HttpResponse.json(DEFAULT_PREFS),
      ),
      http.put(
        "/api/notifications/notifications/preferences",
        async ({ request }) => {
          const body = await request.json();
          captured = body;
          return HttpResponse.json(body);
        },
      ),
    );
    renderWithProviders(<SettingsPage />);
    await waitFor(() =>
      expect(screen.getByText("Notifications")).toBeInTheDocument(),
    );

    // The prefs payload omits device.health_transition, so the component
    // defaults it on; toggling it off must send the key explicitly.
    const health = screen.getByLabelText("Device health changes") as HTMLInputElement;
    expect(health.checked).toBe(true);
    fireEvent.click(health);
    expect(health.checked).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(toastSuccess).toHaveBeenCalledWith("Preferences saved"),
    );
    const body = captured as { events: Record<string, boolean> };
    expect(body.events["device.health_transition"]).toBe(false);
  });

  it("renders outbound channel toggles defaulting off", async () => {
    server.use(
      http.get("/api/notifications/notifications/preferences", () =>
        HttpResponse.json(DEFAULT_PREFS),
      ),
    );
    renderWithProviders(<SettingsPage />);
    await waitFor(() =>
      expect(screen.getByText("Notifications")).toBeInTheDocument(),
    );
    const email = screen.getByLabelText("Email") as HTMLInputElement;
    const chat = screen.getByLabelText("Chat") as HTMLInputElement;
    const webhook = screen.getByLabelText("Webhook") as HTMLInputElement;
    // Prefs payload omits outbound channels, so the component defaults them off.
    expect(email.checked).toBe(false);
    expect(chat.checked).toBe(false);
    expect(webhook.checked).toBe(false);
  });

  it("enabling an outbound channel sends it in the save payload", async () => {
    let captured: unknown = null;
    server.use(
      http.get("/api/notifications/notifications/preferences", () =>
        HttpResponse.json(DEFAULT_PREFS),
      ),
      http.put(
        "/api/notifications/notifications/preferences",
        async ({ request }) => {
          const body = await request.json();
          captured = body;
          return HttpResponse.json(body);
        },
      ),
    );
    renderWithProviders(<SettingsPage />);
    await waitFor(() =>
      expect(screen.getByText("Notifications")).toBeInTheDocument(),
    );
    const email = screen.getByLabelText("Email") as HTMLInputElement;
    fireEvent.click(email);
    expect(email.checked).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(toastSuccess).toHaveBeenCalledWith("Preferences saved"),
    );
    expect(captured).toEqual({ channels: { email: true }, events: {} });
  });

  it("toggling and saving sends the new payload to the API", async () => {
    let captured: unknown = null;
    server.use(
      http.get("/api/notifications/notifications/preferences", () =>
        HttpResponse.json(DEFAULT_PREFS),
      ),
      http.put(
        "/api/notifications/notifications/preferences",
        async ({ request }) => {
          const body = await request.json();
          captured = body;
          return HttpResponse.json(body);
        },
      ),
    );
    renderWithProviders(<SettingsPage />);
    await waitFor(() =>
      expect(screen.getByText("Notifications")).toBeInTheDocument(),
    );

    // Reflect the in_app checkbox starting checked
    const inAppCheckbox = screen.getByLabelText(
      "Show in-app notifications",
    ) as HTMLInputElement;
    expect(inAppCheckbox.checked).toBe(true);
    fireEvent.click(inAppCheckbox);
    expect(inAppCheckbox.checked).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(toastSuccess).toHaveBeenCalledWith("Preferences saved"),
    );
    expect(captured).toEqual({ channels: { in_app: false }, events: {} });
  });

  it("toasts an error when the save call fails", async () => {
    server.use(
      http.get("/api/notifications/notifications/preferences", () =>
        HttpResponse.json(DEFAULT_PREFS),
      ),
      http.put("/api/notifications/notifications/preferences", () =>
        HttpResponse.json({ detail: "boom" }, { status: 500 }),
      ),
    );
    renderWithProviders(<SettingsPage />);
    await waitFor(() =>
      expect(screen.getByText("Notifications")).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(toastKept).toHaveBeenCalledWith(SAVE_ANSWER_LOST),
    );
  });
});

// Issue #2385: a save names the switches changed on this page and no others, so what
// another tab stored since the page read them stays.
describe("SettingsPage saves only the switches that were changed", () => {
  type Switches = { channels: Record<string, boolean>; events: Record<string, boolean> };
  let stored: Switches;
  let sent: Switches[];
  // What the next saves answer instead of storing what they name.
  let refuse: (() => Response) | null;
  let client: QueryClient;
  let view: ReturnType<typeof render>;

  // The service's side: a save is merged switch by switch, and answers what is stored.
  const storeFromAnotherTab = (body: Partial<Switches>) => {
    stored = {
      channels: { ...stored.channels, ...body.channels },
      events: { ...stored.events, ...body.events },
    };
  };

  beforeEach(async () => {
    stored = {
      channels: { in_app: true, email: false, chat: false, webhook: false },
      events: { "reservation.created": true, "reservation.updated": false },
    };
    sent = [];
    refuse = null;
    server.use(
      http.get("/api/notifications/notifications/preferences", () => HttpResponse.json(stored)),
      http.put("/api/notifications/notifications/preferences", async ({ request }) => {
        const body = (await request.json()) as Switches;
        sent.push(body);
        if (refuse) return refuse();
        storeFromAnotherTab(body);
        return HttpResponse.json(stored);
      }),
    );
    client = createQueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    view = renderWithProviders(<SettingsPage />, client);
    await screen.findByRole("button", { name: "Save" });
  });

  const click = (label: string) => fireEvent.click(screen.getByLabelText(label));
  const save = async (said: typeof toastSuccess = toastSuccess) => {
    said.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(said).toHaveBeenCalledTimes(1));
    await screen.findByRole("button", { name: "Save" });
  };
  // The page hears of a new answer a turn after the cache holds it.
  const aTurnLater = () => act(() => new Promise<void>((resolve) => setTimeout(resolve)));
  const readAgain = async () => {
    await client.refetchQueries({ queryKey: ["notifications", "preferences"] });
    await aTurnLater();
  };

  it.each<[string, string[], Switches]>([
    ["a channel", ["Email"], { channels: { email: true }, events: {} }],
    ["an event", ["Reservation updated"], { channels: {}, events: { "reservation.updated": true } }],
    [
      "an event with nothing stored",
      ["Reservation failed"],
      { channels: {}, events: { "reservation.failed": false } },
    ],
    [
      "a channel and two events",
      ["Show in-app notifications", "Reservation confirmed", "Device health changes"],
      {
        channels: { in_app: false },
        events: { "reservation.created": false, "device.health_transition": false },
      },
    ],
    ["a channel set and set back", ["Email", "Email"], { channels: {}, events: {} }],
    ["an event set and set back", ["Reservation failed", "Reservation failed"], { channels: {}, events: {} }],
    [
      "one switch changed and another set back",
      ["Chat", "Webhook", "Chat"],
      { channels: { webhook: true }, events: {} },
    ],
    ["nothing", [], { channels: {}, events: {} }],
  ])("%s", async (_what, labels, body) => {
    labels.forEach(click);
    await save();
    expect(sent).toEqual([body]);
  });

  it("keeps, and then shows, what another tab stored, and never sends a saved change again", async () => {
    storeFromAnotherTab({ channels: { email: true }, events: { "reservation.created": false } });
    click("Chat");
    expect(screen.getByLabelText("Email")).not.toBeChecked();
    await save();
    expect(stored.channels).toEqual({ in_app: true, email: true, chat: true, webhook: false });
    expect(screen.getByLabelText("Email")).toBeChecked();
    expect(screen.getByLabelText("Reservation confirmed")).not.toBeChecked();

    // The other tab changes the switch this page saved; the page's next save leaves it.
    storeFromAnotherTab({ channels: { chat: false } });
    click("Reservation updated");
    await save();
    expect(sent.at(-1)).toEqual({ channels: {}, events: { "reservation.updated": true } });
    expect(screen.getByLabelText("Chat")).not.toBeChecked();
    expect(screen.getByLabelText("Reservation updated")).toBeChecked();
  });

  it("shows what a save answers, when that is not what it sent, and has nothing left to save", async () => {
    // Another tab's save was stored between this one and its answer.
    server.use(
      http.put(
        "/api/notifications/notifications/preferences",
        async ({ request }) => {
          sent.push((await request.json()) as Switches);
          return HttpResponse.json(stored);
        },
        { once: true },
      ),
    );
    click("Email");
    await save();
    expect(screen.getByLabelText("Email")).not.toBeChecked();
    await save();
    expect(sent).toEqual([
      { channels: { email: true }, events: {} },
      { channels: {}, events: {} },
    ]);
  });

  it("keeps a change whose save failed, and sends the same change when tried again", async () => {
    click("Email");
    refuse = () => HttpResponse.json({ detail: "user-profile unreachable" }, { status: 503 });
    await save(toastKept);
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Email")).toBeChecked();
    refuse = null;
    await save();
    expect(sent).toEqual([
      { channels: { email: true }, events: {} },
      { channels: { email: true }, events: {} },
    ]);
  });

  it("reads the settings again after a failed save, which may have been stored", async () => {
    click("Email");
    refuse = () => {
      storeFromAnotherTab({ channels: { email: true } });
      return HttpResponse.json({ detail: "user-profile unreachable" }, { status: 503 });
    };
    await save(toastKept);
    await waitFor(() =>
      expect(client.getQueryData(["notifications", "preferences"])).toEqual(stored),
    );
    await aTurnLater();
    // Set back by hand: a change now, since the save was stored after all.
    refuse = null;
    click("Email");
    await save();
    expect(sent.at(-1)).toEqual({ channels: { email: false }, events: {} });
  });

  it("a failed save says so and frees the switches while the read after it is still out", async () => {
    let answer!: () => void;
    const held = new Promise<void>((resolve) => (answer = resolve));
    let reads = 0;
    server.use(
      http.get("/api/notifications/notifications/preferences", async () => {
        reads += 1;
        await held;
        return HttpResponse.json(stored);
      }),
    );
    click("Email");
    refuse = () => HttpResponse.json({ detail: "user-profile unreachable" }, { status: 503 });
    await save(toastKept);
    await waitFor(() => expect(reads).toBe(1));
    expect(client.isFetching()).toBeGreaterThan(0);
    expect(screen.getByLabelText("Email")).toBeEnabled();
    answer();
    await aTurnLater();
  });

  it("does not send a choice that another tab stored as well", async () => {
    click("Email");
    storeFromAnotherTab({ channels: { email: true } });
    await readAgain();
    storeFromAnotherTab({ channels: { email: false } });
    await save();
    expect(sent).toEqual([{ channels: {}, events: {} }]);
    expect(screen.getByLabelText("Email")).not.toBeChecked();
  });

  // The page reads the change back as stored, by another tab's save or by its own save whose
  // answer was lost. From then on it is not this page's change (INTEG-UI-5).
  it.each([
    ["another tab stored it", async () => storeFromAnotherTab({ channels: { email: true } })],
    [
      "this page's own save stored it and failed to say so",
      async () => {
        refuse = () => {
          storeFromAnotherTab({ channels: { email: true } });
          return HttpResponse.json({ detail: "user-profile unreachable" }, { status: 503 });
        };
        await save(toastKept);
        refuse = null;
      },
    ],
  ])("a change read back as stored is over: %s, then turned it off", async (_how, storeIt) => {
    click("Email");
    await storeIt();
    await readAgain();
    expect(screen.getByLabelText("Email")).toBeChecked();
    storeFromAnotherTab({ channels: { email: false } });
    await readAgain();
    expect(screen.getByLabelText("Email")).not.toBeChecked();
    click("Chat");
    await save();
    expect(sent.at(-1)).toEqual({ channels: { chat: true }, events: {} });
    expect(stored.channels).toEqual({ in_app: true, email: false, chat: true, webhook: false });
  });

  it("keeps a change over reads that show the other value, whatever else they bring", async () => {
    click("Email");
    storeFromAnotherTab({ channels: { chat: true } });
    await readAgain();
    storeFromAnotherTab({ channels: { chat: false } });
    await readAgain();
    expect(screen.getByLabelText("Email")).toBeChecked();
    await save();
    expect(sent).toEqual([{ channels: { email: true }, events: {} }]);
  });

  it("keeps a change over an answer the page cannot use", async () => {
    // Read as a settings object, the web app's HTML would show every switch at its default,
    // and "Reservation updated" on is one.
    click("Reservation updated");
    server.use(
      http.get(
        "/api/notifications/notifications/preferences",
        () => HttpResponse.json(["not", "settings"]),
        { once: true },
      ),
    );
    await readAgain();
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load your notification preferences.");
    await readAgain();
    expect(await screen.findByLabelText("Reservation updated")).toBeChecked();
    await save();
    expect(sent).toEqual([{ channels: {}, events: { "reservation.updated": true } }]);
  });

  it("drops the unsaved changes when the page is left", async () => {
    click("Email");
    view.unmount();
    renderWithProviders(<SettingsPage />, client);
    expect(await screen.findByLabelText("Email")).not.toBeChecked();
    await save();
    expect(sent).toEqual([{ channels: {}, events: {} }]);
  });

  it("does not send a switch set and set back, whatever another tab stores after", async () => {
    click("Email");
    click("Email");
    storeFromAnotherTab({ channels: { email: true } });
    await readAgain();
    expect(screen.getByLabelText("Email")).toBeChecked();
    await save();
    expect(sent).toEqual([{ channels: {}, events: {} }]);
  });

  it("holds every switch while a save is out", async () => {
    let answer!: () => void;
    const held = new Promise<void>((resolve) => (answer = resolve));
    server.use(
      http.put("/api/notifications/notifications/preferences", async () => {
        await held;
        return HttpResponse.json(stored);
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("button", { name: "Saving..." })).toBeDisabled();
    const switches = screen.getAllByRole("checkbox");
    expect(switches).toHaveLength(12);
    switches.forEach((box) => expect(box).toBeDisabled());
    answer();
    await screen.findByRole("button", { name: "Save" });
    switches.forEach((box) => expect(box).toBeEnabled());
  });

  it.each([
    [
      "refused with a reason",
      () => HttpResponse.json({ detail: "too large to store" }, { status: 413 }),
      "too large to store",
    ],
    ["refused with none", () => HttpResponse.json({}, { status: 400 }), "Failed to save preferences"],
    // Notifications answers this one also after user-profile stored the save.
    [
      "answered 503",
      () => HttpResponse.json({ detail: "user-profile unreachable" }, { status: 503 }),
      SAVE_ANSWER_LOST,
    ],
    ["cut off", () => HttpResponse.error(), SAVE_ANSWER_LOST],
  ])("a save that is %s says what is known, and keeps its change", async (_how, answer, text) => {
    click("Email");
    refuse = answer;
    // A refusal is known to have stored nothing; the other text stays until it is dismissed.
    const said = text === SAVE_ANSWER_LOST ? toastKept : toastError;
    await save(said);
    expect(said).toHaveBeenCalledExactlyOnceWith(text);
    expect(said === toastKept ? toastError : toastKept).not.toHaveBeenCalled();
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Email")).toBeEnabled();
    expect(screen.getByLabelText("Email")).toBeChecked();
  });

  it("gives up a save with no answer after the bound, and follows what is stored from then on", async () => {
    server.use(
      http.put(
        "/api/notifications/notifications/preferences",
        async ({ request }) => {
          sent.push((await request.json()) as Switches);
          return new Promise<never>(() => {});
        },
        { once: true },
      ),
    );
    click("Email");
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await act(() => vi.advanceTimersByTimeAsync(PREFERENCES_TIMEOUT_MS - 1000));
      expect(toastKept).not.toHaveBeenCalled();
      expect(screen.getByLabelText("Email")).toBeDisabled();
      // Stored after all, and its answer still out when the bound passes.
      storeFromAnotherTab({ channels: { email: true } });
      await act(() => vi.advanceTimersByTimeAsync(1000));
      // The page hears of the outcome a turn later.
      await act(() => vi.advanceTimersByTimeAsync(100));
    } finally {
      vi.useRealTimers();
    }
    expect(toastKept).toHaveBeenCalledExactlyOnceWith(SAVE_ANSWER_LOST);
    expect(screen.getByLabelText("Email")).toBeEnabled();
    expect(screen.getByLabelText("Email")).toBeChecked();
    await waitFor(() =>
      expect(client.getQueryData(["notifications", "preferences"])).toEqual(stored),
    );
    // Another tab takes it back. "Save again" then does not undo that.
    storeFromAnotherTab({ channels: { email: false } });
    await readAgain();
    expect(screen.getByLabelText("Email")).not.toBeChecked();
    await save();
    expect(sent).toEqual([
      { channels: { email: true }, events: {} },
      { channels: {}, events: {} },
    ]);
  });

  it("gives up a save that waits on a token refresh at the same bound", async () => {
    useAuthStore.getState().setTokens(fakeJwt("ada", 1), "refresh-1");
    let refreshes = 0;
    let answerRefresh!: () => void;
    const refreshed = new Promise<void>((resolve) => (answerRefresh = resolve));
    server.use(
      http.post("/api/auth/refresh", async () => {
        refreshes += 1;
        await refreshed;
        return HttpResponse.json({ access_token: fakeJwt("ada", 2), refresh_token: "refresh-2" });
      }),
    );
    let expire!: () => void;
    const held = new Promise<void>((resolve) => (expire = resolve));
    server.use(
      http.put("/api/notifications/notifications/preferences", async ({ request }) => {
        sent.push((await request.json()) as Switches);
        await held;
        return HttpResponse.json({ detail: "Token expired" }, { status: 401 });
      }),
    );
    click("Email");
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await vi.waitFor(() => expect(sent).toHaveLength(1));
      await act(() => vi.advanceTimersByTimeAsync(PREFERENCES_TIMEOUT_MS - 5000));
      expire();
      await vi.waitFor(() => expect(refreshes).toBe(1));
      expect(screen.getByLabelText("Email")).toBeDisabled();
      // The refresh has a limit of its own, which starts here and ends later.
      await act(() => vi.advanceTimersByTimeAsync(5100));
      expect(screen.getByLabelText("Email")).toBeEnabled();
      expect(screen.getByLabelText("Email")).toBeChecked();
      // A token that comes after the save was given up does not send it again.
      answerRefresh();
      await vi.waitFor(() => expect(useAuthStore.getState().accessToken).toBe(fakeJwt("ada", 2)));
      await act(() => vi.advanceTimersByTimeAsync(100));
    } finally {
      vi.useRealTimers();
      useAuthStore.getState().clearAuth();
    }
    expect(sent).toHaveLength(1);
  });

  it("a save made offline fails at once and is never sent later", async () => {
    // The browser fails a request made offline; what is counted here is a request made later.
    refuse = () => HttpResponse.error();
    click("Email");
    onlineManager.setOnline(false);
    try {
      await save(toastKept);
      expect(toastKept).toHaveBeenCalledWith(SAVE_ANSWER_LOST);
      sent = [];
      refuse = null;
    } finally {
      onlineManager.setOnline(true);
    }
    await readAgain();
    expect(sent).toEqual([]);
    expect(screen.getByLabelText("Email")).toBeEnabled();
    expect(screen.getByLabelText("Email")).toBeChecked();
  });

  it("a read answered before the save does not replace what the save stored", async () => {
    const old = stored;
    let answer!: () => void;
    const held = new Promise<void>((resolve) => (answer = resolve));
    let reads = 0;
    server.use(
      http.get("/api/notifications/notifications/preferences", async () => {
        reads += 1;
        await held;
        return HttpResponse.json(old);
      }),
    );
    act(() => void client.invalidateQueries({ queryKey: ["notifications"] }));
    await waitFor(() => expect(reads).toBe(1));
    click("Email");
    await save();
    answer();
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(screen.getByLabelText("Email")).toBeChecked();
    expect(client.getQueryData(["notifications", "preferences"])).toEqual(stored);
  });
});

// Issue #1252: the Profile section above Notifications.
describe("SettingsPage profile section", () => {
  function profileHandlers(onPatch?: (body: unknown) => Response | Promise<Response>) {
    useAuthStore.setState({ isAuthenticated: true, accessToken: "t" });
    server.use(
      http.get("/api/notifications/notifications/preferences", () =>
        HttpResponse.json(DEFAULT_PREFS),
      ),
      http.get("/api/auth/me", () => HttpResponse.json(ME)),
      http.patch("/api/auth/me/profile", async ({ request }) => {
        const body = await request.json();
        return onPatch
          ? onPatch(body)
          : HttpResponse.json({ ...ME, ...(body as object), updated_at: "2026-02-02T00:00:00Z" });
      }),
    );
  }

  it("prefills the editable fields and shows the login identity read-only", async () => {
    profileHandlers();
    renderWithProviders(<SettingsPage />);
    const name = (await screen.findByLabelText("Name")) as HTMLInputElement;
    expect(name.value).toBe("Ada Lovelace");
    expect((screen.getByLabelText("Contact email") as HTMLInputElement).value).toBe("");
    expect((screen.getByLabelText("Phone") as HTMLInputElement).value).toBe("555 0100");
    expect(screen.getByText("ada@login.example.com")).toBeInTheDocument();
    expect(screen.getByText("ada")).toBeInTheDocument();
    // Login email and username are not inputs.
    expect(screen.queryByDisplayValue("ada@login.example.com")).not.toBeInTheDocument();
    expect(
      screen.getByText("Where email notifications go. Leave blank to use the sign-in email."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Stored and shown only. HERD does not call or text this number."),
    ).toBeInTheDocument();
  });

  it("disables Save profile until a field changes and while the name is blank", async () => {
    profileHandlers();
    renderWithProviders(<SettingsPage />);
    const name = await screen.findByLabelText("Name");
    const save = screen.getByRole("button", { name: "Save profile" });
    expect(save).toBeDisabled();
    fireEvent.change(name, { target: { value: "   " } });
    expect(save).toBeDisabled();
    expect(screen.getByText("Name is required.")).toBeInTheDocument();
    fireEvent.change(name, { target: { value: "Countess Ada" } });
    expect(save).toBeEnabled();
  });

  it("PATCHes only the changed fields and refreshes the cached current user", async () => {
    let captured: unknown = null;
    profileHandlers((body) => {
      captured = body;
      return HttpResponse.json({
        ...ME,
        full_name: "Countess Ada",
        contact_email: "ada@mail.example.com",
        updated_at: "2026-02-02T00:00:00Z",
      });
    });
    const client = createQueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    renderWithProviders(<SettingsPage />, client);
    fireEvent.change(await screen.findByLabelText("Name"), {
      target: { value: " Countess Ada " },
    });
    fireEvent.change(screen.getByLabelText("Contact email"), {
      target: { value: "ada@mail.example.com" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save profile" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Profile saved"));
    expect(captured).toEqual({ full_name: "Countess Ada", contact_email: "ada@mail.example.com" });
    expect(client.getQueryData<User>(["currentUser"])?.full_name).toBe("Countess Ada");
    // The form remounts with the saved values as its new baseline.
    await waitFor(() =>
      expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Countess Ada"),
    );
    expect(screen.getByRole("button", { name: "Save profile" })).toBeDisabled();
  });

  it("sends a cleared phone as null", async () => {
    let captured: unknown = null;
    profileHandlers((body) => {
      captured = body;
      return HttpResponse.json({ ...ME, phone: null });
    });
    renderWithProviders(<SettingsPage />);
    fireEvent.change(await screen.findByLabelText("Phone"), { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "Save profile" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Profile saved"));
    expect(captured).toEqual({ phone: null });
  });

  it("toasts a 422 per field through profileSaveErrorText", async () => {
    profileHandlers(() =>
      HttpResponse.json(
        {
          detail: [
            {
              type: "string_pattern_mismatch",
              loc: ["body", "phone"],
              msg: "String should match pattern '^[0-9 +()-]*[0-9][0-9 +()-]*$'",
            },
          ],
        },
        { status: 422 },
      ),
    );
    renderWithProviders(<SettingsPage />);
    fireEvent.change(await screen.findByLabelText("Phone"), { target: { value: "call me" } });
    fireEvent.click(screen.getByRole("button", { name: "Save profile" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Phone may contain only digits, spaces, +, -, (, and ), with at least one digit",
      ),
    );
    expect(toastSuccess).not.toHaveBeenCalled();
  });
});
