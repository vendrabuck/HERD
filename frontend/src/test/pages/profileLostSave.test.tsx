import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { onlineManager, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const toastSuccess = vi.hoisted(() => vi.fn());
const toastError = vi.hoisted(() => vi.fn());
vi.mock("react-hot-toast", () => ({
  default: { success: toastSuccess, error: toastError, dismiss: vi.fn(), remove: vi.fn() },
}));

import { SETTINGS_SAVE_LIMIT_MS } from "@/api/boundWrites";
import { EditProfileDialog } from "@/components/admin/EditProfileDialog";
import { createQueryClient } from "@/lib/createQueryClient";
import { RegisterPage } from "@/pages/RegisterPage";
import { SettingsPage } from "@/pages/SettingsPage";
import type { User } from "@/types/auth.types";
import { ALICE, signIn, startSignedOut } from "../fixtures/accountChange";
import { server } from "../mocks/server";
import { toastText } from "../toastText";

// Issue #2487: a save of a profile, and a sign-up, end within 15 seconds; with no usable
// answer the page says what may have been stored and shows what is.

const LOST = "No usable answer came back, so the profile may have been saved. Check it before trying again.";
const person = (id: string, full_name: string): User => ({
  id,
  email: `${id}@example.com`,
  username: id,
  full_name,
  contact_email: null,
  phone: null,
  is_active: true,
  role: "user",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
});
const errors = () =>
  toastError.mock.calls.map(([message, options]) => ({ text: toastText(message), stays: options?.duration === Infinity }));

let stored: User;
let sent: string[];
let answer: (name: string) => Response | Promise<Response>;

const wrap = (node: React.ReactNode) => {
  const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter>{node}</MemoryRouter>
    </QueryClientProvider>
  );
};
const nameField = () => screen.getByLabelText("Name");
const saveButton = () => screen.getByRole("button", { name: /^(Save profile|Saving\.\.\.)$/ });
const typeAndSave = (name: string) => {
  fireEvent.change(nameField(), { target: { value: name } });
  fireEvent.click(saveButton());
};

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  stored = person("me", "Ada");
  sent = [];
  startSignedOut();
  signIn(ALICE, "RA");
  const take = async (request: Request) => {
    const { full_name } = (await request.json()) as { full_name: string };
    sent.push(full_name);
    return answer(full_name);
  };
  server.use(
    http.get("/api/auth/me", () => HttpResponse.json(stored)),
    http.get("/api/notifications/notifications/preferences", () => HttpResponse.json({ in_app: true })),
    http.patch("/api/auth/me/profile", ({ request }) => take(request)),
    http.patch("/api/auth/users/:id/profile", ({ request }) => take(request)),
  );
});
afterEach(() => {
  vi.useRealTimers();
  localStorage.clear();
});

describe("Save profile on the Settings page", () => {
  it("a save that is never answered ends at 15 seconds: the message, the stored values, and a second save that is stored", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"], shouldAdvanceTime: true });
    render(wrap(<SettingsPage />));
    await screen.findByRole("button", { name: "Save profile" });
    // Stored, and then never answered.
    answer = (name) => {
      stored = { ...stored, full_name: name, updated_at: "2026-02-02T00:00:00Z" };
      return new Promise<never>(() => {});
    };
    typeAndSave("Ada L.");
    await waitFor(() => expect(sent).toEqual(["Ada L."]));
    expect(saveButton()).toHaveTextContent("Saving...");
    expect(saveButton()).toBeDisabled();
    expect(errors()).toEqual([]);

    await act(() => vi.advanceTimersByTimeAsync(SETTINGS_SAVE_LIMIT_MS));
    await waitFor(() => expect(errors()).toEqual([{ text: LOST, stays: true }]));
    expect(toastSuccess).not.toHaveBeenCalled();
    // The account was read again, so the form's baseline is what is stored.
    await waitFor(() => expect(saveButton()).toHaveTextContent("Save profile"));
    await waitFor(() => expect(nameField()).toHaveValue("Ada L."));
    await waitFor(() => expect(saveButton()).toBeDisabled());

    answer = (name) => HttpResponse.json((stored = { ...stored, full_name: name }));
    typeAndSave("Ada Lovelace");
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Profile saved"));
    expect(sent).toEqual(["Ada L.", "Ada Lovelace"]);
  });

  it.each([
    ["a cut connection", () => HttpResponse.error()],
    ["a gateway's 502", () => new HttpResponse("Bad Gateway", { status: 502 })],
  ])("%s before the store keeps what was typed, to be saved again", async (_what, reply) => {
    answer = reply;
    render(wrap(<SettingsPage />));
    await screen.findByRole("button", { name: "Save profile" });
    typeAndSave("Ada L.");
    await waitFor(() => expect(errors()).toEqual([{ text: LOST, stays: true }]));
    await waitFor(() => expect(saveButton()).toBeEnabled());
    expect(nameField()).toHaveValue("Ada L.");
  });

  it("a save made while the browser is offline is not held for later", async () => {
    render(wrap(<SettingsPage />));
    await screen.findByRole("button", { name: "Save profile" });
    onlineManager.setOnline(false);
    try {
      answer = () => HttpResponse.error();
      typeAndSave("Ada L.");
      await waitFor(() => expect(errors()).toEqual([{ text: LOST, stays: true }]));
      expect(saveButton()).toBeEnabled();
    } finally {
      onlineManager.setOnline(true);
    }
  });

  it("a refusal says why", async () => {
    answer = () =>
      HttpResponse.json({ detail: [{ loc: ["body", "full_name"], msg: "too long", type: "x" }] }, { status: 422 });
    render(wrap(<SettingsPage />));
    await screen.findByRole("button", { name: "Save profile" });
    typeAndSave("Ada L.");
    await waitFor(() => expect(errors()).toEqual([{ text: "Name: too long", stays: false }]));
  });
});

describe("the admin's Edit profile dialog", () => {
  it.each([["closed first", true], ["opened in its place", false]])("a late success for one account closes no dialog opened for another, %s", async (_what, closed) => {
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    answer = async (name) => {
      await held;
      return HttpResponse.json(person("u1", name));
    };
    const onClose = vi.fn();
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const page = (user: User | null) => (
      <QueryClientProvider client={client}>
        <EditProfileDialog user={user} onClose={onClose} />
      </QueryClientProvider>
    );
    const { rerender } = render(page(person("u1", "One")));
    typeAndSave("Uno");
    await waitFor(() => expect(sent).toEqual(["Uno"]));
    if (closed) rerender(page(null));
    rerender(page(person("u2", "Two")));
    // The other account's form is its own: nothing of it is out.
    expect(saveButton()).toHaveTextContent("Save profile");
    fireEvent.change(nameField(), { target: { value: "Dos" } });
    release();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Profile saved"));
    expect(onClose).not.toHaveBeenCalled();
    expect(nameField()).toHaveValue("Dos");
    expect(saveButton()).toBeEnabled();
  });

  it("a lost answer keeps the form open and says what may have been saved; a success closes it", async () => {
    const onClose = vi.fn();
    render(wrap(<EditProfileDialog user={person("u1", "One")} onClose={onClose} />));
    answer = () => HttpResponse.error();
    typeAndSave("Uno");
    await waitFor(() => expect(errors()).toEqual([{ text: LOST, stays: true }]));
    expect(onClose).not.toHaveBeenCalled();
    answer = (name) => HttpResponse.json(person("u1", name));
    fireEvent.click(saveButton());
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
  });
});

describe("the sign-up form", () => {
  it.each([
    ["no usable answer", () => HttpResponse.error(), { text: "No usable answer came back, so your account may have been created. Try to sign in before registering again.", stays: true }],
    ["the taken name", () => HttpResponse.json({ detail: "Email already registered" }, { status: 409 }), { text: "Email already registered", stays: false }],
  ])("after %s says what is known", async (_what, reply, said) => {
    server.use(http.post("/api/auth/register", reply));
    startSignedOut();
    const { container } = render(wrap(<RegisterPage />));
    const type = (id: string, value: string) =>
      fireEvent.change(container.querySelector(`#${id}`)!, { target: { value } });
    for (const input of container.querySelectorAll("input")) {
      type(input.id, input.type === "email" ? "a@example.com" : input.type === "password" ? "long-enough-1" : "ada");
    }
    fireEvent.submit(container.querySelector("form")!);
    await waitFor(() => expect(errors()).toEqual([said]));
    expect(within(container).getByText("Create your account")).toBeInTheDocument();
  });
});
