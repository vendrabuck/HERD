import { http, HttpResponse } from "msw";
import { render, screen, fireEvent } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest";

/**
 * Issue #1328's invariant, through the real pages and the real API client:
 * a user who never types a URL reaches the topology templates page from the
 * Topologies page and gets back, whether or not any template exists.
 */

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});

vi.mock("@/api/userProfile", () => ({
  getPreferences: vi.fn(),
  patchPreferences: vi.fn().mockResolvedValue({
    user_id: "u",
    saved_filters: {},
    page_sizes: {},
    extras: {},
    updated_at: "",
  }),
  resetPreferences: vi.fn(),
}));
vi.mock("@/api/bulk", () => ({ exportTopologies: vi.fn(), importTopologies: vi.fn() }));

import { server } from "../mocks/server";
import { TopologyPage } from "@/pages/TopologyPage";
import { TopologyTemplatesPage } from "@/pages/TopologyTemplatesPage";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";

const TEMPLATE = {
  id: "tpl-1",
  name: "Spine pair",
  description: null,
  created_by: "me-id",
  owner_name: "me",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

function serve(templates: (typeof TEMPLATE)[]) {
  server.use(
    http.get("/api/cabling/topologies", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 }),
    ),
    http.get("/api/cabling/templates", () =>
      HttpResponse.json({ items: templates, total: templates.length, skip: 0, limit: 50 }),
    ),
  );
}

function renderApp() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/topology"]}>
        <Routes>
          <Route path="/topology" element={<TopologyPage />} />
          <Route path="/topology-templates" element={<TopologyTemplatesPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const topologiesHeading = () => screen.findByRole("heading", { name: /^Topologies/ });
const templatesHeading = () => screen.findByRole("heading", { name: /^Topology Templates/ });

beforeEach(() => {
  useAuthStore.setState({
    user: {
      id: "me-id",
      email: "a@b.c",
      username: "u",
      full_name: "u",
      contact_email: null,
      phone: null,
      is_active: true,
      role: "user",
      created_at: "2026-01-01T00:00:00Z",
    },
  });
  usePreferencesStore.getState().clear();
  usePreferencesStore.setState({ loaded: true });
});

describe("the topology templates page is reachable by clicking (issue #1328)", () => {
  it.each([
    ["with a template", [TEMPLATE], "Spine pair"],
    ["with none", [], "No templates yet."],
  ])("Topologies to Topology templates and back (%s)", async (_label, templates, landmark) => {
    serve(templates);
    renderApp();
    await topologiesHeading();

    fireEvent.click(screen.getByRole("link", { name: "Topology templates" }));
    await templatesHeading();
    expect(await screen.findByText(landmark, { exact: false })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("link", { name: "Back to topologies" }));
    await topologiesHeading();
    expect(screen.queryByRole("heading", { name: /^Topology Templates/ })).not.toBeInTheDocument();
  });

  it("the empty state's link also leads back to the Topologies page", async () => {
    serve([]);
    renderApp();
    await topologiesHeading();
    fireEvent.click(screen.getByRole("link", { name: "Topology templates" }));
    await screen.findByTestId("topology-templates-empty");

    fireEvent.click(screen.getByRole("link", { name: "open a topology" }));
    await topologiesHeading();
  });
});
