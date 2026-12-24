import { vi, type Mock } from "vitest";
import { usePreferencesStore, _flushPendingPatchForTest } from "@/stores/preferencesStore";
import * as userProfileApi from "@/api/userProfile";

vi.mock("@/api/userProfile", () => ({
  getPreferences: vi.fn(),
  patchPreferences: vi.fn(),
  resetPreferences: vi.fn(),
}));

const mockedGet = userProfileApi.getPreferences as unknown as Mock;
const mockedPatch = userProfileApi.patchPreferences as unknown as Mock;

describe("preferencesStore", () => {
  beforeEach(() => {
    mockedGet.mockReset();
    mockedPatch.mockReset();
    mockedPatch.mockResolvedValue({
      user_id: "u",
      saved_filters: {},
      page_sizes: {},
      extras: {},
      updated_at: "",
    });
    usePreferencesStore.getState().clear();
    // Most cases model a loaded store; the issue #985 block below starts from
    // the pre-load state on purpose.
    usePreferencesStore.setState({ loaded: true });
  });

  it("load hydrates state from the backend", async () => {
    mockedGet.mockResolvedValue({
      user_id: "u",
      saved_filters: { inventory: { search: "router" } },
      page_sizes: { inventory: 25 },
      extras: { theme: "dark" },
      updated_at: "2026-04-20",
    });
    usePreferencesStore.getState().clear();
    await usePreferencesStore.getState().load();
    const s = usePreferencesStore.getState();
    expect(s.loaded).toBe(true);
    expect(s.savedFilters).toEqual({ inventory: { search: "router" } });
    expect(s.pageSizes).toEqual({ inventory: 25 });
    expect(s.extras).toEqual({ theme: "dark" });
  });

  it("setSavedFilter updates state and queues a debounced patch", () => {
    usePreferencesStore.getState().setSavedFilter("inventory", { search: "r" }, ["search"]);
    expect(usePreferencesStore.getState().savedFilters).toEqual({
      inventory: { search: "r" },
    });
    expect(mockedPatch).not.toHaveBeenCalled();
    _flushPendingPatchForTest();
    expect(mockedPatch).toHaveBeenCalledTimes(1);
    expect(mockedPatch.mock.calls[0][0].saved_filters).toEqual({
      inventory: { search: "r" },
    });
    expect(mockedPatch.mock.calls[0][0].saved_filter_fields).toEqual({ inventory: ["search"] });
  });

  it("setPageSize updates state and queues a debounced patch", () => {
    usePreferencesStore.getState().setPageSize("inventory", 25);
    expect(usePreferencesStore.getState().pageSizes).toEqual({ inventory: 25 });
    _flushPendingPatchForTest();
    expect(mockedPatch).toHaveBeenCalledTimes(1);
    expect(mockedPatch.mock.calls[0][0].page_sizes).toEqual({ inventory: 25 });
  });

  it("rapid updates coalesce into one patch", () => {
    const s = usePreferencesStore.getState();
    s.setSavedFilter("inventory", { search: "a" }, ["search"]);
    s.setSavedFilter("inventory", { search: "ab" }, ["search"]);
    s.setPageSize("inventory", 25);
    _flushPendingPatchForTest();
    expect(mockedPatch).toHaveBeenCalledTimes(1);
    const payload = mockedPatch.mock.calls[0][0];
    expect(payload.saved_filters).toEqual({ inventory: { search: "ab" } });
    expect(payload.page_sizes).toEqual({ inventory: 25 });
  });

  it("clear resets state and drops pending patches", () => {
    usePreferencesStore.getState().setPageSize("inventory", 25);
    usePreferencesStore.getState().clear();
    _flushPendingPatchForTest();
    expect(mockedPatch).not.toHaveBeenCalled();
    expect(usePreferencesStore.getState().pageSizes).toEqual({});
    expect(usePreferencesStore.getState().loaded).toBe(false);
  });

  // Sort state (issue #844): stored under the generic `extras` bucket, keyed
  // per page, the same shape savedFilters/pageSizes use.
  it("getSortState returns null when nothing is stored for the page", () => {
    expect(usePreferencesStore.getState().getSortState("reservations")).toBeNull();
  });

  it("setSortState updates state, round-trips through getSortState, and queues a debounced patch", () => {
    usePreferencesStore.getState().setSortState("reservations", {
      sortBy: "start_time",
      sortDir: "asc",
    });
    expect(usePreferencesStore.getState().getSortState("reservations")).toEqual({
      sortBy: "start_time",
      sortDir: "asc",
    });
    expect(mockedPatch).not.toHaveBeenCalled();
    _flushPendingPatchForTest();
    expect(mockedPatch).toHaveBeenCalledTimes(1);
    expect(mockedPatch.mock.calls[0][0].extras).toEqual({
      "sort:reservations": { sortBy: "start_time", sortDir: "asc" },
    });
  });

  it("setSortState(page, null) clears the stored sort but still patches the key", () => {
    usePreferencesStore.getState().setSortState("reservations", {
      sortBy: "status",
      sortDir: "desc",
    });
    usePreferencesStore.getState().setSortState("reservations", null);
    expect(usePreferencesStore.getState().getSortState("reservations")).toBeNull();
    _flushPendingPatchForTest();
    // The last queued write for this key wins (coalesced, same as the
    // savedFilters/pageSizes rapid-update behavior above).
    expect(mockedPatch.mock.calls[0][0].extras).toEqual({
      "sort:reservations": null,
    });
  });

  it("sort state is keyed per page, independent of other pages' extras", () => {
    usePreferencesStore.getState().setSortState("reservations", {
      sortBy: "status",
      sortDir: "asc",
    });
    expect(usePreferencesStore.getState().getSortState("other-page")).toBeNull();
  });

  it("getSortState ignores a malformed stored value (a foreign or stale extras entry)", () => {
    usePreferencesStore.setState({ extras: { "sort:reservations": { sortBy: "start_time" } } });
    expect(usePreferencesStore.getState().getSortState("reservations")).toBeNull();
    usePreferencesStore.setState({ extras: { "sort:reservations": "not-an-object" } });
    expect(usePreferencesStore.getState().getSortState("reservations")).toBeNull();
  });
});

// Issue #985: a write made while the preferences GET is in flight was built
// from the unloaded defaults (an empty search). It must never reach the server
// as built; only what the user changed is applied on top of the loaded value.
describe("preferencesStore writes made before the load resolves (issue #985)", () => {
  const prefs = (overrides: Record<string, unknown> = {}) => ({
    user_id: "u",
    saved_filters: {},
    page_sizes: {},
    extras: {},
    updated_at: "",
    ...overrides,
  });

  function deferredGet() {
    let resolve!: (value: unknown) => void;
    let reject!: (reason: unknown) => void;
    mockedGet.mockReturnValue(
      new Promise((res, rej) => {
        resolve = res;
        reject = rej;
      }),
    );
    return { resolve, reject };
  }

  beforeEach(() => {
    mockedGet.mockReset();
    mockedPatch.mockReset();
    mockedPatch.mockResolvedValue(prefs());
    usePreferencesStore.getState().clear();
  });

  it("a status change before the load keeps the saved search (the issue's observation)", async () => {
    const pending = deferredGet();
    const loading = usePreferencesStore.getState().load();
    // The page serializes its whole filter from the unloaded defaults.
    usePreferencesStore.getState().setSavedFilter(
      "inventory",
      { search: "", status: "OFFLINE" },
      ["status"],
    );
    _flushPendingPatchForTest();
    expect(mockedPatch).not.toHaveBeenCalled();

    pending.resolve(prefs({ saved_filters: { inventory: { search: "foo" } } }));
    await loading;

    expect(usePreferencesStore.getState().savedFilters.inventory).toEqual({
      search: "foo",
      status: "OFFLINE",
    });
    _flushPendingPatchForTest();
    expect(mockedPatch).toHaveBeenCalledTimes(1);
    expect(mockedPatch.mock.calls[0][0].saved_filters).toEqual({
      inventory: { search: "foo", status: "OFFLINE" },
    });
  });

  it("nothing is sent while the load is pending, however many writes are made", () => {
    deferredGet();
    void usePreferencesStore.getState().load();
    const s = usePreferencesStore.getState();
    s.setSavedFilter("inventory", { search: "", status: "OFFLINE" }, ["status"]);
    s.setPageSize("inventory", 100);
    s.setSortState("reservations", { sortBy: "status", sortDir: "asc" });
    _flushPendingPatchForTest();
    expect(mockedPatch).not.toHaveBeenCalled();
    // The screen reflects the user's choices at once.
    expect(usePreferencesStore.getState().pageSizes.inventory).toBe(100);
  });

  it("a key the user set and then returned to its default overrides the loaded value", async () => {
    const pending = deferredGet();
    const loading = usePreferencesStore.getState().load();
    const s = usePreferencesStore.getState();
    s.setSavedFilter("inventory", { search: "", status: "OFFLINE" }, ["status"]);
    s.setSavedFilter("inventory", { search: "" }, ["status"]);
    pending.resolve(
      prefs({ saved_filters: { inventory: { search: "foo", status: "RESERVED", topology_type: "CLOUD" } } }),
    );
    await loading;
    // status was chosen (All); search and topology were never touched.
    expect(usePreferencesStore.getState().savedFilters.inventory).toEqual({
      search: "foo",
      topology_type: "CLOUD",
    });
  });

  it("a search typed before the load wins over the saved search", async () => {
    const pending = deferredGet();
    const loading = usePreferencesStore.getState().load();
    usePreferencesStore.getState().setSavedFilter("topologies", { search: "edge" }, ["search"]);
    pending.resolve(prefs({ saved_filters: { topologies: { search: "foo", owner: "mine" } } }));
    await loading;
    _flushPendingPatchForTest();
    expect(mockedPatch.mock.calls[0][0].saved_filters).toEqual({
      topologies: { search: "edge", owner: "mine" },
    });
  });

  it("page sizes and sort chosen before the load win over the loaded values and other pages are kept", async () => {
    const pending = deferredGet();
    const loading = usePreferencesStore.getState().load();
    const s = usePreferencesStore.getState();
    s.setPageSize("inventory", 100);
    s.setSortState("reservations", { sortBy: "status", sortDir: "desc" });
    pending.resolve(
      prefs({
        saved_filters: { inventory: { search: "foo" } },
        page_sizes: { inventory: 25, topologies: 10 },
        extras: { "sort:reservations": { sortBy: "start_time", sortDir: "asc" }, theme: "dark" },
      }),
    );
    await loading;
    const after = usePreferencesStore.getState();
    expect(after.pageSizes).toEqual({ inventory: 100, topologies: 10 });
    expect(after.getSortState("reservations")).toEqual({ sortBy: "status", sortDir: "desc" });
    expect(after.extras.theme).toBe("dark");
    expect(after.savedFilters).toEqual({ inventory: { search: "foo" } });
    _flushPendingPatchForTest();
    expect(mockedPatch).toHaveBeenCalledTimes(1);
    const payload = mockedPatch.mock.calls[0][0];
    expect(payload.saved_filters).toEqual({});
    expect(payload.page_sizes).toEqual({ inventory: 100 });
    expect(payload.extras).toEqual({ "sort:reservations": { sortBy: "status", sortDir: "desc" } });
  });

  it("a load with no writes made while it was pending sends nothing", async () => {
    mockedGet.mockResolvedValue(prefs({ saved_filters: { inventory: { search: "foo" } } }));
    await usePreferencesStore.getState().load();
    _flushPendingPatchForTest();
    expect(mockedPatch).not.toHaveBeenCalled();
  });

  it("writes after the load go out as before", async () => {
    mockedGet.mockResolvedValue(prefs());
    await usePreferencesStore.getState().load();
    usePreferencesStore.getState().setSavedFilter("inventory", { search: "r" }, ["search"]);
    _flushPendingPatchForTest();
    expect(mockedPatch.mock.calls[0][0].saved_filters).toEqual({ inventory: { search: "r" } });
  });

  it("clear drops writes held for a load", async () => {
    const pending = deferredGet();
    const loading = usePreferencesStore.getState().load();
    usePreferencesStore.getState().setSavedFilter("inventory", { search: "", status: "OFFLINE" }, ["status"]);
    usePreferencesStore.getState().clear();
    pending.resolve(prefs());
    await loading;
    _flushPendingPatchForTest();
    expect(mockedPatch).not.toHaveBeenCalled();
  });
});

// Issue #2253: "could not be read" is a state of its own. Nothing is sent from
// it, and what the user changed meanwhile is saved merged by a later read.
describe("preferencesStore when the read fails (issue #2253)", () => {
  const STORED = {
    user_id: "u",
    saved_filters: {
      inventory: { search: "foo", template_id: "t-1", topology_type: "CLOUD" },
      topologies: { search: "lab" },
    },
    page_sizes: { inventory: 25, topologies: 10 },
    extras: { "sort:reservations": { sortBy: "start_time", sortDir: "asc" }, theme: "dark" },
    updated_at: "",
  };
  const store = () => usePreferencesStore.getState();
  const FAILED = new Error("down");

  /** Every way a read ends without saying what is stored. */
  const UNREADABLE: [string, () => void][] = [
    ["an error", () => mockedGet.mockRejectedValueOnce(FAILED)],
    ["no body", () => mockedGet.mockResolvedValueOnce(undefined)],
    ["null", () => mockedGet.mockResolvedValueOnce(null)],
    ["a list", () => mockedGet.mockResolvedValueOnce([])],
    ["text", () => mockedGet.mockResolvedValueOnce("ok")],
    ["an empty object", () => mockedGet.mockResolvedValueOnce({})],
    ...["saved_filters", "page_sizes", "extras"].flatMap((key): [string, () => void][] => [
      [`no ${key}`, () => mockedGet.mockResolvedValueOnce({ ...STORED, [key]: undefined })],
      [`a null ${key}`, () => mockedGet.mockResolvedValueOnce({ ...STORED, [key]: null })],
      [`a list as ${key}`, () => mockedGet.mockResolvedValueOnce({ ...STORED, [key]: [] })],
    ]),
  ];

  beforeEach(() => {
    mockedGet.mockReset();
    mockedPatch.mockReset();
    mockedPatch.mockResolvedValue(STORED);
    store().clear();
  });

  it("tells could-not-be-read from read-and-nothing-stored", async () => {
    expect(store()).toMatchObject({ loaded: false, loadFailure: null });
    mockedGet.mockRejectedValueOnce(FAILED);
    await store().load();
    expect(store()).toMatchObject({ loaded: false, loadFailure: { error: FAILED } });
    mockedGet.mockResolvedValueOnce({ ...STORED, saved_filters: {}, page_sizes: {}, extras: {} });
    await store().load();
    expect(store()).toMatchObject({ loaded: true, loadFailure: null, savedFilters: {} });
  });

  it.each(UNREADABLE)(
    "after %s nothing is sent, and a later read saves every change once, merged",
    async (_what, answer) => {
      answer();
      await store().load();
      expect(store().loaded).toBe(false);
      expect(store().loadFailure).not.toBeNull();

      store().setSavedFilter("inventory", { search: "", status: "OFFLINE" }, ["status"]);
      store().setPageSize("inventory", 100);
      store().setSortState("reservations", { sortBy: "status", sortDir: "desc" });
      _flushPendingPatchForTest();
      expect(mockedPatch).not.toHaveBeenCalled();
      // The change itself is on screen at once.
      expect(store().savedFilters.inventory).toEqual({ search: "", status: "OFFLINE" });
      expect(store().getPageSize("inventory", 50)).toBe(100);

      mockedGet.mockResolvedValueOnce(STORED);
      await store().load();
      _flushPendingPatchForTest();
      expect(mockedPatch.mock.calls).toEqual([
        [
          {
            saved_filters: { inventory: { ...STORED.saved_filters.inventory, status: "OFFLINE" } },
            saved_filter_fields: { inventory: ["status"] },
            page_sizes: { inventory: 100 },
            extras: { "sort:reservations": { sortBy: "status", sortDir: "desc" } },
          },
        ],
      ]);
      expect(store().savedFilters.topologies).toEqual({ search: "lab" });
      expect(store().pageSizes).toEqual({ inventory: 100, topologies: 10 });
      expect(store().extras.theme).toBe("dark");
    },
  );

  it("a change held through several failed reads is still saved once", async () => {
    store().setSavedFilter("inventory", { search: "", status: "OFFLINE" }, ["status"]);
    for (let i = 0; i < 3; i++) {
      mockedGet.mockRejectedValueOnce(FAILED);
      await store().load();
    }
    store().setSavedFilter("inventory", { search: "typed", status: "OFFLINE" }, ["search"]);
    _flushPendingPatchForTest();
    expect(mockedPatch).not.toHaveBeenCalled();
    mockedGet.mockResolvedValueOnce(STORED);
    await store().load();
    _flushPendingPatchForTest();
    expect(mockedPatch).toHaveBeenCalledTimes(1);
    expect(mockedPatch.mock.calls[0][0].saved_filters).toEqual({
      inventory: { ...STORED.saved_filters.inventory, search: "typed", status: "OFFLINE" },
    });
    expect(mockedPatch.mock.calls[0][0].saved_filter_fields).toEqual({
      inventory: ["status", "search"],
    });
  });

  it("a filter saved whole leaves no stored field behind, nor does a change after it", async () => {
    store().setSavedFilter("inventory", { search: "" }, "all");
    store().setSavedFilter("inventory", { search: "", status: "OFFLINE" }, ["status"]);
    mockedGet.mockResolvedValueOnce(STORED);
    await store().load();
    _flushPendingPatchForTest();
    expect(mockedPatch.mock.calls[0][0].saved_filters).toEqual({
      inventory: { search: "", status: "OFFLINE" },
    });
    // Not named, so the service replaces the stored object whole.
    expect(mockedPatch.mock.calls[0][0].saved_filter_fields).toEqual({});
  });

  it("asks again after a failure, never twice at once, and not at all after a success", async () => {
    mockedGet.mockRejectedValueOnce(FAILED);
    await Promise.all([store().load(), store().load(), store().load()]);
    expect(mockedGet).toHaveBeenCalledTimes(1);
    mockedGet.mockResolvedValueOnce(STORED);
    await store().load();
    expect(mockedGet).toHaveBeenCalledTimes(2);
    // A read that would fail now cannot replace the values held.
    mockedGet.mockRejectedValue(FAILED);
    await store().load();
    expect(mockedGet).toHaveBeenCalledTimes(2);
    expect(store()).toMatchObject({ loaded: true, loadFailure: null });
    expect(store().savedFilters).toEqual(STORED.saved_filters);
  });

  it.each(["answers", "fails"])(
    "a read begun before a sign-out that %s after it is not the next account's",
    async (ends) => {
      let end!: () => void;
      mockedGet.mockReturnValueOnce(
        new Promise((resolve, reject) => {
          end = () => (ends === "answers" ? resolve(STORED) : reject(FAILED));
        }),
      );
      const first = store().load();
      store().clear();
      let answerSecond!: (value: unknown) => void;
      mockedGet.mockReturnValueOnce(new Promise((resolve) => (answerSecond = resolve)));
      const second = store().load();
      expect(mockedGet).toHaveBeenCalledTimes(2);

      end();
      await first;
      expect(store()).toMatchObject({ loaded: false, loadFailure: null, savedFilters: {} });
      // Still one read out: the first one's end did not free the second's place.
      void store().load();
      expect(mockedGet).toHaveBeenCalledTimes(2);
      store().setSavedFilter("inventory", { search: "", status: "OFFLINE" }, ["status"]);

      answerSecond({ ...STORED, saved_filters: { inventory: { search: "bob" } } });
      await second;
      _flushPendingPatchForTest();
      expect(mockedPatch.mock.calls[0][0].saved_filters).toEqual({
        inventory: { search: "bob", status: "OFFLINE" },
      });
    },
  );

  it("sign-out drops the failure and the writes held through it", async () => {
    mockedGet.mockRejectedValueOnce(FAILED);
    await store().load();
    store().setSavedFilter("inventory", { search: "", status: "OFFLINE" }, ["status"]);
    store().clear();
    expect(store()).toMatchObject({ loaded: false, loadFailure: null });
    mockedGet.mockResolvedValueOnce(STORED);
    await store().load();
    _flushPendingPatchForTest();
    expect(mockedPatch).not.toHaveBeenCalled();
  });
});

// Issue #2271: another tab of the account may have saved a newer value of any field
// this tab shows, so a save names the fields the person changed here and no others.
describe("preferencesStore names what a filter save changes (issue #2271)", () => {
  const store = () => usePreferencesStore.getState();
  /** Sends what is queued and answers what the PATCH named for the Inventory list. */
  const send = () => {
    _flushPendingPatchForTest();
    return mockedPatch.mock.lastCall?.[0].saved_filter_fields.inventory;
  };
  /** Lets the answers of the PATCHes sent reach the store. */
  const answered = () => new Promise((resolve) => setTimeout(resolve, 0));
  const change = (filter: object, ...changed: string[]) =>
    store().setSavedFilter("inventory", filter, changed);

  beforeEach(() => {
    mockedPatch.mockReset();
    mockedPatch.mockResolvedValue({});
    store().clear();
    usePreferencesStore.setState({
      loaded: true,
      savedFilters: { inventory: { search: "r", topology_type: "CLOUD" } },
    });
  });

  it("names each field changed since the last save, once, and forgets it once saved", async () => {
    change({ search: "r", topology_type: "CLOUD", status: "OFFLINE" }, "status");
    change({ search: "r", status: "OFFLINE" }, "topology_type");
    change({ search: "r", status: "RESERVED" }, "status");
    expect(send()).toEqual(["status", "topology_type"]);
    await answered();
    change({ search: "x", status: "RESERVED" }, "search");
    expect(send()).toEqual(["search"]);
  });

  it("names a cleared field, which the object it sends does not hold", () => {
    change({ search: "r" }, "topology_type");
    expect(send()).toEqual(["topology_type"]);
    expect(mockedPatch.mock.lastCall?.[0].saved_filters).toEqual({ inventory: { search: "r" } });
  });

  it("names nothing after Clear filters, and only the later change once that is saved", async () => {
    store().setSavedFilter("inventory", { search: "" }, "all");
    expect(send()).toBeUndefined();
    change({ search: "", status: "OFFLINE" }, "status");
    await answered();
    // Clear filters was saved while the change waited: the change alone is left.
    expect(send()).toEqual(["status"]);
  });

  it("names a field again with the next change, of any page, when its save failed", async () => {
    mockedPatch.mockRejectedValueOnce(new Error("down"));
    change({ search: "r", topology_type: "CLOUD", status: "OFFLINE" }, "status");
    send();
    await answered();
    mockedPatch.mockRejectedValueOnce(new Error("down"));
    store().setSavedFilter("topologies", { search: "", owner: "mine" }, ["owner"]);
    expect(send()).toEqual(["status"]);
    expect(mockedPatch.mock.lastCall?.[0].saved_filter_fields.topologies).toEqual(["owner"]);
    await answered();
    change({ search: "x", topology_type: "CLOUD", status: "OFFLINE" }, "search");
    expect(send()).toEqual(["status", "search"]);
    expect(mockedPatch.mock.lastCall?.[0].saved_filter_fields.topologies).toEqual(["owner"]);
    await answered();
    change({ search: "y", topology_type: "CLOUD", status: "OFFLINE" }, "search");
    expect(send()).toEqual(["search"]);
  });

  it("replaces the object again with the page's next change when the save of Clear filters failed", async () => {
    mockedPatch.mockRejectedValueOnce(new Error("down"));
    store().setSavedFilter("inventory", { search: "" }, "all");
    send();
    await answered();
    change({ search: "", status: "OFFLINE" }, "status");
    expect(send()).toBeUndefined();
    expect(mockedPatch.mock.lastCall?.[0].saved_filters).toEqual({
      inventory: { search: "", status: "OFFLINE" },
    });
  });

  it("still names a field changed again while its save was out", async () => {
    change({ search: "r", status: "OFFLINE" }, "status");
    send();
    change({ search: "r", status: "RESERVED" }, "status");
    await answered();
    expect(send()).toEqual(["status"]);
  });

  it("keeps a change held through the read named until a save of it succeeds", async () => {
    store().clear();
    change({ search: "", status: "OFFLINE" }, "status");
    mockedGet.mockResolvedValueOnce({
      saved_filters: { inventory: { search: "foo" } },
      page_sizes: {},
      extras: {},
    });
    await store().load();
    mockedPatch.mockRejectedValueOnce(new Error("down"));
    expect(send()).toEqual(["status"]);
    await answered();
    change({ search: "bar", status: "OFFLINE" }, "search");
    expect(send()).toEqual(["status", "search"]);
  });

  it("a save answered after a sign-out settles no change of the next account", async () => {
    let answer: (value: object) => void = () => {};
    mockedPatch.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve as never; }));
    change({ search: "a" }, "search");
    send();
    store().clear();
    usePreferencesStore.setState({ loaded: true });
    change({ search: "b" }, "search");
    answer({});
    await answered();
    expect(send()).toEqual(["search"]);
  });

  it("a sign-out forgets the changes whose save failed", async () => {
    mockedPatch.mockRejectedValueOnce(new Error("down"));
    change({ search: "r", status: "OFFLINE" }, "status");
    send();
    await answered();
    store().clear();
    usePreferencesStore.setState({ loaded: true });
    change({ search: "x" }, "search");
    expect(send()).toEqual(["search"]);
  });
});

// Issue #2272: a change is let go only when a save carrying it succeeded. Until then it
// is unsaved, the store says why, and whoever asks again sends it, never a timer.
describe("preferencesStore when a save fails (issue #2272)", () => {
  const store = () => usePreferencesStore.getState();
  const DOWN = new Error("down");
  const STORED = {
    saved_filters: { inventory: { search: "foo" } },
    page_sizes: { topologies: 10 },
    extras: { theme: "dark" },
  };
  const SORT = { sortBy: "status", sortDir: "desc" as const };
  /** What the three changes of `changeEverything` are in one PATCH over STORED. */
  const EVERYTHING = {
    saved_filters: { inventory: { search: "foo", status: "OFFLINE" } },
    saved_filter_fields: { inventory: ["status"] },
    page_sizes: { inventory: 100 },
    extras: { "sort:reservations": SORT },
  };
  const NOTHING = { saved_filters: {}, saved_filter_fields: {}, page_sizes: {}, extras: {} };
  const changeEverything = (search: string) => {
    store().setSavedFilter("inventory", { search, status: "OFFLINE" }, ["status"]);
    store().setPageSize("inventory", 100);
    store().setSortState("reservations", SORT);
  };
  const sent = () => mockedPatch.mock.calls.map(([patch]) => patch);
  const pass = (ms: number) => vi.advanceTimersByTimeAsync(ms);
  /** Holds the next save until the function it answers is called. */
  const holdSave = () => {
    let end!: (how: "succeeds" | "fails") => void;
    mockedPatch.mockImplementationOnce(
      () =>
        new Promise((resolve, reject) => {
          end = (how) => (how === "succeeds" ? resolve({}) : reject(DOWN));
        }),
    );
    return async (how: "succeeds" | "fails") => {
      end(how);
      await pass(0);
    };
  };

  beforeEach(async () => {
    vi.useFakeTimers();
    mockedGet.mockReset();
    mockedGet.mockResolvedValue(STORED);
    mockedPatch.mockReset();
    mockedPatch.mockResolvedValue({});
    store().clear();
    await store().load();
  });
  afterEach(() => {
    store().clear();
    vi.useRealTimers();
  });

  it.each(["before the read succeeded", "after it"])(
    "changes made %s stay unsaved when their save fails, and the next try saves each once",
    async (when) => {
      if (when === "before the read succeeded") {
        store().clear();
        changeEverything("");
        await store().load();
      } else changeEverything("foo");
      mockedPatch.mockRejectedValueOnce(DOWN);
      await pass(200);
      expect(sent()).toEqual([EVERYTHING]);
      expect(store()).toMatchObject({ loaded: true, saveFailure: { error: DOWN } });

      await store().catchUp();
      expect(sent()).toEqual([EVERYTHING, EVERYTHING]);
      expect(store().saveFailure).toBeNull();
      // Saved: neither another try nor a later change carries any of them again.
      await store().catchUp();
      store().setPageSize("topologies", 25);
      await pass(200);
      expect(sent().slice(2)).toEqual([{ ...NOTHING, page_sizes: { topologies: 25 } }]);
    },
  );

  it("any later change carries what a failed save left, with the value it has by then", async () => {
    mockedPatch.mockRejectedValueOnce(DOWN);
    changeEverything("foo");
    await pass(200);
    store().setPageSize("inventory", 25);
    await pass(200);
    expect(sent()[1]).toEqual({ ...EVERYTHING, page_sizes: { inventory: 25 } });
    expect(store().saveFailure).toBeNull();
  });

  it("never sends a failed save again by itself", async () => {
    mockedPatch.mockRejectedValue(DOWN);
    changeEverything("foo");
    await pass(10 * 60_000);
    expect(sent()).toHaveLength(1);
    expect(store().saveFailure).toEqual({ error: DOWN });
  });

  it("a sign-out drops the failure and the changes left unsaved", async () => {
    mockedPatch.mockRejectedValueOnce(DOWN);
    changeEverything("foo");
    await pass(200);
    store().clear();
    expect(store().saveFailure).toBeNull();
    await store().catchUp();
    await store().catchUp();
    await pass(1_000);
    expect(store().loaded).toBe(true);
    expect(sent()).toHaveLength(1);
  });

  it("trying again reads while no read has succeeded, and sends nothing", async () => {
    store().clear();
    mockedGet.mockReset();
    mockedGet.mockRejectedValue(DOWN);
    changeEverything("");
    await store().catchUp();
    await store().catchUp();
    await pass(1_000);
    expect(mockedGet).toHaveBeenCalledTimes(2);
    expect(sent()).toEqual([]);
  });

  it("trying again does nothing while no save has failed: a waiting change keeps its wait", async () => {
    store().setPageSize("inventory", 100);
    await store().catchUp();
    expect(sent()).toEqual([]);
    const end = holdSave();
    await pass(200);
    await store().catchUp();
    expect(sent()).toHaveLength(1);
    await end("succeeds");
    await store().catchUp();
    expect(sent()).toHaveLength(1);
  });

  it("trying again joins a save already out, and takes along a change still waiting", async () => {
    mockedPatch.mockRejectedValueOnce(DOWN);
    store().setPageSize("inventory", 100);
    await pass(200);
    store().setPageSize("topologies", 25);
    const end = holdSave();
    const tries = [store().catchUp(), store().catchUp()];
    expect(sent()[1].page_sizes).toEqual({ inventory: 100, topologies: 25 });
    // The failure stands until the save succeeds.
    expect(store().saveFailure).toEqual({ error: DOWN });
    await end("succeeds");
    await Promise.all(tries);
    await pass(1_000);
    expect(sent()).toHaveLength(2);
    expect(store().saveFailure).toBeNull();
  });

  it("a change taken along by a try that fails is not sent again when its own wait ends", async () => {
    mockedPatch.mockRejectedValue(DOWN);
    store().setPageSize("inventory", 100);
    await pass(200);
    store().setPageSize("topologies", 25);
    await store().catchUp();
    await pass(5_000);
    expect(sent()).toHaveLength(2);
  });

  it("a change due at a sign-out does not send the next account's failed save again", async () => {
    holdSave();
    store().setPageSize("inventory", 100);
    await pass(200);
    store().setPageSize("topologies", 100);
    await pass(200);
    store().clear();
    await store().load();
    mockedPatch.mockRejectedValue(DOWN);
    store().setPageSize("inventory", 25);
    await pass(5_000);
    expect(sent()).toHaveLength(2);
    expect(store().saveFailure).toEqual({ error: DOWN });
  });

  // An earlier save that arrives after a later one would store its older value.
  it.each([
    ["succeeds", { inventory: ["status"] }],
    ["fails", { inventory: ["status", "search"] }],
  ] as const)(
    "sends one save at a time: changes made while one is out follow once it %s",
    async (how, named) => {
      const end = holdSave();
      store().setSavedFilter("inventory", { search: "x", status: "OFFLINE" }, ["status", "search"]);
      await pass(200);
      store().setSavedFilter("inventory", { search: "x", status: "RESERVED" }, ["status"]);
      await pass(200);
      store().setPageSize("inventory", 100);
      await pass(5_000);
      expect(sent()).toHaveLength(1);

      await end(how);
      expect(sent().slice(1)).toEqual([
        {
          ...NOTHING,
          saved_filters: { inventory: { search: "x", status: "RESERVED" } },
          saved_filter_fields: named,
          page_sizes: { inventory: 100 },
        },
      ]);
      await pass(5_000);
      expect(sent()).toHaveLength(2);
      expect(store().saveFailure).toBeNull();
    },
  );

  it.each(["succeeds", "fails"] as const)(
    "a save begun before a sign-out that %s after it is not the next account's",
    async (how) => {
      const endFirst = holdSave();
      store().setPageSize("inventory", 100);
      await pass(200);
      // Due while the first is out: the sign-out drops it.
      store().setPageSize("topologies", 100);
      await pass(200);
      store().clear();
      await store().load();
      // The next account's save does not wait for the first one's.
      const endSecond = holdSave();
      store().setPageSize("inventory", 25);
      await pass(200);
      expect(sent()[1]).toEqual({ ...NOTHING, page_sizes: { inventory: 25 } });

      await endFirst(how);
      expect(store().saveFailure).toBeNull();
      // Still one out, and its change still unsaved.
      store().setPageSize("inventory", 50);
      await pass(200);
      expect(sent()).toHaveLength(2);
      await endSecond("fails");
      expect(sent().slice(2)).toEqual([{ ...NOTHING, page_sizes: { inventory: 50 } }]);
    },
  );
});
