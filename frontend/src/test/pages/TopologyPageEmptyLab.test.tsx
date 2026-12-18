import { http, HttpResponse } from "msw";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

// The empty-lab note on the Topologies page, the page a sign-in lands on
// (DEFAULT_AFTER_LOGIN): an admin or superadmin on a stack whose inventory answers
// no device and no template reads one line naming `make seed` and the order to add
// real gear in; a regular user reads nothing new and sends no request for it; the
// line is gone once a device or a template exists, and never shows on a failed
// read.

vi.mock("@/api/bulk", () => ({
  exportTopologies: vi.fn(),
  importTopologies: vi.fn(),
}));

vi.mock("@/api/userProfile", () => ({
  getPreferences: vi.fn(),
  patchPreferences: vi.fn().mockResolvedValue({}),
  resetPreferences: vi.fn(),
}));

vi.mock("@/api/topologies", () => ({
  usePaginatedTopologies: () => ({
    data: { items: [], total: 0, skip: 0, limit: 50 },
    isLoading: false,
    isError: false,
  }),
  useCreateTopology: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useDeleteTopology: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useCloneTopology: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useBulkDeleteTopologies: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

import { server } from "../mocks/server";
import { TopologyPage } from "@/pages/TopologyPage";
import { useAuthStore } from "@/stores/authStore";
import { EMPTY_LAB_TEXT } from "@/lib/firstRun";
import type { User } from "@/types/auth.types";

/** The real auth store, signed in as `role` (null: no account loaded). The page
 * reads the role from it, and the API client reads it for every request. */
function signedInAs(role: string | null) {
  const user =
    role === null
      ? null
      : ({ id: "u", email: "u@example.com", username: "u", role } as unknown as User);
  useAuthStore.setState({ user });
}

const NOTE =
  "No devices or templates yet. For demo data, run make seed in the HERD checkout. " +
  "For your own gear, add a driver, then a template, then a device.";

const ONE_ROW = { items: [{ id: "x" }], total: 1, skip: 0, limit: 1 };
const NO_ROWS = { items: [], total: 0, skip: 0, limit: 1 };

let asked: string[] = [];

function inventory(devices: unknown, templates: unknown, status = 200) {
  server.use(
    http.get("/api/inventory/devices", ({ request }) => {
      asked.push(`devices?${new URL(request.url).searchParams}`);
      return HttpResponse.json(devices as object, { status });
    }),
    http.get("/api/inventory/templates", ({ request }) => {
      asked.push(`templates?${new URL(request.url).searchParams}`);
      return HttpResponse.json(templates as object, { status });
    }),
  );
}

function renderPage() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TopologyPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function noteParagraph(): HTMLElement | null {
  return screen.queryByText((_, el) => el?.tagName === "P" && el.textContent === NOTE);
}

beforeEach(() => {
  asked = [];
  signedInAs(null);
});

describe("TopologyPage empty-lab note", () => {
  it.each(["admin", "superadmin"])(
    "a %s on a stack with no devices and no templates reads the note, with its three links",
    async (role) => {
      signedInAs(role);
      inventory(NO_ROWS, NO_ROWS);
      renderPage();
      await waitFor(() => expect(noteParagraph()).not.toBeNull());
      const note = noteParagraph()!;
      // The copy module's text is the text the page renders.
      expect(EMPTY_LAB_TEXT).toBe(NOTE);
      expect(note.querySelector("code")).toHaveTextContent(/^make seed$/);
      const links = Array.from(note.querySelectorAll("a")).map((a) => [
        a.textContent,
        a.getAttribute("href"),
      ]);
      expect(links).toEqual([
        ["a driver", "/admin/drivers"],
        ["a template", "/templates"],
        ["a device", "/admin/add-device"],
      ]);
      // One row of each list, every template type: the totals decide.
      expect(asked.sort()).toEqual(["devices?skip=0&limit=1", "templates?skip=0&limit=1"]);
      // The topology list's own empty line is still there, unchanged.
      expect(screen.getByText("No topologies yet. Create one to get started.")).toBeInTheDocument();
    },
  );

  it.each([
    ["a device exists", ONE_ROW, NO_ROWS],
    ["a template exists", NO_ROWS, ONE_ROW],
    ["both exist", ONE_ROW, ONE_ROW],
  ])("an admin reads no note once %s", async (_label, devices, templates) => {
    signedInAs("admin");
    inventory(devices, templates);
    renderPage();
    await waitFor(() => expect(asked).toHaveLength(2));
    await new Promise((r) => setTimeout(r, 20));
    expect(noteParagraph()).toBeNull();
    expect(screen.queryByText(/make seed/)).not.toBeInTheDocument();
  });

  it("an admin reads no note when the inventory reads fail", async () => {
    signedInAs("admin");
    inventory({ detail: "down" }, { detail: "down" }, 500);
    renderPage();
    await waitFor(() => expect(asked).toHaveLength(2));
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByText(/make seed/)).not.toBeInTheDocument();
  });

  it("an admin reads no note when an answer is not a paged list", async () => {
    signedInAs("admin");
    inventory({ total: 0 }, NO_ROWS);
    renderPage();
    await waitFor(() => expect(asked).toHaveLength(2));
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByText(/make seed/)).not.toBeInTheDocument();
  });

  it.each([["user"], [null]])(
    "a viewer with role %s reads no note and sends no request for it",
    async (role) => {
      signedInAs(role);
      inventory(NO_ROWS, NO_ROWS);
      renderPage();
      expect(screen.getByText("No topologies yet. Create one to get started.")).toBeInTheDocument();
      await new Promise((r) => setTimeout(r, 50));
      expect(asked).toEqual([]);
      expect(screen.queryByText(/make seed/)).not.toBeInTheDocument();
    },
  );
});
