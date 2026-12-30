import { http, HttpResponse, type HttpHandler } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { onlineManager, QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createQueryClient } from "@/lib/createQueryClient";
import {
  OTHER_DEVICE,
  SOURCE_DEVICE,
  SOURCE_PORTS,
  TARGET_DEVICE,
  TARGET_PORTS,
  connectionFixture,
} from "../fixtures/wiringFixtures";

// The port picker sends two requests for each device: its ports and its
// connections. These tests run the real hooks and lose, delay, or spoil each of
// them in turn, in every dialog that picks a port (TOPO-WIRE-11).

const AUTH_STATE = {
  user: { id: "1", role: "admin", username: "u", email: "u@b.c" },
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
import { MultiConnectDialog } from "@/components/admin/connections/MultiConnectDialog";
import { ElementAttachDialog } from "@/components/topology-editor/ElementAttachDialog";
import { QuickConnectPopover } from "@/components/topology-editor/QuickConnectPopover";
import { WiringDialog } from "@/components/topology-editor/WiringDialog";

const NAMES: Record<string, string> = {
  [SOURCE_DEVICE]: "spine-1",
  [TARGET_DEVICE]: "leaf-2",
  [OTHER_DEVICE]: "core-3",
};
const PORTS: Record<string, unknown> = {
  [SOURCE_DEVICE]: SOURCE_PORTS,
  [TARGET_DEVICE]: TARGET_PORTS,
  [OTHER_DEVICE]: [{ ...SOURCE_PORTS[0], id: "op1", device_id: OTHER_DEVICE, name: "xe-1" }],
};

type Read = "ports" | "connections";
type Answer = () => Response | Promise<Response>;

const portsOf = (id: string) => HttpResponse.json(PORTS[id] as never);
const noConnections = () => HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 });

/** Answers `read` of `deviceId` with `answer`; every other device's read is left to the next handler. */
function answering(read: Read, deviceId: string, answer: Answer): HttpHandler {
  if (read === "ports") return http.get(`/api/inventory/devices/${deviceId}/ports`, answer);
  return http.get("/api/cabling/connections", ({ request }) =>
    new URL(request.url).searchParams.get("device_id") === deviceId ? answer() : undefined,
  );
}

beforeEach(() => {
  server.use(
    http.get("/api/inventory/devices/:id/ports", ({ params }) => portsOf(String(params.id))),
    http.get("/api/cabling/connections", noConnections),
    http.get("/api/inventory/devices", () => {
      const items = Object.entries(NAMES).map(([id, name]) => ({ id, name, topology_type: "PHYSICAL" }));
      return HttpResponse.json({ items, total: items.length, skip: 0, limit: 20 });
    }),
  );
});
afterEach(() => onlineManager.setOnline(true));

let client: QueryClient;
function withClient(node: React.ReactNode) {
  client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}>{node}</QueryClientProvider>);
}

async function pickDevice(label: string, deviceId: string) {
  fireEvent.change(screen.getByLabelText(`Search ${label}`), { target: { value: "de" } });
  fireEvent.click(await screen.findByRole("button", { name: NAMES[deviceId] }));
}

const pair = {
  sourceDeviceId: SOURCE_DEVICE,
  sourceDeviceName: "spine-1",
  targetDeviceId: TARGET_DEVICE,
  targetDeviceName: "leaf-2",
  defaultLayer: "L2" as const,
};
const handlers = () => ({ onConfirm: vi.fn(), onCancel: vi.fn() });

const DIALOGS = [
  {
    dialog: "the wiring dialog",
    devices: [SOURCE_DEVICE, TARGET_DEVICE],
    confirm: /^Add/,
    open: async (beforeReads: () => void) => {
      beforeReads();
      withClient(
        <WiringDialog open {...pair} sourceTopologyType="PHYSICAL" targetTopologyType="PHYSICAL" {...handlers()} />,
      );
    },
  },
  {
    dialog: "the multi-connection dialog",
    devices: [SOURCE_DEVICE, TARGET_DEVICE],
    confirm: /^Create/,
    open: async (beforeReads: () => void) => {
      withClient(<MultiConnectDialog open onSubmit={vi.fn()} onReadAgain={vi.fn()} onSuccess={vi.fn()} onCancel={vi.fn()} />);
      for (const label of ["Search Device A", "Search Device B"]) {
        fireEvent.change(screen.getByLabelText(label), { target: { value: "de" } });
      }
      await waitFor(() => expect(screen.getAllByRole("button", { name: "spine-1" })).toHaveLength(2));
      beforeReads();
      fireEvent.click(screen.getAllByRole("button", { name: "spine-1" })[0]);
      fireEvent.click(screen.getByRole("button", { name: "leaf-2" }));
    },
  },
  {
    dialog: "the quick connect",
    devices: [SOURCE_DEVICE, TARGET_DEVICE],
    confirm: "Connect",
    open: async (beforeReads: () => void) => {
      beforeReads();
      withClient(<QuickConnectPopover open {...pair} {...handlers()} onEscalate={vi.fn()} />);
    },
  },
  {
    dialog: "the element attach dialog",
    devices: [SOURCE_DEVICE],
    confirm: /^Attach/,
    open: async (beforeReads: () => void) => {
      beforeReads();
      withClient(
        <ElementAttachDialog
          open
          deviceId={SOURCE_DEVICE}
          deviceName="spine-1"
          deviceTopologyType="PHYSICAL"
          elementLabel="Mgmt"
          elementType="subnet"
          {...handlers()}
        />,
      );
    },
  },
];

const detail = (status: number, text: string): Answer => () =>
  HttpResponse.json({ detail: text }, { status });
const body = (value: unknown): Answer => () => HttpResponse.json(value as never);
const UNREADABLE = "The server's answer could not be read.";

/** Each way a read ends with nothing to show, and the reason the dialog gives. */
const LOST: [string, Answer, string][] = [
  ["got no answer", () => HttpResponse.error(), "The server did not answer."],
  ["was refused with 403", detail(403, "Not your device"), "Not your device"],
  ["was refused with 404", detail(404, "Device not found"), "Device not found"],
  ["failed with 500", detail(500, "it broke"), "it broke"],
  ["failed with 503 and no reason", () => new HttpResponse(null, { status: 503 }), "HTTP 503"],
  ["answered an empty body", () => new HttpResponse(null, { status: 200 }), UNREADABLE],
  ["answered null", body(null), UNREADABLE],
  ["answered an object of another kind", body({ status: "ok" }), UNREADABLE],
  ["answered a web page", () => HttpResponse.html("<html></html>"), UNREADABLE],
];
/** A list whose entries are something else: one shape for each read. */
const FOREIGN: Record<Read, unknown> = {
  ports: [{ detail: "x" }],
  connections: { items: [{ detail: "x" }], total: 1, skip: 0, limit: 500 },
};

/** Each count that says a device has no ports, or none free. */
const NOTHING_THERE = /\b0 (ports,|source|target|on A|on B)/;

const pickable = () =>
  screen
    .queryAllByTestId(/^port-row-/)
    .filter((r) => r.getAttribute("aria-disabled") === "false").length +
  screen.queryAllByRole<HTMLSelectElement>("combobox").filter((s) => !s.disabled).length;

describe.each(DIALOGS)("$dialog", ({ devices, confirm, open }) => {
  const reads = devices.flatMap((id) => (["ports", "connections"] as const).map((read) => ({ id, read })));
  const cases = reads.flatMap(({ id, read }) =>
    [...LOST, ["answered a list of something else", body(FOREIGN[read]), UNREADABLE] as const].map(
      ([what, answer, reason]) => ({ id, read, what, answer, reason }),
    ),
  );

  it.each(cases)("the $read of $id $what: says so, offers nothing, and Retry brings the ports", async (c) => {
    server.use(answering(c.read, c.id, c.answer));
    await open(() => {});
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(`Could not load this device's ${c.read}. `);
    expect(alert).toHaveTextContent(c.reason);
    expect(screen.queryByText("No ports configured")).not.toBeInTheDocument();
    expect(screen.queryByText(NOTHING_THERE)).not.toBeInTheDocument();
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(pickable()).toBe(0);
    expect(screen.getByRole("button", { name: confirm })).toBeDisabled();

    server.use(
      answering(c.read, c.id, c.read === "ports" ? () => portsOf(c.id) : noConnections),
    );
    fireEvent.click(within(alert).getByRole("button"));
    await waitFor(() => expect(pickable()).toBeGreaterThan(0));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it.each(reads)("the $read of $id not answered yet: nothing can be picked, and nothing reads as empty", async ({ id, read }) => {
    let answer = () => {};
    const waited = new Promise<void>((resolve) => (answer = resolve));
    server.use(
      answering(read, id, async () => {
        await waited;
        return read === "ports" ? portsOf(id) : noConnections();
      }),
    );
    await open(() => {});
    await waitFor(() => expect(client.isFetching()).toBe(1));
    expect(pickable()).toBe(0);
    expect(screen.getAllByText("Loading ports...")).toHaveLength(1);
    expect(screen.queryByText("No ports configured")).not.toBeInTheDocument();
    expect(screen.queryByText(NOTHING_THERE)).not.toBeInTheDocument();
    answer();
    await waitFor(() => expect(pickable()).toBeGreaterThan(0));
  });

  it("both reads of a device failed: the ports' failure is the one shown", async () => {
    server.use(
      answering("ports", SOURCE_DEVICE, detail(500, "no ports")),
      answering("connections", SOURCE_DEVICE, detail(500, "no cables")),
    );
    await open(() => {});
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load this device's ports. no ports");
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.getByRole("alert")).toHaveTextContent("no ports");
  });

  it("with no network the reads wait: the ports are loading, never none", async () => {
    await open(() => onlineManager.setOnline(false));
    expect(screen.getAllByText("Loading ports...")).toHaveLength(devices.length);
    expect(screen.queryByText("No ports configured")).not.toBeInTheDocument();
    expect(pickable()).toBe(0);
  });

  it.each(reads)("a later read of the $read of $id that fails keeps the ports, and says they may be old", async ({ id, read }) => {
    await open(() => {});
    await waitFor(() => expect(pickable()).toBeGreaterThan(0));
    const before = pickable();
    server.use(answering(read, id, detail(500, "it broke")));
    const key = read === "ports" ? ["ports", id] : ["connections", "device", id];
    await act(() => client.invalidateQueries({ queryKey: key }));
    const notice = await screen.findByRole("status");
    expect(notice).toHaveTextContent(`Could not refresh this device's ${read}. it broke`);
    expect(pickable()).toBe(before);
    server.use(answering(read, id, read === "ports" ? () => portsOf(id) : noConnections));
    fireEvent.click(within(notice).getByRole("button"));
    await waitFor(() => expect(screen.queryByRole("status")).not.toBeInTheDocument());
  });
});

describe("the multi-connection dialog", () => {
  it("a side with no device is not being read: it says what is missing, and the other side can be picked", async () => {
    withClient(<MultiConnectDialog open onSubmit={vi.fn()} onReadAgain={vi.fn()} onSuccess={vi.fn()} onCancel={vi.fn()} />);
    const oneToOne = screen.getByRole("button", { name: "Connect 1:1 in order" });
    expect(screen.queryByText("Loading ports...")).not.toBeInTheDocument();
    fireEvent.click(oneToOne);
    expect(screen.getByRole("alert")).toHaveTextContent("Pick a device on each side first");
    await pickDevice("Device A", SOURCE_DEVICE);
    await waitFor(() => expect(pickable()).toBe(3));
    expect(screen.getByText("Pick a device on each side to list its ports")).toBeInTheDocument();
    expect(screen.getByText("Free ports: 3 on A, 0 on B")).toBeInTheDocument();
    fireEvent.click(oneToOne);
    expect(screen.getByRole("alert")).toHaveTextContent("Pick a device on each side first");
  });

  it.each(["ports", "connections"] as const)(
    "an answer to the %s that comes after another device was picked changes nothing",
    async (read) => {
      let answer = () => {};
      const waited = new Promise<void>((resolve) => (answer = resolve));
      const cable = connectionFixture("late", SOURCE_DEVICE, "eth1", TARGET_DEVICE, "0/0/1");
      server.use(
        answering(read, SOURCE_DEVICE, async () => {
          await waited;
          return read === "ports"
            ? portsOf(SOURCE_DEVICE)
            : HttpResponse.json({ items: [cable], total: 1, skip: 0, limit: 500 });
        }),
      );
      withClient(<MultiConnectDialog open onSubmit={vi.fn()} onReadAgain={vi.fn()} onSuccess={vi.fn()} onCancel={vi.fn()} />);
      await pickDevice("Device A", SOURCE_DEVICE);
      fireEvent.click(screen.getByRole("button", { name: "Change" }));
      await pickDevice("Device A", OTHER_DEVICE);
      await pickDevice("Device B", TARGET_DEVICE);
      await waitFor(() => expect(pickable()).toBe(4));
      answer();
      await waitFor(() => expect(client.isFetching()).toBe(0));
      const column = screen.getByTestId("port-column-source");
      expect(within(column).getByText("core-3")).toBeInTheDocument();
      expect(within(column).getAllByTestId(/^port-row-/).map((r) => r.dataset.portId)).toEqual(["op1"]);
      expect(within(column).getByText("1 port, 0 cabled")).toBeInTheDocument();
      expect(pickable()).toBe(4);
    },
  );
});
