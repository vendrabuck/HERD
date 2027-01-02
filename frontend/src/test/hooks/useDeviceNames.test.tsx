import { http, HttpResponse } from "msw";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it } from "vitest";

import { createQueryClient } from "@/lib/createQueryClient";
import { useDeviceNames } from "@/hooks/useDeviceNames";
import { useAuthStore } from "@/stores/authStore";
import { server } from "../mocks/server";

// Issue #2141: THE source of names for a set of device ids on a reservation
// screen. The listing first, then one batch read for exactly the ids it lacks.

const DUT = "aaaaaaaa-0000-4000-8000-000000000001";
const INSTANCE = "bbbbbbbb-0000-4000-8000-000000000002";
const SWITCH = "cccccccc-0000-4000-8000-000000000003";
const GONE = "dddddddd-0000-4000-8000-000000000004";

let listReads: number;
let batchBodies: string[][];

function setRole(role: string) {
  useAuthStore.setState({
    user: { id: "me", role, username: "u", email: "u@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
}

function listing(items: Array<{ id: string; name: string }> | "fail", held?: Promise<void>) {
  return http.get("/api/inventory/devices", async () => {
    listReads += 1;
    if (held) await held;
    if (items === "fail") return HttpResponse.json({ detail: "down" }, { status: 503 });
    return HttpResponse.json({ items, total: items.length, skip: 0, limit: 500 });
  });
}

function batch(names: Record<string, string> | "fail", held?: Promise<void>) {
  return http.post("/api/inventory/devices/batch", async ({ request }) => {
    const { device_ids } = (await request.json()) as { device_ids: string[] };
    batchBodies.push(device_ids);
    if (held) await held;
    if (names === "fail") return HttpResponse.json({ detail: "down" }, { status: 503 });
    return HttpResponse.json({
      items: device_ids
        .filter((id) => id in names)
        .map((id) => ({ id, name: names[id], template_name: "t" })),
    });
  });
}

function gate() {
  let release: () => void = () => {};
  const opened = new Promise<void>((r) => {
    release = r;
  });
  return { opened, release: () => release() };
}

function wrapper() {
  const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
}

beforeEach(() => {
  listReads = 0;
  batchBodies = [];
  setRole("user");
});

describe("useDeviceNames", () => {
  it("names from the listing and asks the batch read once for exactly the ids it lacks", async () => {
    server.use(
      listing([{ id: DUT, name: "dut-1" }]),
      batch({ [INSTANCE]: "client-vm-1", [SWITCH]: "core-sw-2" }),
    );
    const { result } = renderHook(() => useDeviceNames([SWITCH, DUT, INSTANCE, GONE, DUT]), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(batchBodies).toEqual([[INSTANCE, SWITCH, GONE]]);
    expect(result.current.state(DUT)).toEqual({ kind: "named", name: "dut-1" });
    expect(result.current.state(INSTANCE)).toEqual({ kind: "named", name: "client-vm-1" });
    expect(result.current.state(SWITCH)).toEqual({ kind: "named", name: "core-sw-2" });
    expect(result.current.state(GONE)).toEqual({ kind: "withheld" });
    expect(result.current.nameOf(SWITCH)).toBe("core-sw-2");
    expect(result.current.nameOf(GONE)).toBeUndefined();
    expect(result.current.known.get(INSTANCE)).toBe("client-vm-1");
  });

  it("asks nothing when the listing names every id", async () => {
    server.use(listing([{ id: DUT, name: "dut-1" }, { id: SWITCH, name: "core-sw-2" }]), batch({}));
    const { result } = renderHook(() => useDeviceNames([DUT, SWITCH]), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(result.current.text(SWITCH)).toBe("core-sw-2");
    expect(batchBodies).toEqual([]);
  });

  it("does not ask again on a new render, a new array, or another order of the same ids", async () => {
    server.use(listing([{ id: DUT, name: "dut-1" }]), batch({ [INSTANCE]: "client-vm-1" }));
    const { result, rerender } = renderHook(({ ids }) => useDeviceNames(ids), {
      wrapper: wrapper(),
      initialProps: { ids: [DUT, INSTANCE] },
    });
    await waitFor(() => expect(result.current.settled).toBe(true));
    rerender({ ids: [INSTANCE, DUT] });
    rerender({ ids: [INSTANCE, DUT, INSTANCE] });
    rerender({ ids: [DUT, INSTANCE] });
    await new Promise((r) => setTimeout(r, 30));
    expect(batchBodies).toEqual([[INSTANCE]]);
    expect(listReads).toBe(1);
  });

  it("waits for the listing before asking the batch read, and is pending meanwhile", async () => {
    const list = gate();
    server.use(listing([{ id: DUT, name: "dut-1" }], list.opened), batch({}));
    const { result } = renderHook(() => useDeviceNames([DUT, GONE]), { wrapper: wrapper() });
    await waitFor(() => expect(listReads).toBe(1));
    expect(result.current.state(DUT)).toEqual({ kind: "pending" });
    expect(result.current.text(GONE)).toBe("Loading name");
    expect(result.current.settled).toBe(false);
    expect(batchBodies).toEqual([]);
    list.release();
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(batchBodies).toEqual([[GONE]]);
  });

  it("is pending while the batch read is out, and failed once it fails", async () => {
    const held = gate();
    server.use(listing([]), batch("fail", held.opened));
    const { result } = renderHook(() => useDeviceNames([INSTANCE]), { wrapper: wrapper() });
    await waitFor(() => expect(batchBodies).toHaveLength(1));
    expect(result.current.state(INSTANCE)).toEqual({ kind: "pending" });
    expect(result.current.settled).toBe(false);
    held.release();
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(result.current.state(INSTANCE)).toEqual({ kind: "failed" });
    expect(result.current.text(INSTANCE)).toBe("Unknown device");
  });

  it("asks the batch read for every id when the listing fails", async () => {
    server.use(listing("fail"), batch({ [DUT]: "dut-1", [SWITCH]: "core-sw-2" }));
    const { result } = renderHook(() => useDeviceNames([DUT, SWITCH]), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(batchBodies.map((b) => [...b].sort())).toEqual([[DUT, SWITCH]]);
    expect(result.current.text(DUT)).toBe("dut-1");
    expect(result.current.text(SWITCH)).toBe("core-sw-2");
  });

  it.each([
    ["user", "Hidden device"],
    ["admin", "Unknown device"],
    ["superadmin", "Unknown device"],
  ])("labels an id the batch read answered without, for a %s, %s", async (role, words) => {
    setRole(role);
    server.use(listing([]), batch({}));
    const { result } = renderHook(() => useDeviceNames([GONE]), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(result.current.label(GONE)).toEqual({ text: words, named: false });
  });

  it("takes a given map in place of the listing, and reads no listing", async () => {
    server.use(listing([]), batch({}));
    const given = new Map([[DUT, "from-the-page"]]);
    const { result } = renderHook(() => useDeviceNames([DUT, GONE], { names: given }), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(result.current.text(DUT)).toBe("from-the-page");
    expect(batchBodies).toEqual([[GONE]]);
    expect(listReads).toBe(0);
  });

  it("asks nothing and is not settled while disabled", async () => {
    server.use(listing([]), batch({}));
    const { result } = renderHook(() => useDeviceNames([DUT], { enabled: false }), {
      wrapper: wrapper(),
    });
    await new Promise((r) => setTimeout(r, 30));
    expect(listReads).toBe(0);
    expect(batchBodies).toEqual([]);
    expect(result.current.settled).toBe(false);
    expect(result.current.text(DUT)).toBe("Loading name");
  });

  it("asks nothing for no ids, and is settled once the listing answers", async () => {
    server.use(listing([]), batch({}));
    const { result } = renderHook(() => useDeviceNames([]), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(batchBodies).toEqual([]);
  });

  it("treats a name of only white space as none, and asks the batch read for it", async () => {
    server.use(listing([{ id: DUT, name: "   " }]), batch({ [DUT]: "dut-1" }));
    const { result } = renderHook(() => useDeviceNames([DUT]), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(batchBodies).toEqual([[DUT]]);
    expect(result.current.text(DUT)).toBe("dut-1");
  });

  it.each(["user", "admin"])(
    "a %s reads Unnamed device for a device the batch read returns with a name of only white space, never Hidden device",
    async (role) => {
      setRole(role);
      server.use(listing([{ id: DUT, name: "" }]), batch({ [DUT]: " \t " }));
      const { result } = renderHook(() => useDeviceNames([DUT]), { wrapper: wrapper() });
      await waitFor(() => expect(result.current.settled).toBe(true));
      expect(result.current.state(DUT)).toEqual({ kind: "unnamed" });
      expect(result.current.label(DUT)).toEqual({ text: "Unnamed device", named: false });
      expect(result.current.nameOf(DUT)).toBeUndefined();
    },
  );

  it("labels a device by its kept name only where the reads have none, and never as a read name (issue #2150)", async () => {
    server.use(listing([{ id: DUT, name: "dut-now" }]), batch({ [SWITCH]: "sw-now" }));
    const kept = { [DUT]: "dut-old", [SWITCH]: "sw-old", [GONE]: "vm-1" };
    const { result } = renderHook(() => useDeviceNames([DUT, SWITCH, GONE, INSTANCE], { kept }), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect([DUT, SWITCH, GONE, INSTANCE].map(result.current.text)).toEqual([
      "dut-now",
      "sw-now",
      "vm-1",
      "Hidden device",
    ]);
    expect(result.current.label(GONE).named).toBe(true);
    expect(result.current.state(GONE)).toEqual({ kind: "withheld" });
    expect(result.current.nameOf(GONE)).toBeUndefined();
    expect(result.current.known.has(GONE)).toBe(false);
  });

  it("an id it was not asked for has no name to be had", async () => {
    server.use(listing([]), batch({}));
    const { result } = renderHook(() => useDeviceNames([DUT]), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(result.current.state(SWITCH)).toEqual({ kind: "failed" });
  });

  it("asks the batch read for every id for a caller that needs each device, and answers those it returned (issue #2582)", async () => {
    server.use(listing([]), batch({ [DUT]: "dut-now", [INSTANCE]: "client-vm-1" }));
    const given = new Map([[DUT, "dut-old"], [GONE, "vm-gone"]]);
    const { result } = renderHook(
      () => useDeviceNames([INSTANCE, GONE, DUT, DUT], { names: given, readEach: true }),
      { wrapper: wrapper() },
    );
    expect(result.current.device(DUT)).toBeUndefined();
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(batchBodies).toEqual([[DUT, INSTANCE, GONE]]);
    expect(result.current.device(DUT)?.id).toBe(DUT);
    expect(result.current.device(INSTANCE)?.name).toBe("client-vm-1");
    expect(result.current.device(GONE)).toBeUndefined();
    expect([DUT, INSTANCE, GONE].map(result.current.text)).toEqual([
      "dut-now",
      "client-vm-1",
      "vm-gone",
    ]);
  });

  it("answers no device the listing alone named", async () => {
    server.use(listing([{ id: DUT, name: "dut-1" }]), batch({ [INSTANCE]: "client-vm-1" }));
    const { result } = renderHook(() => useDeviceNames([DUT, INSTANCE]), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(result.current.text(DUT)).toBe("dut-1");
    expect(result.current.device(DUT)).toBeUndefined();
    expect(result.current.device(INSTANCE)?.id).toBe(INSTANCE);
  });

  it("keeps the batch read's last answer when a refresh of it fails", async () => {
    server.use(listing([]), batch({ [INSTANCE]: "client-vm-1" }));
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(() => useDeviceNames([INSTANCE, GONE]), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    await waitFor(() => expect(result.current.text(INSTANCE)).toBe("client-vm-1"));
    server.use(batch("fail"));
    await act(() => client.invalidateQueries({ queryKey: ["devices", "list", "by-ids"] }));
    expect(batchBodies).toHaveLength(2);
    // The failure is drawn in a later task than the one the read ends in.
    await act(() => new Promise((r) => setTimeout(r, 20)));
    const failed = client.getQueryCache().findAll({ predicate: (q) => q.state.status === "error" });
    expect(failed).toHaveLength(1);
    expect(result.current.text(INSTANCE)).toBe("client-vm-1");
    expect(result.current.device(INSTANCE)?.id).toBe(INSTANCE);
    expect(result.current.text(GONE)).toBe("Hidden device");
    expect(result.current.settled).toBe(true);
  });

  it("never answers any part of an id as text, in any state", async () => {
    const held = gate();
    server.use(listing([]), batch({}, held.opened));
    const { result } = renderHook(() => useDeviceNames([GONE]), { wrapper: wrapper() });
    const texts = [result.current.text(GONE)];
    await waitFor(() => expect(batchBodies).toHaveLength(1));
    texts.push(result.current.text(GONE));
    held.release();
    await waitFor(() => expect(result.current.settled).toBe(true));
    texts.push(result.current.text(GONE), result.current.text(SWITCH));
    for (const text of texts) {
      expect(text).not.toContain(GONE.slice(0, 8));
      expect(text).not.toContain(SWITCH.slice(0, 8));
    }
  });
});
