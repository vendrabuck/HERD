import { create } from "zustand";
import { getPreferences, patchPreferences } from "@/api/userProfile";
import type { Preferences, PreferencesPatch } from "@/api/userProfile";

// A page's persisted column sort: which field, which direction. Stored under
// the generic `extras` bucket (issue #844), keyed `sort:<page>` so it sits
// alongside `page_sizes`'s per-page keying (the getPageSize/setPageSize
// precedent, issue #599) without needing its own top-level Preferences field.
export interface SortState {
  sortBy: string;
  sortDir: "asc" | "desc";
}

function sortExtraKey(page: string): string {
  return `sort:${page}`;
}

function isSortState(value: unknown): value is SortState {
  if (typeof value !== "object" || value === null) return false;
  const v = value as Record<string, unknown>;
  return (
    typeof v.sortBy === "string" && (v.sortDir === "asc" || v.sortDir === "desc")
  );
}

interface PreferencesState {
  savedFilters: Record<string, unknown>;
  pageSizes: Record<string, number>;
  extras: Record<string, unknown>;
  /** True once a read succeeded: only then do the three objects hold what the
   * server stores. Not read is not the same as nothing stored (issue #2253). */
  loaded: boolean;
  /** Why the latest read failed, while none has succeeded; null otherwise. */
  loadFailure: { error: unknown } | null;
  /** Read the stored preferences once per account signed in. Does nothing once a read
   * succeeded, and joins a read already out, so any caller may ask again. */
  load: () => Promise<void>;
  /** `filter` is the page's whole filter object as this tab shows it; `changed`
   * names the stored fields of it the person just changed, or is "all" when the person
   * chose every field (Clear filters). The save changes the fields named and those of
   * earlier changes no save has carried yet, and no others. */
  setSavedFilter: (page: string, filter: object, changed: readonly string[] | "all") => void;
  getPageSize: (page: string, fallback: number) => number;
  setPageSize: (page: string, size: number) => void;
  getSortState: (page: string) => SortState | null;
  setSortState: (page: string, sort: SortState | null) => void;
  clear: () => void;
}

const PATCH_DEBOUNCE_MS = 200;

let pendingPatch: PreferencesPatch = {};
let patchTimer: ReturnType<typeof setTimeout> | null = null;

// The filter changes of each page that no save has carried to the server yet
// (issues #985, #2253, and #2271). A page's filter object is what this tab shows,
// and another tab of the account may have saved a newer value of any field in it, so
// a save names the fields the person changed here (`saved_filter_fields`) and the
// service leaves every other stored field alone. Each change has a number, so
// a save that succeeds settles the changes made up to it and none made since; after
// one that failed, or is not answered yet, the page's next save names its fields too.
interface UnsavedFilter {
  /** The number of the last change of each stored field the person changed. */
  fields: Map<string, number>;
  /** The number of the last choice of every field at once (Clear filters), which
   * replaces the page's stored object; null when there is none. */
  all: number | null;
}

let unsavedFilters: Record<string, UnsavedFilter> = {};
let filterChanges = 0;

function recordFilterChange(page: string, changed: readonly string[] | "all") {
  const unsaved = (unsavedFilters[page] ??= { fields: new Map(), all: null });
  filterChanges += 1;
  if (changed === "all") unsaved.all = filterChanges;
  else for (const field of changed) unsaved.fields.set(field, filterChanges);
}

function settleFilterChanges(pages: string[], upTo: number) {
  for (const page of pages) {
    const unsaved = unsavedFilters[page];
    if (!unsaved) continue;
    if (unsaved.all !== null && unsaved.all <= upTo) unsaved.all = null;
    for (const [field, change] of unsaved.fields) {
      if (change <= upTo) unsaved.fields.delete(field);
    }
    if (unsaved.all === null && unsaved.fields.size === 0) delete unsavedFilters[page];
  }
}

function flush() {
  const payload = pendingPatch;
  pendingPatch = {};
  patchTimer = null;
  if (Object.keys(payload).length === 0) return;
  const pages = Object.keys(payload.saved_filters ?? {});
  const upTo = filterChanges;
  payload.saved_filter_fields = {};
  for (const page of pages) {
    const unsaved = unsavedFilters[page];
    if (unsaved?.all === null) payload.saved_filter_fields[page] = [...unsaved.fields.keys()];
  }
  patchPreferences(payload).then(
    () => settleFilterChanges(pages, upTo),
    () => {
      // Silently swallow: prefs are best-effort and shouldn't break UX.
    },
  );
}

function scheduleFlush() {
  if (patchTimer !== null) clearTimeout(patchTimer);
  patchTimer = setTimeout(flush, PATCH_DEBOUNCE_MS);
}

// Writes made before a preferences read succeeds (issues #985 and #2253). Until
// `loaded` is true nothing is sent, whether the read is still out or failed: each
// filter change is recorded above, each page size and sort here, and when a read
// succeeds the store puts them over the loaded values and queues them once.
let preLoadPageSizes: Record<string, number> = {};
let preLoadExtras: Record<string, unknown> = {};

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** The loaded filter object of a page with this tab's unsaved changes put over it. */
function mergeUnsavedFilter(loaded: unknown, shown: unknown, unsaved: UnsavedFilter): unknown {
  if (unsaved.all !== null) return shown;
  const merged: Record<string, unknown> = isPlainObject(loaded) ? { ...loaded } : {};
  const latest = isPlainObject(shown) ? shown : {};
  for (const field of unsaved.fields.keys()) {
    if (field in latest) merged[field] = latest[field];
    else delete merged[field];
  }
  return merged;
}

function resetPreLoadWrites() {
  preLoadPageSizes = {};
  preLoadExtras = {};
}

// The read in flight, and a count of the resets, one for each sign-out or
// change of the signed-in account (`resetOnSignOut`): an answer to a read begun
// before a reset belongs to the previous account.
let readInFlight: Promise<void> | null = null;
let resets = 0;

// The service answers all three objects on every read (OPS-PREF-1). An answer
// without one of them does not say what is stored, so it is a failed read,
// never "nothing stored"; loadFailureDetail words it as an unreadable answer.
async function readStoredPreferences(): Promise<Preferences> {
  const prefs = await getPreferences();
  const usable =
    isPlainObject(prefs) &&
    isPlainObject(prefs.saved_filters) &&
    isPlainObject(prefs.page_sizes) &&
    isPlainObject(prefs.extras);
  if (!usable) throw new TypeError("the preferences answer does not hold the stored objects");
  return prefs;
}

function queuePatch(partial: PreferencesPatch) {
  pendingPatch = {
    saved_filters: { ...(pendingPatch.saved_filters ?? {}), ...(partial.saved_filters ?? {}) },
    page_sizes: { ...(pendingPatch.page_sizes ?? {}), ...(partial.page_sizes ?? {}) },
    extras: { ...(pendingPatch.extras ?? {}), ...(partial.extras ?? {}) },
  };
  scheduleFlush();
}

async function readAndApply(set: (state: Partial<PreferencesState>) => void): Promise<void> {
  const startedAfter = resets;
  let prefs: Preferences;
  try {
    prefs = await readStoredPreferences();
  } catch (error) {
    // The held writes stay held for the next read; the layout says so.
    if (startedAfter === resets) set({ loadFailure: { error } });
    return;
  }
  if (startedAfter !== resets) return;
  const savedFilters: Record<string, unknown> = { ...prefs.saved_filters };
  const pageSizes: Record<string, number> = { ...prefs.page_sizes };
  const extras: Record<string, unknown> = { ...prefs.extras };
  // Apply the writes made before this read succeeded on top of what it
  // returned, then save the merged values once (issue #985).
  const filterWrites: Record<string, unknown> = {};
  const shown = usePreferencesStore.getState().savedFilters;
  for (const [page, unsaved] of Object.entries(unsavedFilters)) {
    const merged = mergeUnsavedFilter(savedFilters[page], shown[page], unsaved);
    savedFilters[page] = merged;
    filterWrites[page] = merged;
  }
  Object.assign(pageSizes, preLoadPageSizes);
  Object.assign(extras, preLoadExtras);
  const patch: PreferencesPatch = {
    saved_filters: filterWrites,
    page_sizes: { ...preLoadPageSizes },
    extras: { ...preLoadExtras },
  };
  const hasWrites =
    Object.keys(filterWrites).length > 0 ||
    Object.keys(preLoadPageSizes).length > 0 ||
    Object.keys(preLoadExtras).length > 0;
  resetPreLoadWrites();
  set({ savedFilters, pageSizes, extras, loaded: true, loadFailure: null });
  if (hasWrites) queuePatch(patch);
}

export const usePreferencesStore = create<PreferencesState>((set, get) => ({
  savedFilters: {},
  pageSizes: {},
  extras: {},
  loaded: false,
  loadFailure: null,

  load: () => {
    if (get().loaded) return Promise.resolve();
    if (readInFlight) return readInFlight;
    const read = readAndApply(set).finally(() => {
      if (readInFlight === read) readInFlight = null;
    });
    readInFlight = read;
    return read;
  },

  setSavedFilter: (page, filter, changed) => {
    const next = { ...get().savedFilters, [page]: filter };
    set({ savedFilters: next });
    recordFilterChange(page, changed);
    if (!get().loaded) return;
    queuePatch({ saved_filters: { [page]: filter } });
  },

  getPageSize: (page, fallback) => {
    const stored = get().pageSizes[page];
    return typeof stored === "number" ? stored : fallback;
  },

  setPageSize: (page, size) => {
    const next = { ...get().pageSizes, [page]: size };
    set({ pageSizes: next });
    if (!get().loaded) {
      preLoadPageSizes[page] = size;
      return;
    }
    queuePatch({ page_sizes: { [page]: size } });
  },

  getSortState: (page) => {
    const stored = get().extras[sortExtraKey(page)];
    return isSortState(stored) ? stored : null;
  },

  setSortState: (page, sort) => {
    const key = sortExtraKey(page);
    const next = { ...get().extras, [key]: sort };
    set({ extras: next });
    // extras merges per key server-side (no delete verb), so clearing back to
    // the default sort still sends the key, just with a null value; getSortState
    // treats a non-SortState value (including null) the same as absent.
    if (!get().loaded) {
      preLoadExtras[key] = sort;
      return;
    }
    queuePatch({ extras: { [key]: sort } });
  },

  clear: () => {
    if (patchTimer !== null) {
      clearTimeout(patchTimer);
      patchTimer = null;
    }
    pendingPatch = {};
    unsavedFilters = {};
    resetPreLoadWrites();
    resets += 1;
    readInFlight = null;
    set({ savedFilters: {}, pageSizes: {}, extras: {}, loaded: false, loadFailure: null });
  },
}));

export function _flushPendingPatchForTest() {
  if (patchTimer !== null) {
    clearTimeout(patchTimer);
    patchTimer = null;
  }
  flush();
}
