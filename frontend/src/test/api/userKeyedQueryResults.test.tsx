import { http, HttpResponse } from "msw";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { describe, expect, it } from "vitest";

import { createQueryClient } from "@/lib/createQueryClient";
import { useDevice, useDevicesByIds, usePaginatedDevices } from "@/api/inventory";
import { usePorts } from "@/api/ports";
import { useDeviceConfigVersion } from "@/api/deviceConfig";
import { useTopology, useTopologyVersion } from "@/api/topologies";
import { useTopologyTemplate } from "@/api/topologyTemplates";
import { useReservationFork } from "@/api/reservations";
import { server } from "../mocks/server";
import { INHERITED_MEMBER_NAMES, ownEntries } from "../inheritedMemberNames";

// Issue #1778: every query result that carries an object whose keys a user
// chose keeps each entry as the server returned it, through a refetch that
// changes it, whatever the key is named. The structural sharing, which keeps
// an own `__proto__` entry the library's would drop, is the client's
// (createQueryClient), so it is the same for every query; the rows below are
// the reads whose data holds
// such an object: a device's or port's template field data (the device detail,
// list, and batch reads, and the port list), a device config version's
// config, and the free-form `attrs` of a network element in a canvas (a
// topology, a topology version, a topology template, and a reservation fork).
// A device template holds its field keys as values in a list, not as object
// keys, and the other results are keyed by the code, not a user.

const KEYS = [...INHERITED_MEMBER_NAMES, "hostname"];

/** A user-keyed object holding `${prefix}-${key}` under every key, built as a response is. */
function userKeyed(prefix: string): Record<string, unknown> {
  return ownEntries(KEYS, (key) => `${prefix}-${key}`);
}

function canvas(attrs: Record<string, unknown>) {
  return {
    nodes: [
      {
        id: "n1",
        type: "networkElementNode",
        position: { x: 0, y: 0 },
        data: { element: { id: "el-1", element_type: "subnet", label: "Subnet", attrs } },
      },
    ],
    edges: [],
  };
}

type Data = Record<string, unknown> & Array<unknown>;

interface Row {
  name: string;
  method: "get" | "post";
  url: string;
  body: (userObject: Record<string, unknown>) => unknown;
  use: () => { data: unknown; refetch: () => Promise<unknown>; isSuccess: boolean };
  pick: (data: Data) => Record<string, unknown>;
}

const attrsOf = (data: Data) =>
  (data.canvas_data as ReturnType<typeof canvas>).nodes[0].data.element.attrs;

const ROWS: Row[] = [
  {
    name: "device detail field_data",
    method: "get",
    url: "/api/inventory/devices/d1",
    body: (o) => ({ id: "d1", name: "edge-01", field_data: o }),
    use: () => useDevice("d1"),
    pick: (d) => d.field_data as Record<string, unknown>,
  },
  {
    name: "device list field_data",
    method: "get",
    url: "/api/inventory/devices",
    body: (o) => ({ items: [{ id: "d1", name: "edge-01", field_data: o }], total: 1, skip: 0, limit: 50 }),
    use: () => usePaginatedDevices(),
    pick: (d) => (d.items as Array<{ field_data: Record<string, unknown> }>)[0].field_data,
  },
  {
    name: "device batch field_data",
    method: "post",
    url: "/api/inventory/devices/batch",
    body: (o) => ({ items: [{ id: "d1", name: "edge-01", field_data: o }] }),
    use: () => useDevicesByIds(["d1"]),
    pick: (d) => (d[0] as { field_data: Record<string, unknown> }).field_data,
  },
  {
    name: "port list field_data",
    method: "get",
    url: "/api/inventory/devices/d1/ports",
    body: (o) => [{ id: "p1", device_id: "d1", name: "eth0", field_data: o }],
    use: () => usePorts("d1"),
    pick: (d) => (d[0] as { field_data: Record<string, unknown> }).field_data,
  },
  {
    name: "device config version config",
    method: "get",
    url: "/api/inventory/devices/d1/config-versions/v1",
    body: (o) => ({ id: "v1", device_id: "d1", config: o }),
    use: () => useDeviceConfigVersion("d1", "v1"),
    pick: (d) => d.config as Record<string, unknown>,
  },
  {
    name: "topology canvas element attrs",
    method: "get",
    url: "/api/cabling/topologies/t1",
    body: (o) => ({ id: "t1", name: "t", canvas_data: canvas(o) }),
    use: () => useTopology("t1"),
    pick: attrsOf,
  },
  {
    name: "topology version canvas element attrs",
    method: "get",
    url: "/api/cabling/topologies/t1/versions/v1",
    body: (o) => ({ id: "v1", topology_id: "t1", canvas_data: canvas(o) }),
    use: () => useTopologyVersion("t1", "v1"),
    pick: attrsOf,
  },
  {
    name: "topology template canvas element attrs",
    method: "get",
    url: "/api/cabling/templates/tt1",
    body: (o) => ({ id: "tt1", name: "tpl", canvas_data: canvas(o) }),
    use: () => useTopologyTemplate("tt1"),
    pick: attrsOf,
  },
  {
    name: "reservation fork canvas element attrs",
    method: "get",
    url: "/api/reservations/r1/fork",
    body: (o) => ({ id: "f1", reservation_id: "r1", canvas_data: canvas(o), connections: [], versions: [] }),
    use: () => useReservationFork("r1"),
    pick: attrsOf,
  },
];

function serve(row: Row, prefix: string) {
  const respond = () => HttpResponse.json(row.body(userKeyed(prefix)) as Record<string, unknown>);
  server.use(row.method === "get" ? http.get(row.url, respond) : http.post(row.url, respond));
}

function expectAll(object: Record<string, unknown>, prefix: string) {
  expect(Object.keys(object)).toEqual(KEYS);
  for (const key of KEYS) expect(Object.getOwnPropertyDescriptor(object, key)?.value).toBe(`${prefix}-${key}`);
  expect(Object.getPrototypeOf(object)).toBe(Object.prototype);
}

describe("query results keep user-keyed entries through a refetch (issue #1778)", () => {
  it.each(ROWS.map((row) => [row.name, row] as const))("%s", async (_name, row) => {
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    serve(row, "v");
    const { result } = renderHook(() => row.use(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expectAll(row.pick(result.current.data as Data), "v");

    // Two refetches that change every value: each one merges into the cached copy.
    for (const prefix of ["w", "x"]) {
      serve(row, prefix);
      await act(() => result.current.refetch());
      await waitFor(() => expect(row.pick(result.current.data as Data).hostname).toBe(`${prefix}-hostname`));
      expectAll(row.pick(result.current.data as Data), prefix);
    }
    client.clear();
  });
});
