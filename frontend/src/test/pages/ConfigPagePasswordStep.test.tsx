// OPS-CONFIG-18: while the config password is one nobody chose, the page shows the step
// that changes it, however the page was reached; with a session and no answer yet it
// shows neither step. OPS-CONFIG-40: the page goes on with the token a change answers.
import { http, HttpResponse } from "msw";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { Link, MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { toastError, toastSuccess } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({ default: { error: toastError, success: toastSuccess } }));

import { server } from "../mocks/server";
import { createQueryClient } from "@/lib/createQueryClient";
import { CONFIG_CHANGE_FIRST_DETAIL } from "@/lib/errors";
import { ConfigPage } from "@/pages/ConfigPage";
import { useConfigStore } from "@/stores/configStore";

type Status = { configured: boolean; password_changed: boolean };
const VALUE = "ldaps://dir.example";

/** The config service: `changed` is its stored flag, `token` the one session it holds. */
function service({ changed }: { changed: boolean }) {
  const state = { changed, token: "first", asked: [] as string[] };
  const held = (request: Request) =>
    request.headers.get("Authorization") === `Bearer ${state.token}`;
  const ended = () =>
    HttpResponse.json({ detail: "This session has ended; sign in again" }, { status: 401 });
  const refuse = () => HttpResponse.json({ detail: CONFIG_CHANGE_FIRST_DETAIL }, { status: 403 });
  const none = { id: null, state: "none", result: null, finished_at: null };
  server.use(
    http.post("/api/config/login", () =>
      HttpResponse.json({ token: state.token, password_changed: state.changed }),
    ),
    http.get("/api/config/status", () => {
      state.asked.push("status");
      return HttpResponse.json({ configured: true, password_changed: state.changed });
    }),
    http.get("/api/config/schema", () => {
      state.asked.push("schema");
      return HttpResponse.json({
        fields: [
          {
            key: "LDAP_SERVER_URL",
            label: "LDAP Server URL",
            type: "string",
            required: false,
            group: "LDAP",
            secret: false,
            description: "",
          },
        ],
      });
    }),
    http.get("/api/config/settings", ({ request }) => {
      state.asked.push("settings");
      return held(request)
        ? HttpResponse.json({ values: { LDAP_SERVER_URL: VALUE } })
        : ended();
    }),
    http.get("/api/config/apply/last", () => HttpResponse.json(none)),
    http.put("/api/config/settings", ({ request }) => {
      if (!held(request)) return ended();
      return state.changed ? HttpResponse.json({ message: "Configuration saved" }) : refuse();
    }),
    http.post("/api/config/apply", () =>
      state.changed ? HttpResponse.json({ restarted: ["auth"], errors: [] }) : refuse(),
    ),
    http.post("/api/config/change-password", ({ request }) => {
      if (!held(request)) return ended();
      state.changed = true;
      state.token = "second";
      return HttpResponse.json({ message: "Password changed", token: "second" });
    }),
  );
  return state;
}

function openPage() {
  render(
    <QueryClientProvider
      client={createQueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
      })}
    >
      <MemoryRouter initialEntries={["/config"]}>
        <Routes>
          <Route path="/config" element={<ConfigPage />} />
          <Route path="/login" element={<Link to="/config">Open configuration</Link>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function signIn() {
  fireEvent.change(screen.getByLabelText("Config Password"), { target: { value: "pw" } });
  fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
}

/** A new page over the session storage the last one left. */
function reload() {
  const kept = sessionStorage.getItem("config_token");
  cleanup();
  useConfigStore.setState({ configToken: kept, passwordChanged: null });
  openPage();
}

const changeStep = () => screen.queryByRole("heading", { name: "Change Config Password" });
const editor = () => screen.queryByRole("button", { name: "Save and Restart" });

async function changePassword() {
  for (const label of ["New Password (8-32 characters)", "Confirm Password"]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value: "a-new-password" } });
  }
  fireEvent.click(screen.getByRole("button", { name: "Change Password" }));
}

beforeEach(() => {
  toastError.mockClear();
  toastSuccess.mockClear();
  sessionStorage.clear();
  useConfigStore.getState().clearConfigToken();
});

describe("ConfigPage: which step a session opens", () => {
  const reached: [string, (state: ReturnType<typeof service>) => Promise<void>][] = [
    [
      "a sign-in",
      async () => {
        openPage();
        signIn();
      },
    ],
    [
      "a reload",
      async () => {
        openPage();
        signIn();
        await waitFor(() => expect(changeStep() ?? editor()).not.toBeNull());
        reload();
      },
    ],
    [
      "a new tab that holds the session",
      async (state) => {
        sessionStorage.setItem("config_token", state.token);
        useConfigStore.setState({ configToken: state.token, passwordChanged: null });
        openPage();
      },
    ],
    [
      "leaving the page and coming back",
      async () => {
        openPage();
        signIn();
        await waitFor(() => expect(changeStep() ?? editor()).not.toBeNull());
        cleanup();
        openPage();
      },
    ],
  ];

  it.each(reached)("asks for a new password first, after %s", async (_name, reach) => {
    const state = service({ changed: false });
    await reach(state);
    await waitFor(() => expect(changeStep()).not.toBeNull());
    expect(
      screen.getByText("Choose a password of your own before configuring HERD"),
    ).toBeInTheDocument();
    expect(editor()).toBeNull();
    // The editor's reads wait for the change.
    expect(state.asked).not.toContain("settings");

    await changePassword();
    expect(await screen.findByDisplayValue(VALUE)).toBeInTheDocument();
    expect(sessionStorage.getItem("config_token")).toBe("second");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Configuration saved"));
    expect(toastError).not.toHaveBeenCalled();
  });

  it.each(reached)("opens the editor for a chosen password, after %s", async (_name, reach) => {
    const state = service({ changed: true });
    await reach(state);
    expect(await screen.findByDisplayValue(VALUE)).toBeInTheDocument();
    expect(changeStep()).toBeNull();
  });

  it.each([true, false])("asks for no status after a sign-in that answered %s", async (changed) => {
    const state = service({ changed });
    openPage();
    signIn();
    await waitFor(() => expect(changeStep() ?? editor()).not.toBeNull());
    expect(state.asked).not.toContain("status");
  });

  it("goes from the editor to Back to login and forward to the editor again", async () => {
    service({ changed: true });
    openPage();
    signIn();
    // The sign-in card has a Back to login of its own: wait for the editor's.
    await screen.findByDisplayValue(VALUE);
    fireEvent.click(screen.getByRole("link", { name: "Back to login" }));
    fireEvent.click(await screen.findByRole("link", { name: "Open configuration" }));
    expect(await screen.findByDisplayValue(VALUE)).toBeInTheDocument();
  });
});

describe("ConfigPage: a session whose password the page has not read yet", () => {
  function openWithSession(token = "first") {
    sessionStorage.setItem("config_token", token);
    useConfigStore.setState({ configToken: token, passwordChanged: null });
    openPage();
  }

  it("shows neither step while the read is on its way", async () => {
    const state = service({ changed: false });
    let answer: (status: Status) => void = () => {};
    const status = new Promise<Status>((resolve) => {
      answer = resolve;
    });
    let reads = 0;
    server.use(
      http.get("/api/config/status", async () => {
        reads += 1;
        return HttpResponse.json(await status);
      }),
    );
    openWithSession();
    await waitFor(() => expect(reads).toBe(1));
    expect(screen.getByText("Loading configuration...")).toBeInTheDocument();
    expect([changeStep(), editor(), screen.queryByLabelText("Config Password")]).toEqual([
      null,
      null,
      null,
    ]);
    expect(state.asked).toEqual([]);
    answer({ configured: true, password_changed: false });
    await waitFor(() => expect(changeStep()).not.toBeNull());
  });

  it.each([
    ["refused", () => HttpResponse.json({ detail: "Down for a moment" }, { status: 500 })],
    ["lost", () => HttpResponse.error()],
    ["not the documented shape", () => HttpResponse.json({ configured: true })],
    ["a list", () => HttpResponse.json([])],
  ])("offers Retry and Sign out, and neither step, when the read is %s", async (_name, answer) => {
    const state = service({ changed: false });
    server.use(http.get("/api/config/status", answer));
    openWithSession();
    // The status read is tried twice before the page gives it up.
    const retry = await screen.findByRole(
      "button",
      { name: "Retry loading the configuration status" },
      { timeout: 5_000 },
    );
    expect([changeStep(), editor()]).toEqual([null, null]);
    expect(state.asked).toEqual([]);

    server.use(
      http.get("/api/config/status", () =>
        HttpResponse.json({ configured: true, password_changed: false }),
      ),
    );
    fireEvent.click(retry);
    await waitFor(() => expect(changeStep()).not.toBeNull());
  });

  it("signs out from the failed read", async () => {
    service({ changed: false });
    server.use(http.get("/api/config/status", () => HttpResponse.error()));
    openWithSession();
    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }, { timeout: 5_000 }));
    expect(await screen.findByLabelText("Config Password")).toBeInTheDocument();
    expect(sessionStorage.getItem("config_token")).toBeNull();
  });

  it("returns to the sign-in when the change step's session has ended", async () => {
    service({ changed: false });
    openWithSession("ended");
    await waitFor(() => expect(changeStep()).not.toBeNull());
    await changePassword();
    expect(await screen.findByLabelText("Config Password")).toBeInTheDocument();
    expect(toastError.mock.calls).toEqual([["This session has ended; sign in again"]]);
    expect(sessionStorage.getItem("config_token")).toBeNull();
  });

  it("offers Sign out on the change step", async () => {
    service({ changed: false });
    openWithSession();
    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    expect(await screen.findByLabelText("Config Password")).toBeInTheDocument();
  });
});

describe("ConfigPage: a save refused until the password is changed", () => {
  it.each(["Save", "Save and Restart"])("leads from %s to the change step", async (button) => {
    const state = service({ changed: true });
    openPage();
    signIn();
    await screen.findByDisplayValue(VALUE);
    state.changed = false;
    fireEvent.click(screen.getByRole("button", { name: button }));
    await waitFor(() => expect(changeStep()).not.toBeNull());
    expect(toastError.mock.calls).toEqual([[CONFIG_CHANGE_FIRST_DETAIL]]);
  });

  it.each([
    [403, "Forbidden"],
    [500, CONFIG_CHANGE_FIRST_DETAIL],
    [401, "This session has ended; sign in again"],
    [503, "The config password store is unusable; the config service log names the cause"],
  ])("keeps the editor open for another refusal: %i", async (status, detail) => {
    service({ changed: true });
    server.use(
      http.put("/api/config/settings", () => HttpResponse.json({ detail }, { status })),
    );
    openPage();
    signIn();
    await screen.findByDisplayValue(VALUE);
    for (const button of ["Save", "Save and Restart"]) {
      toastError.mockClear();
      fireEvent.click(screen.getByRole("button", { name: button }));
      await waitFor(() => expect(toastError).toHaveBeenCalledWith(detail));
      expect(editor()).not.toBeNull();
      expect(changeStep()).toBeNull();
    }
  });
});
