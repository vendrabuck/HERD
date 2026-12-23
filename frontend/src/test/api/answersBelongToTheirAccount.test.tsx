import type { ReactNode } from "react";
import { http, HttpResponse } from "msw";
import { act, render, renderHook, screen } from "@testing-library/react";
import { QueryClientProvider, onlineManager, type QueryClient, type QueryKey } from "@tanstack/react-query";
import toast from "react-hot-toast";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createQueryClient } from "@/lib/createQueryClient";
import { resetOnSignOut, stopResetOnSignOut } from "@/queryClient";
import apiClient from "@/api/client";
import { useUpdateUserProfile } from "@/api/admin";
import { useUpdateMyProfile } from "@/api/auth";
import { exportDevices } from "@/api/bulk";
import { useCancelApplyJob } from "@/api/deviceConfigJobs";
import { hydrateCanvasNodes, useCreateDevice, useUpdateDevice } from "@/api/inventory";
import { useUpdateNotificationPreferences } from "@/api/notifications";
import {
  readAdminReservationsByIds,
  readReservationDeviceIds,
  useBulkReservationAction,
  useClearLongRunning,
  useDeclareLongRunning,
  useUpdateReservation,
} from "@/api/reservations";
import { useUpdateTemplate } from "@/api/templates";
import { useCloneTopology, useRestoreVersion, useUpdateTopology } from "@/api/topologies";
import { useReservationLocks } from "@/hooks/useReservationLocks";
import { useForkAutosave } from "@/hooks/useForkAutosave";
import { useAuthStore } from "@/stores/authStore";
import type { CanvasData } from "@/types/topology.types";
import { server } from "../mocks/server";
import {
  ACCOUNT_CHANGES,
  ALICE,
  ALICE_NEXT,
  CAROL,
  changeAccount,
  otherTabStores,
  sentBy,
  signIn,
  startSignedOut,
  tick,
} from "../fixtures/accountChange";

/*
 * What an answer is applied to, beside the caller that waits for it (IAM-UI-2,
 * IAM-UI-15): the query cache entries a mutation writes, the messages, the
 * reservation locks, a canvas; and the writes that are held back for later.
 */

vi.mock("react-hot-toast", () => ({
  default: Object.assign(vi.fn(), {
    success: vi.fn(),
    error: vi.fn(),
    custom: vi.fn(),
    dismiss: vi.fn(),
    remove: vi.fn(),
  }),
}));

const said = () =>
  [toast, toast.success, toast.error, toast.custom].flatMap((say) => vi.mocked(say).mock.calls);

// The app's own subscription; each test starts one for its own client.
stopResetOnSignOut();

let client: QueryClient;
let stopReset: () => void;
/** Every request of the test: who sent it, and what. */
let seen: { by: string; what: string }[];
let release: () => void;

const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);

/** Holds alice's requests until `release`, then answers them with `answer`; carol's get 200 at once. */
function serve(answer: () => Response) {
  const held = new Promise<void>((resolve) => (release = resolve));
  server.use(
    http.all("/api/*", async ({ request }) => {
      const by = sentBy(request);
      seen.push({ by, what: `${request.method} ${new URL(request.url).pathname}` });
      if (by !== "alice") return HttpResponse.json({});
      await held;
      return answer();
    }),
  );
}

beforeEach(() => {
  seen = [];
  startSignedOut();
  client = createQueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  client.mount();
  stopReset = resetOnSignOut(client);
  signIn(ALICE, "RA");
  vi.clearAllMocks();
});

afterEach(() => {
  stopReset();
  client.unmount();
  onlineManager.setOnline(true);
  localStorage.clear();
});

const ID = "x1";
const ANSWER = { id: ID, mark: "alice", status: "cancelled", device_ids: [], revision: 2, canvas_data: null };

const useRestoreOfX1 = () => useRestoreVersion(ID);

/** Every mutation that writes its answer, or what it says, into the query cache. */
const WRITERS: { name: string; key: QueryKey; hook: () => { mutate: (args: never) => void }; args: unknown }[] = [
  { name: "useUpdateMyProfile", key: ["currentUser"], hook: useUpdateMyProfile, args: { full_name: "n" } },
  {
    name: "useUpdateUserProfile",
    key: ["currentUser"],
    hook: useUpdateUserProfile,
    args: { userId: ID, profile: { full_name: "n" } },
  },
  {
    name: "useUpdateNotificationPreferences",
    key: ["notifications", "preferences"],
    hook: useUpdateNotificationPreferences,
    args: {},
  },
  { name: "useUpdateReservation", key: ["reservations", ID], hook: useUpdateReservation, args: { id: ID, data: {} } },
  { name: "useDeclareLongRunning", key: ["reservations", ID], hook: useDeclareLongRunning, args: { id: ID, note: null } },
  { name: "useClearLongRunning", key: ["reservations", ID], hook: useClearLongRunning, args: ID },
  { name: "useUpdateTopology", key: ["topologies", ID], hook: useUpdateTopology, args: { id: ID } },
  { name: "useCloneTopology", key: ["topologies", ID], hook: useCloneTopology, args: { id: ID, name: "n" } },
  {
    name: "useRestoreVersion",
    key: ["topologies", ID],
    hook: useRestoreOfX1,
    args: { versionId: "v1", body: {} },
  },
  { name: "useUpdateDevice", key: ["devices", "detail", ID], hook: useUpdateDevice, args: { id: ID, data: {} } },
  { name: "useCreateDevice", key: ["devices", "detail", ID], hook: useCreateDevice, args: {} },
  { name: "useUpdateTemplate", key: ["templates", ID], hook: useUpdateTemplate, args: { id: ID, data: {} } },
  { name: "useCancelApplyJob", key: ["apply-jobs", ID], hook: useCancelApplyJob, args: ID },
];

const WAYS = ["another tab's session adopted", "new tokens of another account"];

describe.each(WRITERS)("$name's answer", ({ key, hook, args }) => {
  const start = async (answer: () => Response) => {
    serve(answer);
    client.setQueryData(key, { id: ID, mark: "before", status: "pending" });
    const { result } = renderHook(hook, { wrapper });
    act(() => result.current.mutate(args as never));
    await vi.waitFor(() => expect(seen).toHaveLength(1));
  };

  describe.each(WAYS)("after %s", (way) => {
    it.each([
      ["200", () => HttpResponse.json(ANSWER)],
      ["500", () => HttpResponse.json({ detail: "alice" }, { status: 500 })],
      ["401", () => HttpResponse.json({ detail: "expired" }, { status: 401 })],
    ])("a %s writes nothing, says nothing, and is not sent again", async (_status, answer) => {
      await start(answer);
      await changeAccount(way);
      const carols = { id: ID, mark: "carol", status: "pending" };
      act(() => void client.setQueryData(key, carols));
      release();
      await tick(50);
      expect(client.getQueryData(key)).toEqual(carols);
      expect(client.getQueryState(key)?.isInvalidated).toBe(false);
      expect(said()).toEqual([]);
      expect(seen.map((request) => request.by)).toEqual(["alice"]);
    });
  });

  it("is written when the same account has new tokens by then", async () => {
    await start(() => HttpResponse.json(ANSWER));
    signIn(ALICE_NEXT, "RA2");
    expect(client.getQueryData(key)).toMatchObject({ mark: "before" });
    release();
    await vi.waitFor(() => expect(client.getQueryData(key)).toMatchObject({ status: "cancelled" }));
  });
});

describe("a write held back for later is sent only for the account that made it", () => {
  it.each(WAYS)("a change waiting for the network is dropped on %s", async (way) => {
    serve(() => HttpResponse.json(ANSWER));
    onlineManager.setOnline(false);
    const { result } = renderHook(() => useUpdateReservation(), { wrapper });
    act(() => result.current.mutate({ id: ID, data: {} }));
    await vi.waitFor(() => expect(result.current.isPaused).toBe(true));
    await changeAccount(way);
    act(() => onlineManager.setOnline(true));
    await tick(50);
    expect(seen).toEqual([]);
  });

  it("a change waiting for the network is sent when the same account has new tokens by then", async () => {
    serve(() => HttpResponse.json(ANSWER));
    release();
    onlineManager.setOnline(false);
    const { result } = renderHook(() => useUpdateReservation(), { wrapper });
    act(() => result.current.mutate({ id: ID, data: {} }));
    await vi.waitFor(() => expect(result.current.isPaused).toBe(true));
    signIn(ALICE_NEXT, "RA2");
    act(() => onlineManager.setOnline(true));
    await vi.waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(seen[0]).toEqual({ by: "alice", what: `PATCH /api/reservations/${ID}` });
  });

  const canvas = (label: string) =>
    ({
      nodes: [{ id: "n1", type: "deviceNode", position: { x: 0, y: 0 }, data: { device: { id: "d1" }, label } }],
      edges: [],
    }) as unknown as CanvasData;

  /** An open draft with an edit younger than the autosave's delay. */
  function editedDraft() {
    const view = renderHook(
      (props: { canvas: CanvasData }) =>
        useForkAutosave({ reservationId: ID, canvas: props.canvas, enabled: true, delay: 40 }),
      { initialProps: { canvas: canvas("stored") } },
    );
    view.rerender({ canvas: canvas("edited") });
    return view;
  }

  describe.each(Object.keys(ACCOUNT_CHANGES))("an unsent draft on %s", (way) => {
    it.each(["its timer", "flush", "the editor's end"])("is not sent by %s", { timeout: 15000 }, async (by) => {
      serve(() => HttpResponse.json(ANSWER));
      const draft = renderHook(
        (props: { canvas: CanvasData }) =>
          useForkAutosave({
            reservationId: ID,
            canvas: props.canvas,
            enabled: true,
            // Past the slowest change of account, unless the timer is what is tried.
            delay: by === "its timer" ? 40 : 60_000,
          }),
        { initialProps: { canvas: canvas("stored") } },
      );
      if (by === "its timer") {
        await changeAccount(way);
        draft.rerender({ canvas: canvas("edited") });
        await tick(100);
      } else {
        draft.rerender({ canvas: canvas("edited") });
        await changeAccount(way);
        if (by === "flush") act(() => void draft.result.current.flush());
        else draft.unmount();
        await tick(30);
      }
      expect(seen.filter((request) => request.what.startsWith("PUT"))).toEqual([]);
    });
  });

  it("an unsent draft is not sent by the editor's end while nobody is signed in", async () => {
    serve(() => HttpResponse.json(ANSWER));
    const draft = editedDraft();
    localStorage.setItem("refresh_token", "RC");
    localStorage.setItem("access_token", CAROL);
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: "access_token", storageArea: localStorage }));
      expect(useAuthStore.getState().accessToken).toBeNull();
      draft.unmount();
    });
    await tick(50);
    expect(useAuthStore.getState().accessToken).toBe(CAROL);
    expect(seen).toEqual([]);
  });

  it("an unsent draft is sent, once, when the same account has new tokens by then", async () => {
    serve(() => HttpResponse.json(ANSWER));
    release();
    const draft = editedDraft();
    signIn(ALICE_NEXT, "RA2");
    draft.unmount();
    await vi.waitFor(() => expect(seen).toHaveLength(1));
    await tick(60);
    expect(seen).toEqual([{ by: "alice", what: `PUT /api/reservations/${ID}/fork/canvas` }]);
  });
});

describe("what else waits for an answer", () => {
  it.each(WAYS)("a reservation lock is released on %s", async (way) => {
    serve(() => HttpResponse.json(ANSWER));
    const { result } = renderHook(() => useReservationLocks(), { wrapper });
    const { result: bulk } = renderHook(() => useBulkReservationAction(), { wrapper });
    const goesOn = vi.fn();
    act(() => {
      void result.current
        .send(ID, () => bulk.current.mutateAsync({ action: "cancel", ids: [ID] }))
        .then(goesOn);
    });
    await vi.waitFor(() => expect(seen).toHaveLength(1));
    expect(result.current.isLocked(ID)).toBe(true);
    await changeAccount(way);
    expect(result.current.isLocked(ID)).toBe(false);
    release();
    await tick(50);
    expect(goesOn).not.toHaveBeenCalled();
    expect(result.current.isLocked(ID)).toBe(false);
  });

  it("a reservation lock holds when the same account has new tokens", async () => {
    serve(() => HttpResponse.json(ANSWER));
    const { result } = renderHook(() => useReservationLocks(), { wrapper });
    act(() => void result.current.lock([ID]));
    signIn(ALICE_NEXT, "RA2");
    expect(result.current.isLocked(ID)).toBe(true);
  });

  it("a canvas waiting for its devices is not handed on, also once its time limit has passed", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      serve(() => HttpResponse.json({ items: [], total: 0 }));
      const goesOn = vi.fn();
      const stored = {
        nodes: [{ id: "n1", position: { x: 0, y: 0 }, data: { device: { id: "d1" } } }],
        edges: [],
      } as unknown as CanvasData;
      hydrateCanvasNodes(stored).then(goesOn, goesOn);
      await vi.waitFor(() => expect(seen).toHaveLength(1));
      signIn(CAROL, "RC");
      await act(async () => {
        await vi.advanceTimersByTimeAsync(20_000);
      });
      expect(goesOn).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    ["readReservationDeviceIds", () => readReservationDeviceIds(client, ID)],
    ["readAdminReservationsByIds", () => readAdminReservationsByIds(client, [ID])],
  ])("%s, whose read is cancelled by the change, does not go on", async (_name, read) => {
    serve(() => HttpResponse.json(ANSWER));
    const goesOn = vi.fn();
    read().then(goesOn, goesOn);
    await vi.waitFor(() => expect(seen).toHaveLength(1));
    signIn(CAROL, "RC");
    release();
    await tick(50);
    expect(goesOn).not.toHaveBeenCalled();
  });

  it.each([
    ["new tokens of the same account", ALICE_NEXT, 1],
    ["another account", CAROL, 0],
  ])("a file download is handed to the browser by its account only: %s", async (_name, next, downloads) => {
    // MSW cannot answer a Blob in jsdom, so the answer comes from an adapter.
    const original = apiClient.defaults.adapter;
    const held = new Promise<void>((resolve) => (release = resolve));
    apiClient.defaults.adapter = async (config) => {
      await held;
      return { data: new Blob(["name"]), status: 200, statusText: "OK", headers: {}, config };
    };
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    Object.assign(window.URL, { createObjectURL: () => "blob:x", revokeObjectURL: () => {} });
    try {
      const goesOn = vi.fn();
      exportDevices("csv").then(goesOn, goesOn);
      signIn(next, "R2");
      release();
      await tick(50);
      expect(click).toHaveBeenCalledTimes(downloads);
      expect(goesOn).toHaveBeenCalledTimes(downloads);
    } finally {
      apiClient.defaults.adapter = original;
      click.mockRestore();
    }
  });
});

describe("the messages on screen go with the account they were for", () => {
  it.each(Object.keys(ACCOUNT_CHANGES))("on %s", { timeout: 15000 }, async (way) => {
    await changeAccount(way);
    expect(toast.remove).toHaveBeenCalledTimes(1);
    expect(toast.remove).toHaveBeenCalledWith();
  });

  it("they stay for new tokens, a sign-out, and a sign-in of the same account", () => {
    signIn(ALICE_NEXT, "RA2");
    otherTabStores(null, null);
    signIn(ALICE, "RA3");
    expect(toast.remove).not.toHaveBeenCalled();
  });

  it("they stay at the first sign-in of a tab", () => {
    startSignedOut();
    vi.clearAllMocks();
    signIn(ALICE, "RA");
    expect(toast.remove).not.toHaveBeenCalled();
  });

  it("a message drawn by the real toaster is taken down", async () => {
    const real = await vi.importActual<typeof import("react-hot-toast")>("react-hot-toast");
    vi.mocked(toast.remove).mockImplementation(real.default.remove);
    render(<real.Toaster />);
    act(() => void real.default.error("until dismissed", { duration: Infinity }));
    expect(screen.getByText("until dismissed")).toBeInTheDocument();
    signIn(CAROL, "RC");
    expect(screen.queryByText("until dismissed")).not.toBeInTheDocument();
  });
});
