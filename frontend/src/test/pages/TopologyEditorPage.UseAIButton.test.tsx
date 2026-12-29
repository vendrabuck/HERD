import { http, HttpResponse } from "msw";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Routes, Route } from "react-router-dom";
import { MemoryDataRouter } from "../dataRouter";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// AI-UI-1: the editor's Use AI button follows GET /ai/status. Enabled, it opens
// the generate dialog as before. Answered and not enabled, it is shown disabled
// (aria-disabled, still focusable, no click handler) with a reason on hover
// (title) and as its accessible description, the reason depending on the
// viewer's role and on `degraded`. Before the status answers there is no button;
// when it fails there is none either, and a strip says why.

vi.mock("react-hot-toast", () => ({
  default: Object.assign(vi.fn(), {
    error: vi.fn(),
    success: vi.fn(),
    custom: vi.fn(),
    dismiss: vi.fn(),
  }),
}));

vi.mock("@xyflow/react", async () => {
  const actual = await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react");
  return {
    ...actual,
    ReactFlow: (props: { children?: React.ReactNode }) => (
      <div data-testid="react-flow">{props.children}</div>
    ),
    Background: () => <div data-testid="rf-background" />,
    Controls: () => <div data-testid="rf-controls" />,
    MiniMap: () => <div data-testid="rf-minimap" />,
  };
});

vi.mock("@/api/inventory", async () => {
  const actual = await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory");
  return {
    ...actual,
    hydrateCanvasNodes: (d: Parameters<typeof actual.hydrateCanvasNodes>[0]) => Promise.resolve(d),
  };
});

vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({
  EquipmentBrowser: () => <div data-testid="equipment-browser" />,
}));

// The generate dialog is AIDialog's own test; here only whether it opened matters.
vi.mock("@/components/topology-editor/AIDialog", () => ({
  AIDialog: ({ open }: { open: boolean }) =>
    open ? <div data-testid="ai-dialog-open" /> : null,
}));

import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { useTopologyStore } from "@/stores/topologyStore";
import { useAuthStore } from "@/stores/authStore";
import type { User } from "@/types/auth.types";

const TOPO_ID = "topo-use-ai-1";

const TOPOLOGY = {
  id: TOPO_ID,
  name: "Use AI topology",
  created_by: "u",
  owner_name: "u",
  created_at: "2026-05-01T00:00:00Z",
  updated_at: "2026-05-01T00:00:00Z",
  modified_by: null,
  revision: 1,
  canvas_data: { nodes: [], edges: [], selectedEdgeLayer: "L2" },
};

const ADMIN_OFF =
  "AI is not set up. To turn it on, set AI_PROVIDER and AI_API_KEY or AI_BASE_URL in .env " +
  "or on the HERD Configuration page (/config); docs/AI_PROVIDERS.md has the steps.";
const ADMIN_BROKEN =
  "AI is set up but its provider could not start. The ai-orchestrator log says why; " +
  "docs/AI_PROVIDERS.md has the fixes.";
const USER_OFF = "AI is not available here. Ask an administrator to turn it on.";

function signedInAs(role: string | null) {
  const user: User | null =
    role === null
      ? null
      : {
          id: "u",
          email: "u@example.com",
          username: "u",
          full_name: "U",
          contact_email: null,
          phone: null,
          is_active: true,
          role,
          created_at: "2026-01-01T00:00:00Z",
        } as User;
  useAuthStore.setState({ user });
}


function renderEditor(status: unknown, statusCode = 200) {
  server.use(
    http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(TOPOLOGY)),
    http.get("/api/ai/status", () => HttpResponse.json(status as object, { status: statusCode })),
  );
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={[`/topology/${TOPO_ID}`]}>
        <Routes>
          <Route path="/topology/:id" element={<TopologyEditorPage />} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

afterEach(() => {
  vi.clearAllMocks();
  useAuthStore.setState({ user: null });
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

describe("TopologyEditorPage Use AI button (AI-UI-1)", () => {
  it("when AI is enabled, is a plain enabled button that opens the generate dialog, with no reason", async () => {
    signedInAs("user");
    renderEditor({ enabled: true });
    await waitForCanvasReady();
    const button = await screen.findByRole("button", { name: "Use AI" });
    expect(button).toBeEnabled();
    expect(button).not.toHaveAttribute("aria-disabled");
    expect(button).not.toHaveAttribute("title");
    expect(button).not.toHaveAccessibleDescription();
    fireEvent.click(button);
    expect(screen.getByTestId("ai-dialog-open")).toBeInTheDocument();
  });

  it.each([
    ["admin", { enabled: false, degraded: false }, ADMIN_OFF],
    ["superadmin", { enabled: false, degraded: false }, ADMIN_OFF],
    ["admin", { enabled: false }, ADMIN_OFF],
    ["superadmin", { enabled: false, degraded: true, reason: "TypeError" }, ADMIN_BROKEN],
    ["user", { enabled: false, degraded: false }, USER_OFF],
    ["user", { enabled: false, degraded: true, reason: "TypeError" }, USER_OFF],
  ])(
    "when AI is off, a %s sees it disabled with the reason for that role (status %j)",
    async (role, status, reason) => {
      signedInAs(role);
      renderEditor(status);
      await waitForCanvasReady();
      const button = await screen.findByRole("button", { name: "Use AI" });
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAttribute("title", reason);
      expect(button).toHaveAccessibleDescription(reason);
      // Focusable, so the reason is reachable by keyboard; a click opens nothing.
      expect(button).not.toBeDisabled();
      fireEvent.click(button);
      expect(screen.queryByTestId("ai-dialog-open")).not.toBeInTheDocument();
    },
  );

  it("with no account loaded, the reason is the one for a regular user", async () => {
    signedInAs(null);
    renderEditor({ enabled: false, degraded: false });
    await waitForCanvasReady();
    const button = await screen.findByRole("button", { name: "Use AI" });
    expect(button).toHaveAccessibleDescription(USER_OFF);
  });

  it("when the status request fails, shows no Use AI button and says that the status could not be read; Retry brings it", async () => {
    signedInAs("admin");
    renderEditor({ detail: "boom" }, 500);
    await waitForCanvasReady();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load the AI status. boomAI features stay hidden until it loads.",
    );
    expect(screen.queryByRole("button", { name: "Use AI" })).not.toBeInTheDocument();
    server.use(http.get("/api/ai/status", () => HttpResponse.json({ enabled: true })));
    fireEvent.click(screen.getByRole("button", { name: "Retry loading the AI status" }));
    expect(await screen.findByRole("button", { name: "Use AI" })).toBeEnabled();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
