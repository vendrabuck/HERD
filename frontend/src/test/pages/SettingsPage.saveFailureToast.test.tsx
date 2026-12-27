import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import toast, { Toaster } from "react-hot-toast";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { createQueryClient } from "@/lib/createQueryClient";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import { SettingsPage } from "@/pages/SettingsPage";
import { server } from "../mocks/server";

// The REAL react-hot-toast Toaster (SettingsPage.test.tsx mocks it): how long the message of
// a save with no usable answer is on screen, and where (INTEG-UI-5).

// jsdom has no matchMedia; react-hot-toast reads prefers-reduced-motion
// through it while positioning a toast (the same stub as App.test.tsx).
beforeAll(() => {
  vi.stubGlobal(
    "matchMedia",
    (query: string) =>
      ({
        matches: false,
        media: query,
        onchange: null,
        addListener: () => {},
        removeListener: () => {},
        addEventListener: () => {},
        removeEventListener: () => {},
        dispatchEvent: () => false,
      }) as MediaQueryList,
  );
});

afterAll(() => {
  vi.unstubAllGlobals();
});

const PREFERENCES = "/api/notifications/notifications/preferences";
const ANSWER_LOST =
  "No usable answer came back, so your changes may or may not have been saved. Check your choices in Settings, then save again.";

const unreachable = () => HttpResponse.json({ detail: "user-profile unreachable" }, { status: 503 });

describe("SettingsPage: the message of a save with no usable answer", () => {
  let stored: { channels: Record<string, boolean>; events: Record<string, boolean> };
  let sent: unknown[];
  let answer: () => Response | Promise<Response>;
  let showPage: (name: "settings" | "other") => void;

  beforeEach(async () => {
    stored = { channels: { in_app: true, email: false }, events: {} };
    sent = [];
    answer = unreachable;
    server.use(
      http.get(PREFERENCES, () => HttpResponse.json(stored)),
      http.put(PREFERENCES, async ({ request }) => {
        sent.push(await request.json());
        return answer();
      }),
    );
    const client = createQueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const app = (name: "settings" | "other") => (
      <QueryClientProvider client={client}>
        {name === "settings" ? <SettingsPage /> : <p>Another page</p>}
        <Toaster />
      </QueryClientProvider>
    );
    const view = render(app("settings"));
    showPage = (name) => view.rerender(app(name));
    await screen.findByRole("button", { name: "Save" });
  });

  afterEach(() => {
    act(() => toast.remove());
  });

  const clickSave = () => fireEvent.click(screen.getByRole("button", { name: "Save" }));
  const message = () => screen.queryByText(ANSWER_LOST);
  const statusOf = (text: HTMLElement) => text.closest('[role="status"]') as HTMLElement;

  function heldAnswer() {
    let release!: (response: Response) => void;
    const held = new Promise<Response>((resolve) => (release = resolve));
    answer = () => held;
    return release;
  }

  it("stays, once, until its Dismiss button closes it", async () => {
    fireEvent.click(screen.getByLabelText("Email"));
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      clickSave();
      await vi.waitFor(() => expect(message()).toBeInTheDocument());
      // The timeout marks a toast dismissed; its removal runs in the second advance.
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      await act(() => vi.advanceTimersByTimeAsync(5_000));
      const status = statusOf(screen.getByText(ANSWER_LOST));
      expect(status).toHaveAttribute("aria-live", "polite");
      fireEvent.click(within(status).getByRole("button", { name: "Dismiss" }));
      await act(() => vi.advanceTimersByTimeAsync(5_000));
      expect(message()).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("goes when Save is pressed again, and a second failure is a new message, not the old one", async () => {
    clickSave();
    const first = statusOf(await screen.findByText(ANSWER_LOST));
    const release = heldAnswer();
    clickSave();
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(message()).not.toBeInTheDocument();
    release(unreachable());
    // A live region reads out an element that is added, not one whose text stays the same.
    const second = statusOf(await screen.findByText(ANSWER_LOST));
    expect(second).not.toBe(first);
    expect(first).not.toBeInTheDocument();
  });

  it.each([
    ["stored", () => HttpResponse.json(stored), "Preferences saved"],
    ["refused", () => HttpResponse.json({ detail: "too large" }, { status: 413 }), "too large"],
  ])("does not stand beside the next save's outcome: %s", async (_how, next, text) => {
    clickSave();
    await screen.findByText(ANSWER_LOST);
    answer = next;
    clickSave();
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(message()).not.toBeInTheDocument();
  });

  it("goes when the page is left", async () => {
    clickSave();
    await screen.findByText(ANSWER_LOST);
    showPage("other");
    await waitFor(() => expect(message()).not.toBeInTheDocument());
  });

  it("goes alone: a message another page left on screen stays", async () => {
    act(() => {
      toastErrorUntilDismissed("The group may have been deleted.");
    });
    clickSave();
    await screen.findByText(ANSWER_LOST);
    answer = () => HttpResponse.json(stored);
    clickSave();
    await screen.findByText("Preferences saved");
    expect(message()).not.toBeInTheDocument();
    showPage("other");
    await screen.findByText("Another page");
    expect(screen.getByText("The group may have been deleted.")).toBeInTheDocument();
  });

  it("of a save that fails after the page was left shows there, and is true back in Settings", async () => {
    const release = heldAnswer();
    fireEvent.click(screen.getByLabelText("Email"));
    clickSave();
    await waitFor(() => expect(sent).toHaveLength(1));
    showPage("other");
    release(unreachable());
    expect(await screen.findByText(ANSWER_LOST)).toBeInTheDocument();
    expect(screen.getByText("Another page")).toBeInTheDocument();

    // Never stored: the choice is gone, so it is made again, and then saved.
    showPage("settings");
    expect(await screen.findByLabelText("Email")).not.toBeChecked();
    expect(message()).toBeInTheDocument();
    answer = () => {
      stored = { ...stored, channels: { ...stored.channels, email: true } };
      return HttpResponse.json(stored);
    };
    fireEvent.click(screen.getByLabelText("Email"));
    clickSave();
    expect(await screen.findByText("Preferences saved")).toBeInTheDocument();
    expect(message()).not.toBeInTheDocument();
    expect(sent).toEqual([
      { channels: { email: true }, events: {} },
      { channels: { email: true }, events: {} },
    ]);
  });
});
