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
  /** `whole` says the person chose every field of `filter` (Clear filters), so
   * no stored field may come back when the write is merged after a late read. */
  setSavedFilter: (page: string, filter: unknown, whole?: boolean) => void;
  getPageSize: (page: string, fallback: number) => number;
  setPageSize: (page: string, size: number) => void;
  getSortState: (page: string) => SortState | null;
  setSortState: (page: string, sort: SortState | null) => void;
  clear: () => void;
}

const PATCH_DEBOUNCE_MS = 200;

let pendingPatch: PreferencesPatch = {};
let patchTimer: ReturnType<typeof setTimeout> | null = null;

function flush() {
  const payload = pendingPatch;
  pendingPatch = {};
  patchTimer = null;
  if (Object.keys(payload).length === 0) return;
  patchPreferences(payload).catch(() => {
    // Silently swallow: prefs are best-effort and shouldn't break UX.
  });
}

function scheduleFlush() {
  if (patchTimer !== null) clearTimeout(patchTimer);
  patchTimer = setTimeout(flush, PATCH_DEBOUNCE_MS);
}

// Writes made before a preferences read succeeds (issues #985 and #2253). A
// page builds its filter object from whatever the store holds, and before the
// load that is the defaults (an empty search), so sending such an object as it
// stands would overwrite the saved values with defaults the user never chose.
// Until `loaded` is true nothing is sent, whether the read is still out or
// failed: each write is recorded here, and when a read succeeds the store
// applies only what the user changed on top of the loaded value and queues the
// merged result once.
interface PreLoadFilterWrite {
  latest: unknown;
  // Keys of an object filter the user changed. null means the whole value is
  // the user's choice: the filter was not a plain object, or was cleared.
  touched: Set<string> | null;
}

let preLoadFilters: Record<string, PreLoadFilterWrite> = {};
let preLoadPageSizes: Record<string, number> = {};
let preLoadExtras: Record<string, unknown> = {};

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

// Every page filter serializes its defaults as absent or the empty string, so
// absent, null, and "" are the same unchosen value when comparing writes.
function isUnset(value: unknown): boolean {
  return value === undefined || value === null || value === "";
}

function sameFilterValue(a: unknown, b: unknown): boolean {
  if (isUnset(a) && isUnset(b)) return true;
  return JSON.stringify(a) === JSON.stringify(b);
}

function recordPreLoadFilter(page: string, filter: unknown, whole: boolean) {
  const prior = preLoadFilters[page];
  if (whole || !isPlainObject(filter) || (prior && prior.touched === null)) {
    preLoadFilters[page] = { latest: filter, touched: null };
    return;
  }
  const previous = prior && isPlainObject(prior.latest) ? prior.latest : {};
  const touched = new Set(prior?.touched ?? []);
  for (const key of new Set([...Object.keys(previous), ...Object.keys(filter)])) {
    if (!sameFilterValue(previous[key], filter[key])) touched.add(key);
  }
  preLoadFilters[page] = { latest: filter, touched };
}

function mergePreLoadFilter(loaded: unknown, write: PreLoadFilterWrite): unknown {
  if (write.touched === null) return write.latest;
  const latest = write.latest as Record<string, unknown>;
  const merged: Record<string, unknown> = isPlainObject(loaded) ? { ...loaded } : {};
  for (const key of write.touched) {
    if (key in latest) merged[key] = latest[key];
    else delete merged[key];
  }
  return merged;
}

function resetPreLoadWrites() {
  preLoadFilters = {};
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
  for (const [page, write] of Object.entries(preLoadFilters)) {
    const merged = mergePreLoadFilter(savedFilters[page], write);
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

  setSavedFilter: (page, filter, whole = false) => {
    const next = { ...get().savedFilters, [page]: filter };
    set({ savedFilters: next });
    if (!get().loaded) {
      recordPreLoadFilter(page, filter, whole);
      return;
    }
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
