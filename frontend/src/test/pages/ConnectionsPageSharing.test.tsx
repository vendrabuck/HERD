import { http, HttpResponse } from "msw";
import { render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import type { ReactNode } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { createQueryClient } from "@/lib/createQueryClient";

// ADR 0019 BB-SHARE-3 on the Connections page: each cable shows its sharing,
// the page lists the chains that can be shared, one confirmation names the
// whole chain and sends the ids it showed, and every refusal is in words.

const toastSuccess = vi.fn();
const toastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: { success: (m: string) => toastSuccess(m), error: (m: string) => toastError(m) },
}));

// The page sits under AdminGuard (routes.test.tsx pins it), which lets admin
// and superadmin in and sends every other role away; the page itself reads no
// role, so both admitted roles are run below.
const AUTH_STATE = {
  user: { id: "1", role: "admin", username: "admin", email: "a@b.c" },
  accessToken: "t",
  refreshToken: null,
  clearAuth: () => {},
  setTokens: () => {},
};
vi.mock("@/stores/authStore", () => {
  const useAuthStore = (sel: (s: unknown) => unknown) => sel(AUTH_STATE);
  useAuthStore.getState = () => AUTH_STATE;
  useAuthStore.setState = () => {};
  return { useAuthStore };
});

import { server } from "../mocks/server";
import { ConnectionsPage } from "@/pages/admin/ConnectionsPage";
import { scanSharingChains } from "@/api/connections";
import type { Connection } from "@/types/connection.types";
import {
  CHAIN_CHANGED_TEXT,
  CHANGE_ANSWER_LOST_TEXT,
  CONNECTION_GONE_TEXT,
  EXCLUSIVE_MEANING,
  JOINS_SHARED_CHAIN_TEXT,
  SHARE_MEANING,
  SHARED_CHAIN_DELETE_TEXT,
} from "@/lib/connectionSharing";

const I = (s: string) => `\u2068${s}\u2069`;

const SW1 = "11111111-1111-1111-1111-111111111111";
const SW2 = "22222222-2222-2222-2222-222222222222";
const PANEL = "33333333-3333-3333-3333-333333333333";
const SERVER = "44444444-4444-4444-4444-444444444444";
const RES1 = "aaaaaaaa-0000-0000-0000-000000000001";
const RES2 = "bbbbbbbb-0000-0000-0000-000000000002";

function cable(id: string, a: string, pa: string, b: string, pb: string, sharing = "exclusive") {
  return {
    id,
    device_a_id: a,
    port_a: pa,
    device_b_id: b,
    port_b: pb,
    connection_type: "ethernet",
    notes: null,
    sharing,
    created_by: "admin",
    created_at: "2026-06-01T00:00:00Z",
    modified_by: null,
    updated_at: null,
  };
}

// sw-1 eth1 to panel p1, and panel p2 to sw-2 eth9: one chain of two cables.
// The second cable is not on the page; the dialog reads it by id.
const TRUNK_A = cable("c-a", SW1, "eth1", PANEL, "p1");
const TRUNK_B = cable("c-b", PANEL, "p2", SW2, "eth9");
const SERVER_CABLE = cable("c-s", SERVER, "nic0", SW1, "eth5");
const SHARED_TRUNK = cable("c-x", SW1, "eth7", SW2, "eth7", "shared");

const DEVICES = [
  { id: SW1, name: "sw-1" },
  { id: SW2, name: "sw-2" },
  { id: PANEL, name: "panel-1" },
  { id: SERVER, name: "server-1" },
];

const CHAIN_AB = {
  connection_ids: ["c-a", "c-b"],
  end_device_ids: [SW1, SW2],
  shareable: true,
  refusal: null,
};
const CHAIN_X = { connection_ids: ["c-x"], end_device_ids: [SW1, SW2], shareable: true, refusal: null };
const CHAIN_S = {
  connection_ids: ["c-s"],
  end_device_ids: [SERVER, SW1].sort(),
  shareable: false,
  refusal: {
    error: "sharing_not_switch_to_switch",
    message: "Only a chain of cables between two Layer 2 switches, through devices with no driver, can be shared",
    device_ids: [SERVER],
  },
};

const RESERVATIONS: Record<string, { id: string; purpose: string | null; owner_name: string }> = {
  [RES1]: { id: RES1, purpose: "BGP soak", owner_name: "alice" },
  [RES2]: { id: RES2, purpose: null, owner_name: "bob" },
};

let rows = [TRUNK_A, SERVER_CABLE, SHARED_TRUNK];
let chainReads: string[] = [];
let patches: { id: string; body: unknown }[] = [];

function serve(chains: Record<string, unknown> = { "c-a": CHAIN_AB, "c-b": CHAIN_AB, "c-x": CHAIN_X, "c-s": CHAIN_S }) {
  const all = [TRUNK_A, TRUNK_B, SERVER_CABLE, SHARED_TRUNK];
  server.use(
    http.get("/api/inventory/devices", ({ request }) => {
      const skip = new URL(request.url).searchParams.get("skip") ?? "0";
      if (skip === "0") return HttpResponse.json({ items: DEVICES, total: 4, skip: 0, limit: 500 });
      return HttpResponse.json({ items: [], total: 4, skip: 4, limit: 500 });
    }),
    http.get("/api/cabling/connections", () =>
      HttpResponse.json({ items: rows, total: rows.length, skip: 0, limit: 50 }),
    ),
    http.get("/api/cabling/connections/:id/sharing-chain", ({ params }) => {
      chainReads.push(String(params.id));
      const chain = chains[String(params.id)];
      return chain ? HttpResponse.json(chain) : HttpResponse.json({ detail: "Connection not found" }, { status: 404 });
    }),
    http.get("/api/cabling/connections/:id", ({ params }) => {
      const found = all.find((c) => c.id === params.id);
      return found ? HttpResponse.json(found) : HttpResponse.json({ detail: "Connection not found" }, { status: 404 });
    }),
    http.get("/api/reservations/", ({ request }) => {
      // The admin lookup names one reservation by the exact id filter (RES-LIST-16).
      const id = new URL(request.url).searchParams.get("id") ?? "";
      const found = RESERVATIONS[id];
      return HttpResponse.json({ items: found ? [found] : [], total: found ? 1 : 0, skip: 0, limit: 1 });
    }),
  );
}

/** A promise a handler awaits, released by the test. */
function gate() {
  let release = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  return { held, release: () => release() };
}

function answerPatch(status: number, detail?: unknown) {
  server.use(
    http.patch("/api/cabling/connections/:id", async ({ params, request }) => {
      patches.push({ id: String(params.id), body: await request.json() });
      if (status === 200) return HttpResponse.json({ ...TRUNK_A, sharing: "shared" });
      return detail === undefined
        ? new HttpResponse(null, { status })
        : HttpResponse.json({ detail }, { status });
    }),
  );
}

function renderPage(node: ReactNode = <ConnectionsPage />) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{node}</MemoryRouter>
    </QueryClientProvider>,
  );
}

function rowOf(port: string): HTMLElement {
  return screen.getByText(port).closest("tr") as HTMLElement;
}

async function openShare(port = "eth1") {
  renderPage();
  await screen.findByText(port);
  await screen.findAllByText("sw-1");
  const row = rowOf(port);
  fireEvent.click(within(row).getByRole("button", { name: /^(Share|Make exclusive)$/ }));
  return screen.findByRole("dialog");
}

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  rows = [TRUNK_A, SERVER_CABLE, SHARED_TRUNK];
  chainReads = [];
  patches = [];
  AUTH_STATE.user = { ...AUTH_STATE.user, role: "admin" };
  serve();
});

describe.each(["admin", "superadmin"])("Connections page sharing, %s", (role) => {
  beforeEach(() => {
    AUTH_STATE.user = { ...AUTH_STATE.user, role };
  });

  it("shows each cable's sharing and the action that changes it", async () => {
    renderPage();
    await screen.findByText("eth1");
    expect(screen.getByRole("columnheader", { name: "Sharing" })).toBeInTheDocument();
    expect(within(rowOf("eth1")).getByText("Exclusive")).toBeInTheDocument();
    expect(within(rowOf("eth1")).getByRole("button", { name: "Share" })).toBeInTheDocument();
    const sharedRow = screen.getAllByText("eth7")[0].closest("tr") as HTMLElement;
    expect(within(sharedRow).getByText("Shared")).toBeInTheDocument();
    expect(within(sharedRow).getByRole("button", { name: "Make exclusive" })).toBeInTheDocument();
  });

  it("names the whole chain, says what sharing means, and sends the ids it showed", async () => {
    answerPatch(200);
    const dialog = await openShare();
    expect(within(dialog).getByRole("heading", { name: "Share chain" })).toBeInTheDocument();
    const list = await within(dialog).findByRole("list", { name: "Cables of the chain" });
    const items = within(list).getAllByRole("listitem").map((li) => li.textContent);
    expect(items).toEqual(["sw-1 eth1 to panel-1 p1", "panel-1 p2 to sw-2 eth9"]);
    expect(within(dialog).getByText("The change acts on all 2 cables of this chain together:")).toBeInTheDocument();
    expect(within(dialog).getByText(SHARE_MEANING)).toBeInTheDocument();
    expect(SHARE_MEANING).toBe(
      "Any number of reservations may use this chain at once. HERD stops changing the VLANs of its ports.",
    );

    fireEvent.click(within(dialog).getByRole("button", { name: "Share chain" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Chain shared"));
    expect(patches).toEqual([{ id: "c-a", body: { sharing: "shared", connection_ids: ["c-a", "c-b"] } }]);
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });
});

describe("Connections page sharing: making a chain exclusive", () => {
  it("says what exclusive means and sends exclusive with the chain's ids", async () => {
    answerPatch(200);
    renderPage();
    await screen.findAllByText("eth7");
    const sharedRow = screen.getAllByText("eth7")[0].closest("tr") as HTMLElement;
    fireEvent.click(within(sharedRow).getByRole("button", { name: "Make exclusive" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("heading", { name: "Make chain exclusive" })).toBeInTheDocument();
    await within(dialog).findByText("This cable is the whole chain:");
    expect(within(dialog).getByText(EXCLUSIVE_MEANING)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Make exclusive" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Chain made exclusive"));
    expect(patches).toEqual([{ id: "c-x", body: { sharing: "exclusive", connection_ids: ["c-x"] } }]);
  });

  it("names the reservations when more than one uses the shared chain", async () => {
    answerPatch(409, {
      error: "shared_link_in_use",
      message: "The shared link is used by more than one active reservation",
      reservation_ids: [RES1, RES2],
    });
    renderPage();
    await screen.findAllByText("eth7");
    const sharedRow = screen.getAllByText("eth7")[0].closest("tr") as HTMLElement;
    fireEvent.click(within(sharedRow).getByRole("button", { name: "Make exclusive" }));
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByText("This cable is the whole chain:");
    fireEvent.click(within(dialog).getByRole("button", { name: "Make exclusive" }));
    await waitFor(() =>
      expect(screen.getByTestId("sharing-change-error").textContent).toBe(
        `More than one active reservation uses this shared chain: ${I("BGP soak")} (${I("alice")}) and a reservation of ${I("bob")}. Make it exclusive once at most one of them uses it.`,
      ),
    );
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });
});

describe("Connections page sharing: a chain that cannot be shared", () => {
  it("says why in names and offers no confirm (server on the chain)", async () => {
    const dialog = await openShare("nic0");
    await waitFor(() =>
      expect(within(dialog).getByRole("alert").textContent).toBe(
        `This chain cannot be shared. Only a chain of cables between two different Layer 2 switches, through devices with no driver such as patch panels, can be shared; this one ends at ${I("server-1")}.`,
      ),
    );
    expect(within(dialog).queryByRole("button", { name: "Share chain" })).not.toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeInTheDocument();
  });

  it("names a Layer 1 switch end", async () => {
    serve({
      "c-a": {
        ...CHAIN_AB,
        shareable: false,
        refusal: { error: "sharing_layer1_channel", message: "x", device_ids: [SW2] },
      },
    });
    const dialog = await openShare();
    await waitFor(() =>
      expect(within(dialog).getByRole("alert").textContent).toBe(
        `This chain cannot be shared: it ends at the Layer 1 switch ${I("sw-2")}, and a Layer 1 channel is never shared.`,
      ),
    );
  });

  it("says a chain past 100 cables is too long", async () => {
    serve({
      "c-a": { ...CHAIN_AB, shareable: false, refusal: { error: "sharing_chain_too_long", message: "x" } },
    });
    const dialog = await openShare();
    await waitFor(() =>
      expect(within(dialog).getByRole("alert").textContent).toBe(
        "This chain holds more than 100 cables, so its sharing cannot be changed.",
      ),
    );
  });
});

describe("Connections page sharing: refusals of the change", () => {
  async function shareAndRefuse(status: number, detail?: unknown) {
    answerPatch(status, detail);
    const dialog = await openShare();
    await within(dialog).findByRole("list", { name: "Cables of the chain" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Share chain" }));
    return screen.findByTestId("sharing-change-error");
  }

  it("422 for a chain that may not be shared, by device name", async () => {
    const error = await shareAndRefuse(422, {
      error: "sharing_not_switch_to_switch",
      message: "x",
      device_ids: [SERVER, PANEL],
    });
    expect(error.textContent).toBe(
      `This chain cannot be shared. Only a chain of cables between two different Layer 2 switches, through devices with no driver such as patch panels, can be shared; this one ends at ${I("server-1")} and ${I("panel-1")}.`,
    );
  });

  it("409 for unreleased wiring names the device, port, layer, and reservation", async () => {
    const error = await shareAndRefuse(409, {
      error: "sharing_ports_wired",
      message: "x",
      held: [
        { device_id: SW1, port: "eth1", layer: "L2", reservation_id: RES1 },
        { device_id: SW2, port: "eth9", layer: "L1", reservation_id: RES2 },
      ],
    });
    await waitFor(() =>
      expect(error.textContent).toBe(
        `Wiring on this chain is not released yet: ${I("sw-1")} ${I("eth1")} (L2) for ${I("BGP soak")} (${I("alice")}) and ${I("sw-2")} ${I("eth9")} (L1) for a reservation of ${I("bob")}. Share the chain once that wiring is released.`,
      ),
    );
  });

  it("409 for active reservations that wire it lists them, by a short id when one cannot be read", async () => {
    const unknown = "cccccccc-dddd-0000-0000-000000000009";
    const error = await shareAndRefuse(409, {
      error: "sharing_ports_claimed",
      message: "x",
      reservation_ids: [RES1, unknown],
    });
    await waitFor(() =>
      expect(error.textContent).toBe(
        `Active reservations wire a port of this chain: ${I("BGP soak")} (${I("alice")}) and reservation cccccccc. Share the chain once they end.`,
      ),
    );
  });

  it("409 for a chain that changed since it was shown reads it again", async () => {
    const error = await shareAndRefuse(409, {
      error: "sharing_chain_differs",
      message: "x",
      connection_ids: ["c-a", "c-b", "c-z"],
    });
    expect(error.textContent).toBe(CHAIN_CHANGED_TEXT);
    await waitFor(() => expect(chainReads.filter((id) => id === "c-a").length).toBeGreaterThanOrEqual(2));
  });

  it("409 for a chain that changed under the lock reads the same", async () => {
    const error = await shareAndRefuse(409, { error: "sharing_chain_changed", message: "x" });
    expect(error.textContent).toBe(CHAIN_CHANGED_TEXT);
  });

  it("503 shows the server's sentence, or says HERD could not check", async () => {
    const error = await shareAndRefuse(
      503,
      "Could not check the wiring of the chain's ports; nothing was changed. Retry the request.",
    );
    expect(error.textContent).toBe(
      "Could not check the wiring of the chain's ports; nothing was changed. Retry the request.",
    );
  });

  it("503 with no sentence says HERD could not check", async () => {
    const error = await shareAndRefuse(503);
    expect(error.textContent).toBe("HERD could not check the chain just now; nothing was changed. Try again.");
  });

  it("404 says the connection is gone", async () => {
    const error = await shareAndRefuse(404, "Connection not found");
    expect(error.textContent).toBe(CONNECTION_GONE_TEXT);
  });

  it("a 500 says the change may have been made", async () => {
    const error = await shareAndRefuse(500);
    expect(error.textContent).toBe(CHANGE_ANSWER_LOST_TEXT);
  });

  it("no answer at all says the change may have been made", async () => {
    server.use(http.patch("/api/cabling/connections/:id", () => HttpResponse.error()));
    const dialog = await openShare();
    await within(dialog).findByRole("list", { name: "Cables of the chain" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Share chain" }));
    expect((await screen.findByTestId("sharing-change-error")).textContent).toBe(CHANGE_ANSWER_LOST_TEXT);
  });

  it("a chain read HERD cannot answer shows the sentence and Retry, no confirm", async () => {
    server.use(
      http.get("/api/cabling/connections/:id/sharing-chain", () =>
        HttpResponse.json(
          { detail: "Could not read the chain's devices from inventory; nothing was changed. Retry the request." },
          { status: 503 },
        ),
      ),
    );
    const dialog = await openShare();
    expect(
      await within(dialog).findByText(
        "Could not read the chain's devices from inventory; nothing was changed. Retry the request.",
      ),
    ).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Share chain" })).toBeDisabled();
  });
});

describe("Connections page sharing: delete and create refusals", () => {
  it("a shared cable of a longer chain is refused in words", async () => {
    server.use(
      http.delete("/api/cabling/connections/:id", () =>
        HttpResponse.json({ detail: { error: "shared_chain_delete", message: "x" } }, { status: 409 }),
      ),
    );
    renderPage();
    await screen.findByText("eth1");
    fireEvent.click(within(rowOf("eth1")).getByRole("button", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(SHARED_CHAIN_DELETE_TEXT));
  });

  it("a delete whose cable's sharing changed meanwhile is refused in words", async () => {
    server.use(
      http.delete("/api/cabling/connections/:id", () =>
        HttpResponse.json({ detail: { error: "sharing_chain_changed", message: "x" } }, { status: 409 }),
      ),
    );
    renderPage();
    await screen.findByText("eth1");
    fireEvent.click(within(rowOf("eth1")).getByRole("button", { name: "Delete" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "The cable's sharing changed while it was being deleted, so nothing was deleted. Check the list and try again.",
      ),
    );
  });

  it("names the create refusal for a cable that would join a shared chain", async () => {
    const { createConnectionErrorText } = await import("@/lib/connectionSharing");
    const err = {
      isAxiosError: true,
      response: { status: 409, data: { detail: { error: "sharing_chain_joined", message: "x" } } },
    };
    expect(createConnectionErrorText(err)).toBe(JOINS_SHARED_CHAIN_TEXT);
    expect(createConnectionErrorText({ response: { status: 400, data: { detail: "Bad port" } } })).toBe(
      "Bad port",
    );
  });
});

describe("Connections page sharing: the shareable chains of the page", () => {
  it("lists each shareable chain once, by its cables, and skips the others", async () => {
    // Both cables of the panel chain on the page: the chain is still read once.
    rows = [TRUNK_A, TRUNK_B, SERVER_CABLE, SHARED_TRUNK];
    renderPage();
    await screen.findByText("eth1");
    fireEvent.click(screen.getByRole("button", { name: "Shareable chains" }));
    expect(screen.getByRole("button", { name: "Shareable chains" })).toHaveAttribute("aria-pressed", "true");
    const list = await screen.findByRole("list", { name: "Chains that can be shared" });
    const items = within(list).getAllByRole("listitem");
    expect(items.map((li) => li.textContent)).toEqual([
      "sw-1 eth1 to panel-1 p1, then panel-1 p2 to sw-2 eth9Can be sharedShare",
      "sw-1 eth7 to sw-2 eth7SharedMake exclusive",
    ]);
    // One read per chain: c-b is never asked, since c-a's chain holds it.
    expect(chainReads.sort()).toEqual(["c-a", "c-s", "c-x"]);

    fireEvent.click(within(items[0]).getByRole("button", { name: "Share" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("heading", { name: "Share chain" })).toBeInTheDocument();
  });

  it("says when no connection of the page lies on a shareable chain", async () => {
    rows = [SERVER_CABLE];
    renderPage();
    await screen.findByText("nic0");
    fireEvent.click(screen.getByRole("button", { name: "Shareable chains" }));
    expect(
      await screen.findByText("No connection on this page lies on a chain that can be shared."),
    ).toBeInTheDocument();
  });

  it("counts the connections it could not check and offers Retry", async () => {
    serve({ "c-a": CHAIN_AB, "c-b": CHAIN_AB });
    renderPage();
    await screen.findByText("eth1");
    fireEvent.click(screen.getByRole("button", { name: "Shareable chains" }));
    expect(await screen.findByText("2 connections could not be checked.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });
});

describe("Connections page sharing: the list after a change", () => {
  it("a share from the chain list turns its entry Shared, with Make exclusive", async () => {
    // The server's cables, changed by the PATCH: the page row c-a and the
    // off-page c-b. The list must be built from the rows read after the
    // change, not from the rows the page held before it.
    const store: Record<string, ReturnType<typeof cable>> = { "c-a": TRUNK_A, "c-b": TRUNK_B };
    rows = [TRUNK_A];
    server.use(
      http.get("/api/cabling/connections/:id", ({ params }) => {
        const found = store[String(params.id)];
        return found
          ? HttpResponse.json(found)
          : HttpResponse.json({ detail: "Connection not found" }, { status: 404 });
      }),
      http.patch("/api/cabling/connections/:id", async ({ request }) => {
        const body = (await request.json()) as { sharing: string; connection_ids: string[] };
        for (const id of body.connection_ids) store[id] = { ...store[id], sharing: body.sharing };
        rows = rows.map((r) => (body.connection_ids.includes(r.id) ? { ...r, sharing: body.sharing } : r));
        return HttpResponse.json(store["c-a"]);
      }),
    );
    renderPage();
    await screen.findByText("eth1");
    fireEvent.click(screen.getByRole("button", { name: "Shareable chains" }));
    const list = await screen.findByRole("list", { name: "Chains that can be shared" });
    const [entry] = within(list).getAllByRole("listitem");
    expect(entry.textContent).toBe("sw-1 eth1 to panel-1 p1, then panel-1 p2 to sw-2 eth9Can be sharedShare");
    fireEvent.click(within(entry).getByRole("button", { name: "Share" }));
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByRole("list", { name: "Cables of the chain" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Share chain" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Chain shared"));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await waitFor(() => {
      const after = screen.getByRole("list", { name: "Chains that can be shared" });
      expect(within(after).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
        "sw-1 eth1 to panel-1 p1, then panel-1 p2 to sw-2 eth9SharedMake exclusive",
      ]);
    });
  });
});

describe("Connections page sharing: the confirmation waits for the whole chain", () => {
  function serveCables(hold: (id: string, call: number) => Promise<void> | undefined) {
    const calls: Record<string, number> = {};
    server.use(
      http.get("/api/cabling/connections/:id", async ({ params }) => {
        const id = String(params.id);
        calls[id] = (calls[id] ?? 0) + 1;
        await hold(id, calls[id]);
        const found = [TRUNK_A, TRUNK_B].find((c) => c.id === id);
        return found
          ? HttpResponse.json(found)
          : HttpResponse.json({ detail: "Connection not found" }, { status: 404 });
      }),
    );
    return calls;
  }

  it("shows no list and no Confirm until every cable of the chain is read", async () => {
    const g = gate();
    const calls = serveCables((id) => (id === "c-b" ? g.held : undefined));
    const dialog = await openShare();
    await waitFor(() => expect(calls["c-a"]).toBe(1));
    await waitFor(() => expect(calls["c-b"]).toBe(1));
    expect(within(dialog).getByText("Reading the chain...")).toBeInTheDocument();
    expect(within(dialog).queryByRole("list", { name: "Cables of the chain" })).not.toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Share chain" })).toBeDisabled();
    g.release();
    await within(dialog).findByRole("list", { name: "Cables of the chain" });
    expect(within(dialog).getByRole("button", { name: "Share chain" })).toBeEnabled();
  });

  it("a cable that cannot be read shows Retry and no Confirm", async () => {
    server.use(
      http.get("/api/cabling/connections/:id", ({ params }) =>
        params.id === "c-b"
          ? HttpResponse.json({ detail: "boom" }, { status: 500 })
          : HttpResponse.json(TRUNK_A),
      ),
    );
    const dialog = await openShare();
    expect(
      await within(dialog).findByText("HERD could not read every cable of the chain. Try again."),
    ).toBeInTheDocument();
    expect(within(dialog).queryByRole("list", { name: "Cables of the chain" })).not.toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Share chain" })).toBeDisabled();
  });

  it.each(["the chain", "a cable"])(
    "while %s is read again after a refusal, shows no list and no Confirm",
    async (what) => {
      const g = gate();
      let chainCalls = 0;
      server.use(
        http.get("/api/cabling/connections/:id/sharing-chain", async () => {
          chainCalls += 1;
          if (what === "the chain" && chainCalls > 1) await g.held;
          return HttpResponse.json(CHAIN_AB);
        }),
      );
      const calls = serveCables((id, call) => (what === "a cable" && id === "c-b" && call > 1 ? g.held : undefined));
      answerPatch(409, { error: "sharing_chain_differs", message: "x", connection_ids: ["c-a", "c-b"] });
      const dialog = await openShare();
      await within(dialog).findByRole("list", { name: "Cables of the chain" });
      fireEvent.click(within(dialog).getByRole("button", { name: "Share chain" }));
      expect((await within(dialog).findByTestId("sharing-change-error")).textContent).toBe(CHAIN_CHANGED_TEXT);
      await waitFor(() =>
        expect(what === "the chain" ? chainCalls : calls["c-b"]).toBe(2),
      );
      expect(within(dialog).getByText("Reading the chain...")).toBeInTheDocument();
      expect(within(dialog).queryByRole("list", { name: "Cables of the chain" })).not.toBeInTheDocument();
      expect(within(dialog).getByRole("button", { name: "Share chain" })).toBeDisabled();
      g.release();
      await within(dialog).findByRole("list", { name: "Cables of the chain" });
      await waitFor(() => expect(within(dialog).getByRole("button", { name: "Share chain" })).toBeEnabled());
    },
  );
});

describe("Connections page sharing: reservation names", () => {
  it("looks up only the reservations it shows, each by its own id", async () => {
    const ids = Array.from({ length: 7 }, (_, i) => `dddddddd-0000-0000-0000-00000000000${i}`);
    const asked: string[] = [];
    server.use(
      http.get("/api/reservations/", ({ request }) => {
        const id = new URL(request.url).searchParams.get("id") ?? "";
        asked.push(id);
        // A server that ignored the id filter could answer another reservation
        // first; the lookup must take the one with the id.
        const decoy = { id: "eeeeeeee-0000-0000-0000-000000000000", purpose: `about ${id}`, owner_name: "mallory" };
        const real = { id, purpose: `run ${id.slice(-1)}`, owner_name: "carol" };
        return HttpResponse.json({ items: [decoy, real], total: 2, skip: 0, limit: 1 });
      }),
    );
    answerPatch(409, { error: "sharing_ports_claimed", message: "x", reservation_ids: ids });
    const dialog = await openShare();
    await within(dialog).findByRole("list", { name: "Cables of the chain" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Share chain" }));
    const named = [0, 1, 2, 3, 4].map((i) => `${I(`run ${i}`)} (${I("carol")})`).join(", ");
    await waitFor(() =>
      expect(screen.getByTestId("sharing-change-error").textContent).toBe(
        `Active reservations wire a port of this chain: ${named}, and 2 more. Share the chain once they end.`,
      ),
    );
    expect([...new Set(asked)].sort()).toEqual(ids.slice(0, 5));
  });

  it("a refusal that comes after the dialog was closed is told in a toast", async () => {
    const g = gate();
    server.use(
      http.patch("/api/cabling/connections/:id", async () => {
        await g.held;
        return HttpResponse.json(
          { detail: { error: "sharing_ports_claimed", message: "x", reservation_ids: [RES1, RES2] } },
          { status: 409 },
        );
      }),
    );
    const dialog = await openShare();
    await within(dialog).findByRole("list", { name: "Cables of the chain" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Share chain" }));
    await within(dialog).findByRole("button", { name: "Saving..." });
    fireEvent.click(within(dialog).getByRole("button", { name: "Close dialog" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    g.release();
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        `Active reservations wire a port of this chain: ${I("BGP soak")} (${I("alice")}) and a reservation of ${I("bob")}. Share the chain once they end.`,
      ),
    );
  });
});

describe("Connections page sharing: a success after the dialog was closed", () => {
  it("is told in a toast and leaves a dialog opened since open", async () => {
    const g = gate();
    server.use(
      http.patch("/api/cabling/connections/:id", async () => {
        await g.held;
        return HttpResponse.json({ ...TRUNK_A, sharing: "shared" });
      }),
    );
    const dialog = await openShare();
    await within(dialog).findByRole("list", { name: "Cables of the chain" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Share chain" }));
    await within(dialog).findByRole("button", { name: "Saving..." });
    fireEvent.click(within(dialog).getByRole("button", { name: "Close dialog" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    const sharedRow = screen.getAllByText("eth7")[0].closest("tr") as HTMLElement;
    fireEvent.click(within(sharedRow).getByRole("button", { name: "Make exclusive" }));
    const second = await screen.findByRole("dialog");
    expect(within(second).getByRole("heading", { name: "Make chain exclusive" })).toBeInTheDocument();
    g.release();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Chain shared"));
    expect(screen.getByRole("dialog")).toBe(second);
  });
});

describe("Connections page sharing: the scan's count and its end", () => {
  it("counts every connection of the page on a chain with a cable it could not read", async () => {
    rows = [TRUNK_A, TRUNK_B];
    serve({ "c-a": { ...CHAIN_AB, connection_ids: ["c-a", "c-b", "c-z"] } });
    renderPage();
    await screen.findByText("eth1");
    fireEvent.click(screen.getByRole("button", { name: "Shareable chains" }));
    expect(await screen.findByText("2 connections could not be checked.")).toBeInTheDocument();
    expect(chainReads).toEqual(["c-a"]);
  });

  it("stops reading once its signal is aborted", async () => {
    const controller = new AbortController();
    server.use(
      http.get("/api/cabling/connections/:id/sharing-chain", ({ params }) => {
        chainReads.push(String(params.id));
        controller.abort();
        return HttpResponse.json(CHAIN_S);
      }),
    );
    const page = [SERVER_CABLE, TRUNK_A, SHARED_TRUNK] as unknown as Connection[];
    await expect(scanSharingChains(page, controller.signal)).rejects.toBeDefined();
    expect(chainReads).toEqual(["c-s"]);
  });
});
