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
  /** Why the latest save failed, until one succeeds; null otherwise. A save carries
   * every change not saved yet, so the first that succeeds saves them all. */
  saveFailure: { error: unknown } | null;
  /** Read the stored preferences once per account signed in. Does nothing once a read
   * succeeded, and joins a read already out, so any caller may ask again. */
  load: () => Promise<void>;
  /** Try again whatever failed: the read while none has succeeded, else the save of the
   * changes a failed one left unsaved. Does nothing when neither is owed, and joins
   * one already out, so any caller may ask at any time. */
  catchUp: () => Promise<void>;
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

let patchTimer: ReturnType<typeof setTimeout> | null = null;

// Every change no save has carried to the server yet (issues #985, #2253, #2271, and
// #2272), whether the preferences are not read, the save is waiting or out, or it
// failed. It holds which values changed; the values are the store's own. Each change
// has a number, so a save that succeeds settles the changes made up to it and none made
// since, and one that fails settles none: every save carries all that is left here.
//
// A page's filter object is what this tab shows, and another tab of the account may
// have saved a newer value of any field in it, so a save names the fields the person
// changed here (`saved_filter_fields`) and the service leaves every other stored field
// alone.
interface UnsavedFilter {
  /** The number of the last change of each stored field the person changed. */
  fields: Map<string, number>;
  /** The number of the last choice of every field at once (Clear filters), which
   * replaces the page's stored object; null when there is none. */
  all: number | null;
}

let unsavedFilters: Record<string, UnsavedFilter> = {};
/** The number of the last change of each page's size, and of each key of `extras`. */
const unsavedPageSizes = new Map<string, number>();
const unsavedExtras = new Map<string, number>();
let changes = 0;

function recordFilterChange(page: string, changed: readonly string[] | "all") {
  const unsaved = (unsavedFilters[page] ??= { fields: new Map(), all: null });
  changes += 1;
  if (changed === "all") unsaved.all = changes;
  else for (const field of changed) unsaved.fields.set(field, changes);
}

function settleUpTo(upTo: number, numbers: Map<string, number>) {
  for (const [key, change] of numbers) if (change <= upTo) numbers.delete(key);
}

function settleChanges(upTo: number) {
  for (const [page, unsaved] of Object.entries(unsavedFilters)) {
    if (unsaved.all !== null && unsaved.all <= upTo) unsaved.all = null;
    settleUpTo(upTo, unsaved.fields);
    if (unsaved.all === null && unsaved.fields.size === 0) delete unsavedFilters[page];
  }
  settleUpTo(upTo, unsavedPageSizes);
  settleUpTo(upTo, unsavedExtras);
}

function pick<T>(from: Record<string, T>, keys: Iterable<string>): Record<string, T> {
  return Object.fromEntries([...keys].map((key) => [key, from[key]]));
}

/** The PATCH that saves every change not saved yet, or null when there is none. */
function unsavedPatch(): PreferencesPatch | null {
  const pages = Object.keys(unsavedFilters);
  if (pages.length + unsavedPageSizes.size + unsavedExtras.size === 0) return null;
  const { savedFilters, pageSizes, extras } = usePreferencesStore.getState();
  const named: Record<string, string[]> = {};
  for (const page of pages) {
    const { all, fields } = unsavedFilters[page];
    if (all === null) named[page] = [...fields.keys()];
  }
  return {
    saved_filters: pick(savedFilters, pages),
    saved_filter_fields: named,
    page_sizes: pick(pageSizes, unsavedPageSizes.keys()),
    extras: pick(extras, unsavedExtras.keys()),
  };
}

// The save in flight. One is out at a time, so an earlier one cannot arrive after a
// later one and store its older value; `saveAgain` says that a change was due meanwhile.
let saveInFlight: Promise<void> | null = null;
let saveAgain = false;

/** Sends every unsaved change now. A failure is kept for the layout to say, and the
 * changes stay unsaved: `catchUp` or the next change sends them again, never a timer. */
function save(): Promise<void> {
  if (patchTimer !== null) clearTimeout(patchTimer);
  patchTimer = null;
  const patch = unsavedPatch();
  if (patch === null) return Promise.resolve();
  const upTo = changes;
  const startedAfter = resets;
  const ended = (saveFailure: { error: unknown } | null) => {
    if (startedAfter !== resets) return;
    if (saveFailure === null) settleChanges(upTo);
    usePreferencesStore.setState({ saveFailure });
    saveInFlight = null;
    if (saveAgain) {
      saveAgain = false;
      void save();
    }
  };
  saveInFlight = patchPreferences(patch).then(
    () => ended(null),
    (error: unknown) => ended({ error }),
  );
  return saveInFlight;
}

function saveWhenFree() {
  patchTimer = null;
  if (saveInFlight) saveAgain = true;
  else void save();
}

/** Saves soon, with the changes that follow at once. Until a read succeeds nothing is
 * sent (issues #985 and #2253): the read puts the changes over what it loaded first. */
function scheduleSave() {
  if (!usePreferencesStore.getState().loaded) return;
  if (patchTimer !== null) clearTimeout(patchTimer);
  patchTimer = setTimeout(saveWhenFree, PATCH_DEBOUNCE_MS);
}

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

// The read in flight, and a count of the resets, one for each sign-out or
// change of the signed-in account (`resetOnSignOut`): an answer to a read or a save
// begun before a reset belongs to the previous account.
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

async function readAndApply(set: (state: Partial<PreferencesState>) => void): Promise<void> {
  const startedAfter = resets;
  let prefs: Preferences;
  try {
    prefs = await readStoredPreferences();
  } catch (error) {
    // The changes made stay unsaved for the next read; the layout says so.
    if (startedAfter === resets) set({ loadFailure: { error } });
    return;
  }
  if (startedAfter !== resets) return;
  // Put the changes made before this read succeeded over what it returned, then
  // save them once (issue #985).
  const shown = usePreferencesStore.getState();
  const savedFilters: Record<string, unknown> = { ...prefs.saved_filters };
  for (const [page, unsaved] of Object.entries(unsavedFilters)) {
    savedFilters[page] = mergeUnsavedFilter(savedFilters[page], shown.savedFilters[page], unsaved);
  }
  set({
    savedFilters,
    pageSizes: { ...prefs.page_sizes, ...pick(shown.pageSizes, unsavedPageSizes.keys()) },
    extras: { ...prefs.extras, ...pick(shown.extras, unsavedExtras.keys()) },
    loaded: true,
    loadFailure: null,
  });
  scheduleSave();
}

export const usePreferencesStore = create<PreferencesState>((set, get) => ({
  savedFilters: {},
  pageSizes: {},
  extras: {},
  loaded: false,
  loadFailure: null,
  saveFailure: null,

  load: () => {
    if (get().loaded) return Promise.resolve();
    if (readInFlight) return readInFlight;
    const read = readAndApply(set).finally(() => {
      if (readInFlight === read) readInFlight = null;
    });
    readInFlight = read;
    return read;
  },

  catchUp: () => {
    if (!get().loaded) return get().load();
    if (get().saveFailure === null) return Promise.resolve();
    return saveInFlight ?? save();
  },

  setSavedFilter: (page, filter, changed) => {
    const next = { ...get().savedFilters, [page]: filter };
    set({ savedFilters: next });
    recordFilterChange(page, changed);
    scheduleSave();
  },

  getPageSize: (page, fallback) => {
    const stored = get().pageSizes[page];
    return typeof stored === "number" ? stored : fallback;
  },

  setPageSize: (page, size) => {
    const next = { ...get().pageSizes, [page]: size };
    set({ pageSizes: next });
    unsavedPageSizes.set(page, (changes += 1));
    scheduleSave();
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
    unsavedExtras.set(key, (changes += 1));
    scheduleSave();
  },

  clear: () => {
    if (patchTimer !== null) {
      clearTimeout(patchTimer);
      patchTimer = null;
    }
    unsavedFilters = {};
    unsavedPageSizes.clear();
    unsavedExtras.clear();
    saveInFlight = null;
    saveAgain = false;
    resets += 1;
    readInFlight = null;
    set({
      savedFilters: {},
      pageSizes: {},
      extras: {},
      loaded: false,
      loadFailure: null,
      saveFailure: null,
    });
  },
}));

/** Does now what the debounce would do; without a debounce running it does nothing. */
export function _flushPendingPatchForTest() {
  if (patchTimer === null) return;
  clearTimeout(patchTimer);
  saveWhenFree();
}
