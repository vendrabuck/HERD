import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Link, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/**
 * Issue #1660: after a successful template update, the template editor
 * compares its form with, and Cancel puts back, the template the server
 * answered, whether the refetch after the update succeeds, fails, or is still
 * in flight; and a navigation held while the form was unsaved goes where the
 * user clicked once the page reads clean. Unlike
 * `TemplateEditorPage.UnsavedChanges.test.tsx`, which stubs the template
 * hooks, this file runs the real `useTemplate` and `useUpdateTemplate` over
 * TanStack Query, with msw answering the reads and the update.
 */

const { toastSuccess, toastError } = vi.hoisted(() => ({
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({ default: { success: toastSuccess, error: toastError } }));
vi.mock("@/api/drivers", () => ({
  useDrivers: () => ({ data: [], isLoading: false, isError: false }),
}));
vi.mock("@/api/hypervisors", () => ({
  useHypervisors: () => ({ data: [], isLoading: false, isError: false }),
}));
vi.mock("@/api/ai", () => ({
  useAIStatus: () => ({ data: { enabled: false } }),
  useSuggestTemplateIdentity: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

// Every committed render of the page, as the guard saw it: the dirty flag it
// was handed and the blocker it handed back. The real guard runs unchanged.
const { renders } = vi.hoisted(() => ({
  renders: [] as { dirty: boolean; blocker: string }[],
}));
vi.mock("@/hooks/useUnsavedChangesGuard", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/hooks/useUnsavedChangesGuard")>();
  const { useLayoutEffect } = await import("react");
  return {
    ...actual,
    useUnsavedChangesGuard: (isDirty: boolean) => {
      const guard = actual.useUnsavedChangesGuard(isDirty);
      useLayoutEffect(() => {
        renders.push({ dirty: isDirty, blocker: guard.blocker.state });
      });
      return guard;
    },
  };
});

import { server } from "../mocks/server";
import { MemoryDataRouter } from "../dataRouter";
import { TemplateEditorPage } from "@/pages/TemplateEditorPage";
import { useAuthStore } from "@/stores/authStore";

const TEMPLATE_URL = "/api/inventory/templates/tmpl-1";

const PORT_TEMPLATE = {
  id: "tmpl-1",
  name: "SFP28",
  template_type: "port",
  driver_id: null,
  driver_name: null,
  connection_type: null,
  hypervisor_id: null,
  exclusive: true,
  icon: null,
  description: null,
  vendor: "unknown",
  model: "unknown",
  part_number: null,
  sections: [{ name: "Primary Values", fields: [] }],
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  poll_interval_seconds: null,
};

const QUESTION = { name: "Leave without saving?" };

// What inventory holds. The first read answers it; every later read (the
// refetch after an update) answers as `laterReads` says.
let stored: typeof PORT_TEMPLATE;
let reads = 0;
// Reads the handler has answered (a held read counts once it is released).
let answered = 0;
let laterReads: "stored" | "503" | "network error" | "held" = "stored";
let releaseRead: () => void = () => {};
let puts: Record<string, unknown>[] = [];
// A Save's PUT waits for this when set.
let putGate: Promise<void> | null = null;
let putFails = false;

function handlers() {
  return [
    http.get(TEMPLATE_URL, async () => {
      reads += 1;
      if (reads > 1 && laterReads === "held") {
        await new Promise<void>((resolve) => {
          releaseRead = resolve;
        });
      }
      answered += 1;
      if (reads > 1 && laterReads === "503") {
        return HttpResponse.json({ detail: "Service unavailable" }, { status: 503 });
      }
      if (reads > 1 && laterReads === "network error") return HttpResponse.error();
      return HttpResponse.json(stored);
    }),
    // The PUT answers what it stored, as inventory does: a trimmed name.
    http.put(TEMPLATE_URL, async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      puts.push(body);
      if (putGate) await putGate;
      if (putFails) return HttpResponse.json({ detail: "boom" }, { status: 500 });
      stored = {
        ...stored,
        ...Object.fromEntries(Object.entries(body).filter(([, v]) => v !== undefined)),
        updated_at: "2026-01-02T00:00:00Z",
      };
      return HttpResponse.json(stored);
    }),
  ];
}

function Where() {
  const location = useLocation();
  return <p data-testid="where">{location.pathname}</p>;
}

let client: QueryClient;

function renderEditor() {
  client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={["/templates/tmpl-1"]}>
        <Where />
        <Link to="/inventory">Inventory nav</Link>
        <Routes>
          <Route path="/templates/:id" element={<TemplateEditorPage />} />
          <Route path="/templates" element={<p>templates list page</p>} />
          <Route path="/inventory" element={<p>inventory page</p>} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
}

const question = () => screen.queryByRole("dialog", QUESTION);
const where = () => screen.getByTestId("where").textContent;
const nameInput = () => screen.getByLabelText("Name");
const saveButton = () => screen.getByRole("button", { name: /^(Save|Saving\.\.\.)$/ });

function beforeUnloadPrevented(): boolean {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

// Holds the next Save's PUT until the returned function is called.
function holdPut(): () => void {
  let releasePut!: () => void;
  putGate = new Promise<void>((resolve) => {
    releasePut = resolve;
  });
  return () => releasePut();
}

// The page's committed renders from `from` on: each must read unsaved and show
// the question, so none can send the held navigation on (issue #1660).
function expectEveryRenderUnsavedAndHeld(from: number) {
  const since = renders.slice(from);
  expect(since.length).toBeGreaterThan(1);
  expect(since.filter((r) => !r.dirty || r.blocker !== "blocked")).toEqual([]);
}

async function openAndEditName(name: string) {
  renderEditor();
  fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
  expect(nameInput()).toHaveValue("SFP28");
  fireEvent.change(nameInput(), { target: { value: name } });
  expect(beforeUnloadPrevented()).toBe(true);
}

beforeEach(() => {
  stored = PORT_TEMPLATE;
  reads = 0;
  answered = 0;
  laterReads = "stored";
  releaseRead = () => {};
  puts = [];
  putGate = null;
  putFails = false;
  renders.length = 0;
  server.use(...handlers());
  act(() =>
    useAuthStore.setState({
      user: {
        id: "1",
        email: "a@b.c",
        username: "admin",
        full_name: "admin",
        contact_email: null,
        phone: null,
        is_active: true,
        role: "admin",
        created_at: "2026-01-01T00:00:00Z",
      },
    }),
  );
});

afterEach(() => {
  releaseRead();
  vi.clearAllMocks();
  act(() => useAuthStore.setState({ user: null }));
});

describe("TemplateEditorPage after an update: the baseline is what the server answered (issue #1660)", () => {
  it.each(["stored", "503", "network error"] as const)(
    "the refetch answers %s: the next Edit is clean before a keystroke, and Cancel puts back the stored name",
    async (refetch) => {
      laterReads = refetch;
      await openAndEditName("  SFP28 v2  ");
      fireEvent.click(saveButton());
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Template updated"));
      // The update settles without waiting for its refetch (issue #1799), so
      // wait for that refetch to settle: answered, and, but for "stored",
      // failed, before the page is used.
      await waitFor(() => expect(answered).toBe(2));
      await waitFor(() => expect(client.getQueryState(["templates", "tmpl-1"])?.fetchStatus).toBe("idle"));
      expect(reads).toBe(2);
      expect(client.getQueryState(["templates", "tmpl-1"])?.status).toBe(refetch === "stored" ? "success" : "error");
      expect(stored.name).toBe("SFP28 v2");
      await waitFor(() => expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument());

      fireEvent.click(screen.getByRole("button", { name: "Edit" }));
      expect(nameInput()).toHaveValue("SFP28 v2");
      expect(beforeUnloadPrevented()).toBe(false);

      // An edit, then Cancel: the form holds the stored template again.
      fireEvent.change(nameInput(), { target: { value: "SFP28 v3" } });
      expect(beforeUnloadPrevented()).toBe(true);
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      expect(beforeUnloadPrevented()).toBe(false);
      fireEvent.click(screen.getByRole("button", { name: "Edit" }));
      expect(nameInput()).toHaveValue("SFP28 v2");
      expect(beforeUnloadPrevented()).toBe(false);

      // Editing with nothing changed: a navigation goes without asking.
      fireEvent.click(screen.getByRole("link", { name: "Inventory nav" }));
      expect(await screen.findByText("inventory page")).toBeInTheDocument();
      expect(question()).not.toBeInTheDocument();
    },
  );

  it("the refetch still in flight: the page reads clean once the update answers, and an Edit after Cancel is clean", async () => {
    laterReads = "held";
    await openAndEditName("SFP28 v2");
    fireEvent.click(saveButton());
    // The update settles without waiting for its refetch (issue #1799): the
    // success shows while the refetch is still held.
    await waitFor(() => expect(reads).toBe(2));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Template updated"));
    expect(puts).toHaveLength(1);
    // The update's answer is the baseline already: nothing is unsaved.
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(false));

    // An Edit while the refetch is still in flight opens on the stored name,
    // clean, and Cancel puts it back.
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(nameInput()).toHaveValue("SFP28 v2");
    expect(beforeUnloadPrevented()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    // The held refetch answers, and the page reads what it answered.
    expect(answered).toBe(1);
    const updates = client.getQueryState(["templates", "tmpl-1"])?.dataUpdateCount ?? 0;
    releaseRead();
    await waitFor(() => expect(answered).toBe(2));
    await waitFor(() => expect(client.getQueryState(["templates", "tmpl-1"])?.dataUpdateCount).toBe(updates + 1));
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(nameInput()).toHaveValue("SFP28 v2");
    expect(beforeUnloadPrevented()).toBe(false);
  });

  it("the refetch still in flight: a navigation goes without asking", async () => {
    laterReads = "held";
    await openAndEditName("SFP28 v2");
    fireEvent.click(saveButton());
    await waitFor(() => expect(reads).toBe(2));
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(false));
    fireEvent.click(screen.getByRole("link", { name: "Inventory nav" }));
    expect(await screen.findByText("inventory page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });
});

describe("TemplateEditorPage: a navigation held while unsaved, when the page turns clean (issue #1660)", () => {
  it("an update in flight, then a nav click: the question opens, and once the update lands the user is where they clicked", async () => {
    let releasePut!: () => void;
    putGate = new Promise<void>((resolve) => {
      releasePut = resolve;
    });
    await openAndEditName("SFP28 v2");
    fireEvent.click(saveButton());
    await waitFor(() => expect(puts).toHaveLength(1));
    fireEvent.click(screen.getByRole("link", { name: "Inventory nav" }));
    expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();
    expect(where()).toBe("/templates/tmpl-1");

    releasePut();
    expect(await screen.findByText("inventory page")).toBeInTheDocument();
    expect(where()).toBe("/inventory");
    expect(question()).not.toBeInTheDocument();
    expect(stored.name).toBe("SFP28 v2");
  });

  it("an update in flight, a further edit, then a nav click: once the update lands the question is still open and the further edit is kept", async () => {
    const releasePut = holdPut();
    await openAndEditName("SFP28 v2");
    fireEvent.click(saveButton());
    await waitFor(() => expect(puts).toHaveLength(1));
    fireEvent.change(nameInput(), { target: { value: "SFP28 v2 plus more typing" } });
    fireEvent.click(screen.getByRole("link", { name: "Inventory nav" }));
    expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();
    const held = renders.length - 1;
    expect(renders[held]).toEqual({ dirty: true, blocker: "blocked" });

    releasePut();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Template updated"));
    // The render after the update settles: still editing, Save enabled again.
    await waitFor(() => expect(saveButton()).toHaveTextContent(/^Save$/));
    expect(where()).toBe("/templates/tmpl-1");
    expect(question()).toBeInTheDocument();
    expect(nameInput()).toHaveValue("SFP28 v2 plus more typing");
    expect(stored.name).toBe("SFP28 v2");
    expect(client.getQueryData(["templates", "tmpl-1"])).toMatchObject({ name: "SFP28 v2" });
    expect(beforeUnloadPrevented()).toBe(true);
    expectEveryRenderUnsavedAndHeld(held);

    // Keep editing, then Save: the further edit is what is stored.
    fireEvent.click(
      within(screen.getByRole("dialog", QUESTION)).getByRole("button", { name: "Keep editing" }),
    );
    await waitFor(() => expect(question()).not.toBeInTheDocument());
    fireEvent.click(saveButton());
    expect(await screen.findByRole("button", { name: "Edit" })).toBeInTheDocument();
    expect(stored.name).toBe("SFP28 v2 plus more typing");
    expect(where()).toBe("/templates/tmpl-1");
  });

  it("an update in flight that fails after a further edit, then a nav click: the question stays open and the further edit is kept", async () => {
    const releasePut = holdPut();
    putFails = true;
    await openAndEditName("SFP28 v2");
    fireEvent.click(saveButton());
    await waitFor(() => expect(puts).toHaveLength(1));
    fireEvent.change(nameInput(), { target: { value: "SFP28 v2 plus more typing" } });
    fireEvent.click(screen.getByRole("link", { name: "Inventory nav" }));
    expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();
    const held = renders.length - 1;

    releasePut();
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("boom"));
    await waitFor(() => expect(saveButton()).toHaveTextContent(/^Save$/));
    expect(where()).toBe("/templates/tmpl-1");
    expect(question()).toBeInTheDocument();
    expect(nameInput()).toHaveValue("SFP28 v2 plus more typing");
    expect(stored.name).toBe("SFP28");
    expect(beforeUnloadPrevented()).toBe(true);
    expectEveryRenderUnsavedAndHeld(held);
  });

  it("Cancel while an update is in flight, then Edit and a new edit: once the update lands the edit is kept and the question is still open", async () => {
    const releasePut = holdPut();
    await openAndEditName("SFP28 v2");
    fireEvent.click(saveButton());
    await waitFor(() => expect(puts).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    fireEvent.change(nameInput(), { target: { value: "SFP28 v3" } });
    fireEvent.click(screen.getByRole("link", { name: "Inventory nav" }));
    expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();
    const held = renders.length - 1;

    releasePut();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Template updated"));
    await waitFor(() => expect(saveButton()).toHaveTextContent(/^Save$/));
    expect(where()).toBe("/templates/tmpl-1");
    expect(question()).toBeInTheDocument();
    expect(nameInput()).toHaveValue("SFP28 v3");
    expect(stored.name).toBe("SFP28 v2");
    expectEveryRenderUnsavedAndHeld(held);

    // The form's Cancel now puts back what the update stored.
    fireEvent.click(
      within(screen.getByRole("dialog", QUESTION)).getByRole("button", { name: "Keep editing" }),
    );
    await waitFor(() => expect(question()).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(nameInput()).toHaveValue("SFP28 v2");
    expect(beforeUnloadPrevented()).toBe(false);
  });

  it("Cancel while an update is in flight: once the update lands the next Edit opens the stored template, clean", async () => {
    const releasePut = holdPut();
    await openAndEditName("SFP28 v2");
    fireEvent.click(saveButton());
    await waitFor(() => expect(puts).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByRole("heading", { name: "Template Details" })).toBeInTheDocument();

    releasePut();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Template updated"));
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    // The render after the update settles (Save enabled again) comes after its
    // handler's last state change.
    await waitFor(() => expect(saveButton()).toHaveTextContent(/^Save$/));
    expect(nameInput()).toHaveValue("SFP28 v2");
    expect(beforeUnloadPrevented()).toBe(false);
  });

  it("an update in flight that fails, then a nav click: the question stays open and Keep editing keeps the edit", async () => {
    let releasePut!: () => void;
    putGate = new Promise<void>((resolve) => {
      releasePut = resolve;
    });
    putFails = true;
    await openAndEditName("SFP28 v2");
    fireEvent.click(saveButton());
    await waitFor(() => expect(puts).toHaveLength(1));
    fireEvent.click(screen.getByRole("link", { name: "Inventory nav" }));
    const dialog = await screen.findByRole("dialog", QUESTION);

    releasePut();
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(where()).toBe("/templates/tmpl-1");
    expect(question()).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(question()).not.toBeInTheDocument());
    expect(where()).toBe("/templates/tmpl-1");
    expect(nameInput()).toHaveValue("SFP28 v2");
    // The failed update left the cached template as it was: Cancel puts back
    // the original name.
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(nameInput()).toHaveValue("SFP28");
    expect(client.getQueryData(["templates", "tmpl-1"])).toEqual(PORT_TEMPLATE);
  });

  it("a refetch that lands the name the form holds (another admin stored it): the held navigation goes", async () => {
    await openAndEditName("SFP28 v2");
    fireEvent.click(screen.getByRole("link", { name: "Inventory nav" }));
    expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();

    stored = { ...PORT_TEMPLATE, name: "SFP28 v2" };
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["templates", "tmpl-1"] });
    });
    expect(await screen.findByText("inventory page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
    expect(puts).toEqual([]);
  });
});
