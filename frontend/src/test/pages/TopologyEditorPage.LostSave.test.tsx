import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { Node } from "@xyflow/react";
import { createQueryClient } from "@/lib/createQueryClient";
import type { CanvasData, CanvasNodeData } from "@/types/topology.types";

// Issue #1865 (TOPO-UI-41): a Save that got no usable answer. The topology is read
// again, and the page says one of three things: the Save was stored, it was not stored
// when read, or it may have been saved. The server here keeps one stored topology and
// takes a Save only onto its revision, as cabling does, so "the next Save meets no
// change of its own" is what the next Save gets, not only what it names.

const { toastError, toastSuccess, toastDismiss } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
  toastDismiss: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: Object.assign(vi.fn(), {
    error: toastError,
    success: toastSuccess,
    custom: vi.fn(),
    dismiss: toastDismiss,
  }),
}));
vi.mock("@xyflow/react", async () => {
  const actual = await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react");
  return {
    ...actual,
    ReactFlow: (props: { children?: React.ReactNode }) => <div>{props.children}</div>,
    Background: () => null,
    Controls: () => null,
    MiniMap: () => null,
  };
});
vi.mock("@/api/inventory", async () => {
  const actual = await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory");
  return { ...actual, hydrateCanvasNodes: (d: unknown) => Promise.resolve(d) };
});
vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({ EquipmentBrowser: () => null }));

import { MemoryDataRouter } from "../dataRouter";
import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { lostTopologyAnswers } from "../lostTopologyAnswers";
import { toastText } from "../toastText";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { useAuthStore } from "@/stores/authStore";
import { useTopologyStore } from "@/stores/topologyStore";
import {
  OVERWRITE_LABEL,
  SAVE_UNCONFIRMED_TEXT,
  TOPOLOGY_CHANGED_TITLE,
  saveUnconfirmedToastId,
} from "@/lib/topologySaveConflict";

const TOPO_ID = "topo-lost-1";
const TOAST_ID = saveUnconfirmedToastId(TOPO_ID);

function deviceNode(id: string): Node<CanvasNodeData> {
  return {
    id,
    type: "deviceNode",
    position: { x: 0.1, y: -0 },
    data: {
      device: { id: `d-${id}`, name: `d-${id}`, topology_type: "PHYSICAL", status: "AVAILABLE" },
      label: `d-${id}`,
      topologyType: "PHYSICAL",
    } as CanvasNodeData,
  };
}

const canvasOf = (...ids: string[]) => ({ nodes: ids.map(deviceNode), edges: [], selectedEdgeLayer: "L2" }) as CanvasData;

type Stored = { revision: number; canvas_data: unknown } & Record<string, unknown>;
type Put = { canvas_data: CanvasData; expected_revision: number; description?: string };

function held() {
  let release: () => void = () => {};
  const until = new Promise<void>((resolve) => {
    release = resolve;
  });
  return { until, release };
}

const LOAD: Stored = {
  id: TOPO_ID,
  name: "Lost lab",
  created_by: "u",
  owner_name: "u",
  created_at: "2026-05-01T00:00:00Z",
  updated_at: "2026-05-01T00:00:00Z",
  modified_by: null,
  revision: 3,
  canvas_data: canvasOf("loaded"),
};

/**
 * Cabling with one topology. `onPut` runs for each Save before it is judged: the
 * Response it answers is sent instead, so a lost answer says itself, by calling
 * `lab.take` or not, whether the Save was stored. `onRead` does the same for each read.
 */
function serve() {
  const lab = {
    stored: LOAD,
    puts: [] as Put[],
    reads: 0,
    onPut: async (_body: Put): Promise<Response | void> => {},
    onRead: async (): Promise<Response | void> => {},
    write: (canvas: unknown) => {
      lab.stored = { ...lab.stored, revision: lab.stored.revision + 1, canvas_data: canvas };
    },
  };
  server.use(
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
    http.get("/api/inventory/templates", () => HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 })),
    http.get(`/api/cabling/topologies/${TOPO_ID}/versions`, () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 200 }),
    ),
    http.get(`/api/cabling/topologies/${TOPO_ID}`, async () => {
      lab.reads += 1;
      const answered = lab.stored;
      return (await lab.onRead()) ?? HttpResponse.json(answered);
    }),
    http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
      const body = (await request.json()) as Put;
      lab.puts.push(body);
      const other = await lab.onPut(body);
      if (other) return other;
      if (body.expected_revision !== lab.stored.revision) {
        return HttpResponse.json(
          { detail: { error: "topology_changed", message: "changed", current_revision: lab.stored.revision } },
          { status: 409 },
        );
      }
      lab.write(body.canvas_data);
      return HttpResponse.json(lab.stored);
    }),
  );
  return lab;
}

/** The editor open on the stored topology, with one device added since. */
async function openWithAnEdit() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 30_000 }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={[`/topology/${TOPO_ID}`]}>
        <Routes>
          <Route path="/topology/:id" element={<TopologyEditorPage />} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
  await screen.findByText("Lost lab");
  await waitForCanvasReady();
  act(() => useTopologyStore.setState({ nodes: canvasOf("loaded", "added").nodes }));
  expect(isUnsaved()).toBe(true);
  return client;
}

const saveButton = () => screen.getByRole("button", { name: "Save" });
const pressSave = () => fireEvent.click(saveButton());
const conflictDialog = () => screen.queryByRole("dialog", { name: TOPOLOGY_CHANGED_TITLE });
const shownNodes = () => useTopologyStore.getState().nodes.map((n) => n.id);
const errors = () => toastError.mock.calls.map(([message, options]) => [toastText(message), options]);
const successes = () => toastSuccess.mock.calls.map(([message]) => message);
const UNTIL_DISMISSED = { duration: Infinity, id: TOAST_ID };

function isUnsaved(): boolean {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

/** The next Save, answered as cabling answers it: its revision, and whether it was taken. */
async function saveAgain(lab: ReturnType<typeof serve>) {
  lab.onPut = async () => {};
  lab.onRead = async () => {};
  toastSuccess.mockClear();
  const before = lab.puts.length;
  await waitFor(() => expect(saveButton()).toBeEnabled());
  pressSave();
  await waitFor(() => expect(lab.puts).toHaveLength(before + 1));
  await waitFor(() => expect(successes().length > 0 || conflictDialog() !== null).toBe(true));
  return { named: lab.puts[before].expected_revision, taken: conflictDialog() === null };
}

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});
beforeEach(() => {
  // The unsaved-changes guard counts only for a signed-in user (TOPO-UI-28).
  useAuthStore.setState({ isAuthenticated: true } as never);
});
afterEach(() => {
  vi.clearAllMocks();
  useAuthStore.setState({ isAuthenticated: false } as never);
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

// The answer's revision is none the server holds, so an answer read by mistake shows.
const LOST = lostTopologyAnswers({ ...LOAD, revision: 40 });

describe("a Save with no usable answer (issue #1865)", () => {
  it.each(LOST)("after %s, a stored Save reads as saved, and the next Save meets no change of its own", async (_name, lost) => {
    const lab = serve();
    const client = await openWithAnEdit();
    lab.onPut = async (body) => {
      lab.write(body.canvas_data);
      return lost();
    };
    pressSave();
    await waitFor(() => expect(successes()).toEqual(["Topology saved"]));
    expect(errors()).toEqual([]);
    expect(conflictDialog()).toBeNull();
    await waitFor(() => expect(isUnsaved()).toBe(false));
    expect((client.getQueryData(["topologies", TOPO_ID]) as Stored).revision).toBe(4);
    expect(await saveAgain(lab)).toEqual({ named: 4, taken: true });
  });

  it.each(LOST)("after %s, a Save that was not stored says so until dismissed, and the edits stay unsaved", async (_name, lost) => {
    const lab = serve();
    await openWithAnEdit();
    lab.onPut = async () => lost();
    pressSave();
    await waitFor(() => expect(errors()).toEqual([[SAVE_UNCONFIRMED_TEXT["not stored"], UNTIL_DISMISSED]]));
    expect(successes()).toEqual([]);
    expect(shownNodes()).toEqual(["loaded", "added"]);
    expect(isUnsaved()).toBe(true);
    expect(await saveAgain(lab)).toEqual({ named: 3, taken: true });
  });

  it.each(LOST)("after %s, a topology that cannot be read again may have been saved, and the next Save names the revision on screen", async (_name, lost) => {
    const lab = serve();
    await openWithAnEdit();
    lab.onPut = async (body) => {
      lab.write(body.canvas_data);
      return lost();
    };
    lab.onRead = async () => HttpResponse.json({ detail: "boom" }, { status: 500 });
    pressSave();
    await waitFor(() => expect(errors()).toEqual([[SAVE_UNCONFIRMED_TEXT.unread, UNTIL_DISMISSED]]));
    expect(successes()).toEqual([]);
    expect(shownNodes()).toEqual(["loaded", "added"]);
    expect(await saveAgain(lab)).toEqual({ named: 3, taken: false });
  });

  it("a refusal is an answer: the topology is not read again", async () => {
    const lab = serve();
    await openWithAnEdit();
    const reads = lab.reads;
    lab.onPut = async () => HttpResponse.json({ detail: "Not authorized to update this topology" }, { status: 403 });
    pressSave();
    await waitFor(() => expect(errors()).toEqual([["Not authorized to update this topology", undefined]]));
    await waitFor(() => expect(saveButton()).toBeEnabled());
    expect(lab.reads).toBe(reads);
  });

  it("another person's save that came first is not adopted: the next Save is refused", async () => {
    const lab = serve();
    await openWithAnEdit();
    lab.onPut = async () => {
      lab.write(canvasOf("theirs"));
      return HttpResponse.error();
    };
    pressSave();
    await waitFor(() => expect(errors()).toEqual([[SAVE_UNCONFIRMED_TEXT["not stored"], UNTIL_DISMISSED]]));
    expect(await saveAgain(lab)).toEqual({ named: 3, taken: false });
    expect(lab.stored.canvas_data).toEqual(canvasOf("theirs"));
  });

  it("a stored Save that another write of the row followed is adopted at the revision read", async () => {
    const lab = serve();
    await openWithAnEdit();
    lab.onPut = async (body) => {
      lab.write(body.canvas_data);
      lab.write(body.canvas_data); // a rename moves the revision and leaves the canvas
      return HttpResponse.error();
    };
    pressSave();
    await waitFor(() => expect(successes()).toEqual(["Topology saved"]));
    expect(await saveAgain(lab)).toEqual({ named: 5, taken: true });
  });

  it("a Save that changed nothing and was not stored is not taken for a stored one", async () => {
    // The stored canvas equals the sent one, so only the revision tells.
    const lab = serve();
    await openWithAnEdit();
    act(() => useTopologyStore.setState({ nodes: canvasOf("loaded").nodes }));
    lab.onPut = async () => HttpResponse.error();
    pressSave();
    await waitFor(() => expect(errors()).toEqual([[SAVE_UNCONFIRMED_TEXT["not stored"], UNTIL_DISMISSED]]));
    expect(successes()).toEqual([]);
  });

  it("until the topology is read again the button reads Saving... and sends no second Save, and an edit made then stays unsaved", async () => {
    const lab = serve();
    await openWithAnEdit();
    const read = held();
    lab.onPut = async (body) => {
      lab.write(body.canvas_data);
      return HttpResponse.error();
    };
    lab.onRead = () => read.until;
    const reads = lab.reads;
    pressSave();
    await waitFor(() => expect(lab.reads).toBe(reads + 1));
    const saving = screen.getByRole("button", { name: "Saving..." });
    expect(saving).toBeDisabled();
    fireEvent.click(saving);
    expect([...errors(), ...successes()]).toEqual([]);
    act(() => useTopologyStore.setState({ nodes: canvasOf("loaded", "added", "later").nodes }));

    read.release();
    await waitFor(() => expect(successes()).toEqual(["Topology saved"]));
    expect(lab.puts).toHaveLength(1);
    expect(shownNodes()).toEqual(["loaded", "added", "later"]);
    expect(isUnsaved()).toBe(true);
    expect(await saveAgain(lab)).toEqual({ named: 4, taken: true });
  });

  it("a read of the topology already out when the Save is sent does not judge it", async () => {
    const lab = serve();
    const client = await openWithAnEdit();
    const early = held();
    lab.onRead = () => early.until;
    const reads = lab.reads;
    void client.refetchQueries({ queryKey: ["topologies", TOPO_ID], exact: true });
    await waitFor(() => expect(lab.reads).toBe(reads + 1));
    lab.onRead = async () => {};
    lab.onPut = async (body) => {
      lab.write(body.canvas_data);
      return HttpResponse.error();
    };
    pressSave();
    try {
      await waitFor(() => expect(successes()).toEqual(["Topology saved"]));
    } finally {
      early.release();
    }
    expect(errors()).toEqual([]);
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect((client.getQueryData(["topologies", TOPO_ID]) as Stored).revision).toBe(4);
  });

  it("the description is cleared when the Save was stored, and kept when it was not", async () => {
    const lab = serve();
    await openWithAnEdit();
    const field = screen.getByLabelText<HTMLInputElement>("Version description");
    fireEvent.change(field, { target: { value: "adds a switch" } });
    lab.onPut = async () => HttpResponse.error();
    pressSave();
    await waitFor(() => expect(errors()).toHaveLength(1));
    expect(field.value).toBe("adds a switch");
    lab.onPut = async (body) => {
      lab.write(body.canvas_data);
      return HttpResponse.error();
    };
    await waitFor(() => expect(saveButton()).toBeEnabled());
    pressSave();
    await waitFor(() => expect(successes()).toEqual(["Topology saved"]));
    expect(lab.puts.map((p) => p.description)).toEqual(["adds a switch", "adds a switch"]);
    await waitFor(() => expect(field.value).toBe(""));
  });

  it("the next Save takes the message down before it is sent", async () => {
    const lab = serve();
    await openWithAnEdit();
    lab.onPut = async () => HttpResponse.error();
    pressSave();
    await waitFor(() => expect(errors()).toHaveLength(1));
    toastDismiss.mockClear();
    const put = held();
    lab.onPut = () => put.until;
    await waitFor(() => expect(saveButton()).toBeEnabled());
    pressSave();
    await waitFor(() => expect(lab.puts).toHaveLength(2));
    expect(toastDismiss.mock.calls).toEqual([[TOAST_ID]]);
    put.release();
    await waitFor(() => expect(successes()).toEqual(["Topology saved"]));
  });
});

describe("an Overwrite with no usable answer (issue #1865)", () => {
  async function refused() {
    const lab = serve();
    await openWithAnEdit();
    lab.write(canvasOf("theirs")); // revision 4
    pressSave();
    const dialog = await screen.findByRole("dialog", { name: TOPOLOGY_CHANGED_TITLE });
    return { lab, dialog };
  }
  const overwrite = (dialog: HTMLElement) => within(dialog).getByRole("button", { name: OVERWRITE_LABEL });

  it("that was stored closes the dialog and reads as saved", async () => {
    const { lab, dialog } = await refused();
    const read = held();
    lab.onPut = async (body) => {
      lab.write(body.canvas_data);
      return HttpResponse.error();
    };
    lab.onRead = () => read.until;
    const reads = lab.reads;
    fireEvent.click(overwrite(dialog));
    await waitFor(() => expect(lab.reads).toBe(reads + 1));
    for (const control of within(dialog).getAllByRole("button")) expect(control).toBeDisabled();
    read.release();
    await waitFor(() => expect(conflictDialog()).toBeNull());
    expect(successes()).toEqual(["Topology saved"]);
    expect(errors()).toEqual([]);
    expect(await saveAgain(lab)).toEqual({ named: 5, taken: true });
  });

  it.each([
    ["was not stored", "not stored", false],
    ["may have been saved", "unread", true],
  ] as const)("that %s says so and keeps the dialog, whose next Overwrite names the same revision", async (_name, found, unread) => {
    const { lab, dialog } = await refused();
    lab.onPut = async () => HttpResponse.error();
    if (unread) lab.onRead = async () => HttpResponse.error();
    fireEvent.click(overwrite(dialog));
    await waitFor(() => expect(errors()).toEqual([[SAVE_UNCONFIRMED_TEXT[found], UNTIL_DISMISSED]]));
    expect(conflictDialog()).toBeInTheDocument();
    await waitFor(() => expect(overwrite(dialog)).toBeEnabled());
    lab.onPut = async () => {};
    lab.onRead = async () => {};
    fireEvent.click(overwrite(dialog));
    await waitFor(() => expect(conflictDialog()).toBeNull());
    expect(lab.puts.map((p) => p.expected_revision)).toEqual([3, 4, 4]);
  });
});
