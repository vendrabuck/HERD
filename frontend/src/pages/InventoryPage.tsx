import { useState, useRef, useEffect, useMemo, Fragment } from "react";
import { useNavigate, Link } from "react-router-dom";
import toast from "react-hot-toast";
import { useQueryClient } from "@tanstack/react-query";
import {
  usePaginatedDevices,
  useCreateDevice,
  useBulkDeleteDevices,
  deviceCabledCount,
  DEVICE_LISTS_KEY,
} from "@/api/inventory";
import { BulkImportExport } from "@/components/ui/BulkImportExport";
import { exportDevices, importDevices } from "@/api/bulk";
import { fetchPorts, useCreatePort, usePorts } from "@/api/ports";
import { useDeviceConnections } from "@/api/connections";
import { fetchTemplate, useTemplates } from "@/api/templates";
import { useAuthStore } from "@/stores/authStore";
import { cableFarEndsByPort } from "@/lib/cableFarEnds";
import { copyName } from "@/lib/copyName";
import {
  copyOutcomeText,
  copySections,
  fieldDataForCopy,
  portsForCopy,
  type DroppedKeys,
  type PortCopyFailure,
} from "@/lib/deviceCopy";
import { BREAK_ANYWHERE_CLASS, isolated } from "@/lib/operatorText";
import { loadFailureDetail } from "@/lib/errors";
import { toastErrorUntilDismissed, toastSuccessUntilDismissed } from "@/lib/toastUntilDismissed";
import { isAdminRole } from "@/lib/roles";
import { ROW_PRIMARY_CONTROL_CLASS, rowClick } from "@/lib/rowNavigation";
import {
  DEVICE_STATUSES,
  TOPOLOGY_TYPES,
  parseSavedInventoryFilter,
  serializeInventoryFilter,
  type InventoryFilterState,
  type InventorySavedFilter,
} from "@/lib/inventoryFilters";
import { usePreferencesStore } from "@/stores/preferencesStore";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { Pagination } from "@/components/ui/Pagination";
import { FilterSelect, ListFilterLayout, ListFilterPanel } from "@/components/ui/ListFilterPanel";
import { CableFarEnds } from "@/components/devices/CableFarEnds";
import { DeviceInfoPanel } from "@/components/inventory/DeviceInfoPanel";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { TopoBadge } from "@/components/ui/TopoBadge";
import { EmptyRow } from "@/components/ui/EmptyState";
import { NoDevicesMessage } from "@/components/devices/NoDevicesMessage";
import { ValuesWithheldBadge } from "@/components/devices/ValuesWithheldBadge";
import { NO_DEVICES_ON_PAGE_TEXT, NO_FILTER_MATCH_TEXT } from "@/lib/deviceEmptyState";
import { SkeletonRows } from "@/components/ui/Skeleton";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { FilterListError } from "@/components/ui/FilterListError";
import { loadState, noEntries } from "@/lib/loadState";
import { rowsOnScreen, type RowsOnScreen } from "@/lib/rowsOnScreen";
import { templateLabel } from "@/lib/nameLabels";
import { useCheckedFilter } from "@/hooks/useCheckedFilter";
import { HELD_CONTROL_CLASS, useReadAfterAction } from "@/hooks/useReadAfterAction";
import { useRestartOnLatePreferences } from "@/hooks/useRestartOnLatePreferences";
import { applySettled, summarizeBulk } from "@/lib/reservationBulk";
import {
  answerLostText,
  toastBulkOutcome,
  toastWriteFailure,
} from "@/lib/removalOutcome";
import type { Device, DeviceFilters, DeviceStatus, TopologyType } from "@/types/device.types";
import type { Port } from "@/types/port.types";
import type { SectionDefinition } from "@/types/template.types";

const COPY_ANSWER_LOST_TEXT = answerLostText("the copy may have been created");

const PAGE_SIZE_OPTIONS = [25, 50, 100, 200];
const NO_SELECTION: ReadonlySet<string> = new Set();

type CheckboxProps = RowsOnScreen<Device>["checkboxProps"];

function SelectAllCheckbox({ checked, indeterminate, checkboxProps, onChange }: { checked: boolean; indeterminate: boolean; checkboxProps: CheckboxProps; onChange: () => void }) {
  const ref = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (ref.current) ref.current.indeterminate = indeterminate;
  }, [indeterminate]);
  return (
    <input
      ref={ref}
      type="checkbox"
      checked={checked}
      onChange={onChange}
      {...checkboxProps}
      aria-label="Select all devices on this page"
      className="rounded border-gray-300"
    />
  );
}

function CopyIcon() {
  return (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" className="w-4 h-4">
      <path d="M7 3.5A1.5 1.5 0 0 1 8.5 2h3.879a1.5 1.5 0 0 1 1.06.44l3.122 3.12A1.5 1.5 0 0 1 17 6.622V12.5a1.5 1.5 0 0 1-1.5 1.5h-1v-3.379a3 3 0 0 0-.879-2.121L10.5 5.379A3 3 0 0 0 8.379 4.5H7v-1Z" />
      <path d="M4.5 6A1.5 1.5 0 0 0 3 7.5v9A1.5 1.5 0 0 0 4.5 18h7a1.5 1.5 0 0 0 1.5-1.5v-5.879a1.5 1.5 0 0 0-.44-1.06L9.44 6.439A1.5 1.5 0 0 0 8.378 6H4.5Z" />
    </svg>
  );
}

function ChevronIcon({ expanded }: { expanded: boolean }) {
  return (
    <svg
      className={`w-4 h-4 transition-transform ${expanded ? "rotate-90" : ""}`}
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 20 20"
      fill="currentColor"
    >
      <path
        fillRule="evenodd"
        d="M7.21 14.77a.75.75 0 01.02-1.06L11.168 10 7.23 6.29a.75.75 0 111.04-1.08l4.5 4.25a.75.75 0 010 1.08l-4.5 4.25a.75.75 0 01-1.06-.02z"
        clipRule="evenodd"
      />
    </svg>
  );
}

function ExpandedPortsRow({ device, colSpan }: {
  device: Device;
  colSpan: number;
}) {
  const portsQuery = usePorts(device.id);
  const { data: ports } = portsQuery;
  const portsState = loadState(portsQuery, noEntries);
  const connectionsQuery = useDeviceConnections(device.id);
  const { data: connections } = connectionsQuery;
  // A failed connections fetch would otherwise read "Not connected" on every
  // port (issue #1320), so it fails the panel like a failed ports fetch.
  const connectionsState = loadState(connectionsQuery);

  const farEnds = useMemo(() => cableFarEndsByPort(connections, device.id), [connections, device.id]);

  return (
    <tr className="bg-gray-50/50">
      <td colSpan={colSpan} className="px-8 py-3">
        <div className="flex gap-6">
          <DeviceInfoPanel device={device} />
          <div className="flex-1 min-w-0">
            {portsState === "error" ? (
              <LoadError
                what="this device's ports"
                error={portsQuery.error}
                onRetry={() => void portsQuery.refetch()}
                retrying={portsQuery.isFetching}
              />
            ) : portsState === "loading" ? (
              <p className="text-sm text-gray-400">Loading ports...</p>
            ) : !ports || portsState === "empty" ? (
              // No ports: nothing to pair with a connection, whatever that read did.
              <p className="text-sm text-gray-400">No ports configured</p>
            ) : connectionsState === "error" ? (
              <LoadError
                what="this device's connections"
                error={connectionsQuery.error}
                onRetry={() => void connectionsQuery.refetch()}
                retrying={connectionsQuery.isFetching}
              />
            ) : connectionsState === "loading" ? (
              <p className="text-sm text-gray-400">Loading ports...</p>
            ) : (
              <>
                {/* A failed connections refresh keeps the peers it already read. */}
                <LoadErrorNotice
                  what="this device's connections"
                  query={connectionsQuery}
                  className="mb-2"
                />
                <table className="w-full text-sm">
                  <thead>
                    <tr className="text-xs text-gray-500 uppercase">
                      <th className="text-left py-1 pr-4 font-medium">Port</th>
                      <th className="text-left py-1 font-medium">Connected To</th>
                    </tr>
                  </thead>
                  <tbody>
                    {ports.map((port) => {
                      const ends = farEnds.get(port.name);
                      return (
                        <tr key={port.id} className="border-t border-gray-100">
                          <td className="py-1 pr-4 font-mono text-gray-900">{port.name}</td>
                          <td className="py-1 text-gray-600">
                            {ends ? (
                              <CableFarEnds ends={ends} />
                            ) : (
                              <span className="text-gray-400">Not connected</span>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </>
            )}
          </div>
        </div>
      </td>
    </tr>
  );
}

function DeviceRow({ device, isAdmin, onCopy, onClick, selected, onToggle, checkboxProps, showCheckbox, expanded, onToggleExpand }: { device: Device; isAdmin: boolean; onCopy: (device: Device) => void; onClick: () => void; selected: boolean; onToggle: () => void; checkboxProps: CheckboxProps; showCheckbox: boolean; expanded: boolean; onToggleExpand: () => void }) {
  return (
    <tr className="border-b border-gray-100 hover:bg-gray-50 cursor-pointer" onClick={rowClick(onClick)}>
      <td className="w-10 px-2 py-2">
        <button
          type="button"
          onClick={(e) => { e.stopPropagation(); onToggleExpand(); }}
          className="text-gray-400 hover:text-gray-600"
          aria-label={expanded ? "Collapse ports" : "Expand ports"}
          aria-expanded={expanded}
        >
          <ChevronIcon expanded={expanded} />
        </button>
      </td>
      {showCheckbox && (
        <td className="px-4 py-2">
          <input
            type="checkbox"
            checked={selected}
            onChange={onToggle}
            {...checkboxProps}
            onClick={(e) => e.stopPropagation()}
            aria-label={`Select device ${device.name}`}
            className="rounded border-gray-300"
          />
        </td>
      )}
      <td className="px-4 py-2 text-sm font-medium text-gray-900">
        <Link to={`/inventory/${device.id}`} className={ROW_PRIMARY_CONTROL_CLASS}>
          {device.name}
        </Link>
        {device.field_data_withheld === true && (
          // INV-DEV-20: the device page says what this means and how Save repairs it.
          <ValuesWithheldBadge />
        )}
      </td>
      <td className="px-4 py-2 text-sm text-gray-600">
        <span className="inline-flex items-center gap-1.5">
          {device.template_icon ? (
            <img
              src={device.template_icon}
              alt={device.template_name ?? ""}
              className="w-4 h-4 object-contain"
            />
          ) : (
            <span className="inline-block w-4 h-4 bg-gray-200 rounded" />
          )}
          {device.template_name ?? "-"}
        </span>
      </td>
      <td className="px-4 py-2 text-sm">
        <TopoBadge type={device.topology_type} />
      </td>
      <td className="px-4 py-2 text-sm">
        <StatusBadge status={device.status} />
      </td>
      <td className="px-4 py-2 text-sm text-gray-400 font-mono tabular-nums">{device.id.slice(0, 8)}</td>
      {isAdmin && (
        <td className="px-4 py-2">
          <button
            onClick={(e) => { e.stopPropagation(); onCopy(device); }}
            title="Duplicate device"
            className="text-gray-400 hover:text-blue-600 transition-colors"
          >
            <CopyIcon />
          </button>
        </td>
      )}
    </tr>
  );
}

/**
 * Each template's sections by id, read fresh (`GET /templates/{id}`), one read
 * per distinct id, all at once. A read that fails, or answers something that is
 * not of a template's shape (`copySections`), maps to null: the copy then
 * leaves nothing out (INV-LIST-20).
 */
async function readTemplateSections(
  ids: readonly string[],
): Promise<Map<string, SectionDefinition[] | null>> {
  const distinct = [...new Set(ids)];
  const reads = await Promise.allSettled(distinct.map((id) => fetchTemplate(id)));
  return new Map(
    distinct.map((id, i) => {
      const read = reads[i];
      return [id, read.status === "fulfilled" ? copySections(read.value) : null];
    }),
  );
}

// An option's label takes text only, so the template's name, vendor, and
// model, operator text each, go through `isolated`; the option's value stays
// the id (issue #1854).
function templateOptionLabel(t: { name: string; vendor?: string | null; model?: string | null }) {
  const detail = [t.vendor, t.model]
    .filter((part): part is string => typeof part === "string" && part !== "")
    .map(isolated)
    .join(" ");
  return detail ? `${isolated(t.name)} (${detail})` : isolated(t.name);
}

export function InventoryPage() {
  const navigate = useNavigate();
  const createDevice = useCreateDevice();
  const createPort = useCreatePort();
  const bulkDelete = useBulkDeleteDevices();
  const user = useAuthStore((s) => s.user);
  const isAdmin = isAdminRole(user?.role);
  const queryClient = useQueryClient();

  const savedRaw = usePreferencesStore((s) => s.savedFilters.inventory);
  const stored = useMemo(() => parseSavedInventoryFilter(savedRaw), [savedRaw]);
  const storedSearch = stored.search;
  const limit = usePreferencesStore((s) => s.getPageSize("inventory", 50));
  const setSavedFilter = usePreferencesStore((s) => s.setSavedFilter);
  const setPageSize = usePreferencesStore((s) => s.setPageSize);

  const [skip, setSkip] = useState(0);
  const [userSearch, setUserSearch] = useState<string | null>(null);
  const searchInput = userSearch ?? storedSearch;
  // The applied search: the saved value until the user types, then the
  // debounced typed value (issue #982, the #959 shape). The saved value applies
  // at once, never through the debounce, so a saved search that loads after
  // mount is already in effect, and carried by every persisted write, before
  // any other control can be changed.
  const [debouncedUserSearch, setDebouncedUserSearch] = useState<string | null>(null);
  const debouncedSearch = debouncedUserSearch ?? storedSearch;

  // Column filters: null means the user has not touched the control, so the
  // saved value shows; "" is an explicit All. Saved values are validated on read
  // (parseSavedInventoryFilter drops an unknown status or topology; a template id
  // is checked against the template list below), so a stale preference
  // never reaches the API.
  const [userStatus, setUserStatus] = useState<DeviceStatus | "" | null>(null);
  const [userTemplate, setUserTemplate] = useState<string | null>(null);
  const [userTopology, setUserTopology] = useState<TopologyType | "" | null>(null);
  const status = userStatus ?? stored.status;
  const topologyType = userTopology ?? stored.topologyType;
  const rawTemplate = userTemplate ?? stored.templateId;

  // Device templates only: vendor and model are template fields, so filtering by
  // template covers them.
  const templatesQuery = useTemplates("device");
  const { data: templates } = templatesQuery;
  // The id to send and the id to save are two values (issue #2226): only a list
  // that was read can say a saved template is gone. The device query is held
  // while the list loads, so a stale id is never sent and a valid one does not
  // flash an unfiltered page; when the list fails, the devices show unfiltered
  // under the error beside the filter.
  const template = useCheckedFilter(
    rawTemplate,
    templatesQuery,
    { has: (list, id) => list.some((t) => t.id === id), isValid: Array.isArray },
    () => setSkip(0),
  );
  const templateId = template.applied;
  const templatePending = template.pending;

  // The last value of every persisted field. Both the search debounce and the
  // filter handlers write through persistFilters, which names the one stored field
  // the person changed: a save changes no other (issue #2271).
  const latestRef = useRef<InventoryFilterState>({
    search: debouncedSearch,
    status,
    templateId: template.keep,
    topologyType,
  });
  useEffect(() => {
    latestRef.current = { search: debouncedSearch, status, templateId: template.keep, topologyType };
  }, [debouncedSearch, status, template.keep, topologyType]);
  const persistFilters = (
    patch: Partial<InventoryFilterState>,
    changed: keyof InventorySavedFilter,
  ) => {
    latestRef.current = { ...latestRef.current, ...patch };
    setSavedFilter("inventory", serializeInventoryFilter(latestRef.current), [changed]);
  };
  useRestartOnLatePreferences(
    JSON.stringify([limit, debouncedSearch, status, rawTemplate, topologyType]),
    () => setSkip(0),
  );

  const handlePageSizeChange = (size: number) => {
    setPageSize("inventory", size);
    setSkip(0);
  };

  useEffect(() => {
    // Only typing arms the timer, and only when the text differs from what is
    // applied. A loaded saved search never arms it: a stray timer once raced a
    // same-page Next click in e2e (the timer's setSkip(0) reverted a Next click
    // made just after mount; nightly run 33300868733,
    // test_inventory_pagination_next_advances_page), and a timer armed by a
    // late preference load let a filter change persist an empty search
    // (issue #982). While typed text and applied search differ a timer always
    // runs, since the rows are inert until it applies the text (rowsOnScreen):
    // a saved search that loads after a text was typed and erased is such a
    // difference.
    if (userSearch === null || userSearch === debouncedSearch) return;
    const timer = setTimeout(() => {
      setDebouncedUserSearch(userSearch);
      setSkip(0);
      persistFilters({ search: userSearch }, "search");
    }, 300);
    return () => clearTimeout(timer);
    // persistFilters is excluded: it is a new function at every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userSearch, debouncedSearch, setSavedFilter]);

  const activeFilters: DeviceFilters = {};
  if (debouncedSearch) activeFilters.search = debouncedSearch;
  if (status) activeFilters.status = status;
  if (templateId) activeFilters.template_id = templateId;
  if (topologyType) activeFilters.topology_type = topologyType;
  const filtersApplied = Object.keys(activeFilters).length > 0;
  const filters = filtersApplied ? activeFilters : undefined;
  const devicesQuery = usePaginatedDevices(filters, skip, limit, {
    enabled: !templatePending,
  });
  // The rows on screen answer the filters shown, or none can be selected
  // (issues #2226, #2252; rowsOnScreen). While the saved template waits for its list no
  // request goes out, so no row is shown, not even one already fetched. While a
  // request for new filters or another page is out, the rows are the previous
  // view's: they stay, dimmed, and none can be selected for a bulk delete.
  const data = templatePending ? undefined : devicesQuery.data;
  // A bulk delete reads the list again without waiting for that read (issue
  // #1799), so after one that deleted a device Delete Selected is held until
  // that read lands or fails, also across leaving the page and coming back
  // (useReadAfterAction): a device the server already took is never sent
  // again from the old list.
  const listRead = useReadAfterAction(devicesQuery, DEVICE_LISTS_KEY);

  const changeStatus = (value: string) => {
    const next = DEVICE_STATUSES.find((v) => v === value) ?? "";
    setUserStatus(next);
    setSkip(0);
    persistFilters({ status: next }, "status");
  };
  const changeTemplate = (value: string) => {
    setUserTemplate(value);
    setSkip(0);
    persistFilters({ templateId: value }, "template_id");
  };
  const changeTopology = (value: string) => {
    const next = TOPOLOGY_TYPES.find((v) => v === value) ?? "";
    setUserTopology(next);
    setSkip(0);
    persistFilters({ topologyType: next }, "topology_type");
  };
  const clearFilters = () => {
    setUserSearch("");
    setDebouncedUserSearch("");
    setUserStatus("");
    setUserTemplate("");
    setUserTopology("");
    setSkip(0);
    // Every field is the person's choice, also over preferences not read yet.
    latestRef.current = { search: "", status: "", templateId: "", topologyType: "" };
    setSavedFilter("inventory", serializeInventoryFilter(latestRef.current), "all");
  };
  const showClear = filtersApplied || searchInput !== "" || template.keep !== "";
  const listLoading = devicesQuery.isLoading || templatePending;
  const devices = data?.items;
  const total = data?.total ?? 0;
  // Only rows are dimmed: an empty previous view shows the loading sentence.
  const rows = rowsOnScreen(devicesQuery, devices, { shown: searchInput, applied: debouncedSearch });

  // The bulk selection is tagged with the view it was made in (page, page
  // size, search as typed and as applied, and filters) and dropped under any
  // other view, so the first keystroke of a new search drops it; under
  // its own view it holds only the rows the list shows, so a row a bulk delete
  // took leaves it when the list is read again, while a refused row or one with
  // no usable answer stays selected (the Topologies and Reservations pages'
  // rule, issue #1782).
  const viewKey = [skip, limit, searchInput, debouncedSearch, status, templateId, topologyType].join("|");
  const [selection, setSelection] = useState<{ key: string; ids: ReadonlySet<string> }>({
    key: viewKey,
    ids: NO_SELECTION,
  });
  if (selection.key !== viewKey) setSelection({ key: viewKey, ids: NO_SELECTION });
  const selected: ReadonlySet<string> = new Set(
    rows.actionable
      .filter((d) => selection.key === viewKey && selection.ids.has(d.id))
      .map((d) => d.id),
  );
  const setSelected = (ids: ReadonlySet<string>) => setSelection({ key: viewKey, ids });
  const [expandedIds, setExpandedIds] = useState<Set<string>>(new Set());
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);

  const prevDeviceIdsRef = useRef<string>("");
  const deviceIds = devices?.map((d) => d.id).join(",") ?? "";
  if (deviceIds !== prevDeviceIdsRef.current) {
    prevDeviceIdsRef.current = deviceIds;
    // Expanded rows are pruned, not cleared: a row still on the page keeps its
    // panel open (the debounced search refetch lands while a user may already
    // have expanded a row), only ids that left the list are dropped. The set
    // is replaced only when something was actually dropped, so this render-time
    // update cannot loop.
    if (expandedIds.size > 0) {
      const listed = new Set(devices?.map((d) => d.id));
      const kept = new Set([...expandedIds].filter((id) => listed.has(id)));
      if (kept.size !== expandedIds.size) setExpandedIds(kept);
    }
  }

  // Outdated rows ignore their checkboxes, which are aria-disabled rather than
  // disabled so that one with the focus keeps it.
  const toggleOne = (id: string) =>
    rows.whenCurrent(() => {
      const next = new Set(selected);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      setSelected(next);
    });

  const toggleAll = () =>
    rows.whenCurrent(() => {
      if (!devices) return;
      const allSelected = devices.every((d) => selected.has(d.id));
      if (allSelected) {
        setSelected(NO_SELECTION);
      } else {
        setSelected(new Set(devices.map((d) => d.id)));
      }
    });

  const toggleExpand = (id: string) => {
    setExpandedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  // A Delete Selected whose requests are out ignores a repeat, so a fast
  // second confirm never sends the same deletes again (issue #1782).
  const bulkDeletingRef = useRef(false);
  const handleBulkDelete = async () => {
    // A closed dialog's Confirm is still in the page: it sends nothing.
    if (!showDeleteConfirm) return;
    setShowDeleteConfirm(false);
    if (bulkDeletingRef.current) return;
    bulkDeletingRef.current = true;
    const ids = Array.from(selected);
    let results: PromiseSettledResult<unknown>[];
    try {
      results = await bulkDelete.mutateAsync(ids);
    } catch {
      results = [];
    } finally {
      bulkDeletingRef.current = false;
    }
    // Per row, by the device delete route's rule: a refusal (a 4xx, the
    // fail-closed 503) deleted nothing; any other failure may have deleted
    // the device (issue #1782). A deleted row leaves the selection; a refused
    // row and one with no usable answer stay selected.
    const outcome = applySettled(selected, ids, results, () => null);
    if (outcome.succeeded > 0) listRead.succeeded();
    // Issue #940: a device that cabling still names is refused with device_cabled;
    // say so, since "failed 2" gives the admin nothing to act on.
    const cabled = results.filter(
      (r) => r.status === "rejected" && deviceCabledCount(r.reason) !== null,
    ).length;
    const refusedNote = cabled > 0 ? `${cabled} still cabled: remove their cables first` : undefined;
    toastBulkOutcome(summarizeBulk(outcome, "Deleted", (n) => `${n} device(s)`, refusedNote), outcome);
    setSelected(outcome.remaining);
  };

  // Duplicate (INV-LIST-16, INV-LIST-20). Everything the copy needs is read
  // before anything is written: the source's ports, then the device's
  // template and each port's template, read fresh by id since a create is
  // judged against the template as it is now. Each copy leaves out the keys
  // its template does not define, which a create refuses (INV-FIELD-1); a
  // template that cannot be read leaves out nothing, so inventory judges the
  // values as stored and a refusal is reported with its reason. A failure
  // before the device create writes nothing and says so; a failure while a
  // port is copied counts as that port's failure.
  const handleCopy = async (device: Device) => {
    let ports: Port[];
    try {
      ports = portsForCopy(await fetchPorts(device.id));
    } catch (err) {
      toast.error(`Could not read the device's ports, so nothing was copied. ${loadFailureDetail(err)}`);
      return;
    }
    let sections: Map<string, SectionDefinition[] | null>;
    let deviceCopy: ReturnType<typeof fieldDataForCopy>;
    try {
      sections = await readTemplateSections([
        device.template_id,
        ...ports.map((port) => port.template_id),
      ]);
      deviceCopy = fieldDataForCopy(device.field_data, sections.get(device.template_id) ?? null);
    } catch (err) {
      toast.error(`Could not read the device's values, so nothing was copied. ${loadFailureDetail(err)}`);
      return;
    }

    let newDevice: Device;
    try {
      newDevice = await createDevice.mutateAsync({
        name: copyName(device.name),
        template_id: device.template_id,
        topology_type: device.topology_type,
        field_data: deviceCopy.fieldData,
      });
    } catch (err) {
      toastWriteFailure(err, COPY_ANSWER_LOST_TEXT, "Failed to duplicate device");
      return;
    }

    const dropped: DroppedKeys[] =
      deviceCopy.dropped.length > 0 ? [{ port: null, keys: deviceCopy.dropped }] : [];
    const failures: PortCopyFailure[] = [];
    for (const port of ports) {
      try {
        const portCopy = fieldDataForCopy(port.field_data, sections.get(port.template_id) ?? null);
        await createPort.mutateAsync({
          deviceId: newDevice.id,
          data: {
            name: port.name,
            template_id: port.template_id,
            field_data: portCopy.fieldData,
          },
        });
        if (portCopy.dropped.length > 0) {
          dropped.push({ port: port.name, keys: portCopy.dropped });
        }
      } catch (err) {
        failures.push({ name: port.name, reason: loadFailureDetail(err) });
      }
    }

    // Port names, keys, and the server's reasons, which may hold keys, are
    // isolated in the text (CONVENTIONS, Toasts). A source device or port answered
    // with field_data_withheld true was copied from the answered field_data, which
    // lacks the withheld keys (INV-DEV-19, INV-PORT-12), and the toast says so.
    const sourceWithheld =
      device.field_data_withheld === true || ports.some((port) => port.field_data_withheld === true);
    const text = copyOutcomeText({ portCount: ports.length, failures, dropped, sourceWithheld });
    if (failures.length > 0) toastErrorUntilDismissed(text, { className: BREAK_ANYWHERE_CLASS });
    else if (dropped.length > 0 || sourceWithheld) {
      toastSuccessUntilDismissed(text, { className: BREAK_ANYWHERE_CLASS });
    } else toast.success(text);
  };

  return (
    <div className="h-full overflow-y-auto">
      <div className="px-6 xl:px-12 2xl:px-16 py-6 space-y-6">
        <section>
          <div className="flex items-center justify-between mb-3">
            <h2 className="text-lg font-semibold text-gray-900">
              All Devices
              {data && (
                <span className="ml-2 text-sm text-gray-400 font-normal">({total})</span>
              )}
            </h2>
            {isAdmin && (
              <BulkImportExport
                resourceLabel="devices"
                onExport={exportDevices}
                onImport={importDevices}
                onImported={() => queryClient.invalidateQueries({ queryKey: ["devices"] })}
              />
            )}
          </div>
          <ListFilterLayout
            panel={
              <ListFilterPanel
                searchLabel="Search devices"
                searchPlaceholder="Search devices by name..."
                searchValue={searchInput}
                onSearchChange={setUserSearch}
                showClear={showClear}
                onClear={clearFilters}
              >
                <FilterSelect label="Status" value={status} onChange={changeStatus}>
                  <option value="">All</option>
                  {DEVICE_STATUSES.map((v) => (
                    <option key={v} value={v}>
                      {v}
                    </option>
                  ))}
                </FilterSelect>
                <FilterSelect label="Template" value={template.keep} onChange={changeTemplate}>
                  <option value="">All</option>
                  {/* A saved template the list cannot name yet. Showing All in
                      its place would leave no way to choose All. */}
                  {template.keep !== templateId && (
                    <option value={template.keep}>
                      {templateLabel(template.keep, { data: templates, isError: template.listFailed }, isAdmin).text}
                    </option>
                  )}
                  {templates?.map((t) => (
                    <option key={t.id} value={t.id}>
                      {templateOptionLabel(t)}
                    </option>
                  ))}
                </FilterSelect>
                <FilterListError
                  label="Template"
                  what="templates"
                  filter={template}
                  list={templatesQuery}
                />
                <FilterSelect label="Topology" value={topologyType} onChange={changeTopology}>
                  <option value="">All</option>
                  {TOPOLOGY_TYPES.map((v) => (
                    <option key={v} value={v}>
                      {v}
                    </option>
                  ))}
                </FilterSelect>
              </ListFilterPanel>
            }
          >
            {isAdmin && selected.size > 0 && (
              <div className="flex items-center gap-3 mb-3 px-1">
                <span className="text-sm text-gray-700 font-medium">{selected.size} selected</span>
                <button
                  {...listRead.hold(() => setShowDeleteConfirm(true))}
                  disabled={bulkDelete.isPending}
                  className={`px-3 py-1.5 text-sm font-medium text-white bg-red-600 hover:bg-red-700 rounded-lg transition-colors disabled:opacity-50 ${HELD_CONTROL_CLASS}`}
                >
                  Delete Selected
                </button>
                <button
                  onClick={() => setSelected(NO_SELECTION)}
                  className="px-3 py-1.5 text-sm font-medium text-gray-700 bg-gray-100 hover:bg-gray-200 rounded-lg transition-colors"
                >
                  Clear
                </button>
              </div>
            )}
            <div className="bg-white rounded-lg border border-gray-200 overflow-hidden">
              <LoadErrorNotice what="devices" query={devicesQuery} className="m-4" />
              <div role="status" aria-live="polite">
                {listLoading && <SkeletonRows rows={5} />}
                {rows.dimmed && <span className="sr-only">Loading devices...</span>}
              </div>
              {!templatePending && loadState(devicesQuery) === "error" && (
                <LoadError
                  what="devices"
                  error={devicesQuery.error}
                  onRetry={() => void devicesQuery.refetch()}
                  retrying={devicesQuery.isFetching}
                  className="m-4"
                />
              )}
              {!listLoading && devices && (
                <div {...rows.boxProps}>
                {/* Vertical scroll lives on the outer page wrapper (h-full overflow-y-auto);
                    sticky header cells resolve against that scroll parent. */}
                <table className="w-full min-w-[800px]">
                  <thead>
                    <tr>
                      <th className="sticky top-0 z-10 bg-gray-50 border-b border-gray-200 w-10 px-2 py-2" />
                      {isAdmin && (
                        <th className="sticky top-0 z-10 bg-gray-50 border-b border-gray-200 px-4 py-2">
                          <SelectAllCheckbox
                            checked={devices.length > 0 && devices.every((d) => selected.has(d.id))}
                            indeterminate={selected.size > 0 && !devices.every((d) => selected.has(d.id))}
                            checkboxProps={rows.checkboxProps}
                            onChange={toggleAll}
                          />
                        </th>
                      )}
                      <th className="sticky top-0 z-10 bg-gray-50 border-b border-gray-200 px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase tracking-wide">Name</th>
                      <th className="sticky top-0 z-10 bg-gray-50 border-b border-gray-200 px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase tracking-wide">Template</th>
                      <th className="sticky top-0 z-10 bg-gray-50 border-b border-gray-200 px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase tracking-wide">Topology</th>
                      <th className="sticky top-0 z-10 bg-gray-50 border-b border-gray-200 px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase tracking-wide">Status</th>
                      <th className="sticky top-0 z-10 bg-gray-50 border-b border-gray-200 px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase tracking-wide">ID</th>
                      {isAdmin && (
                        <th className="sticky top-0 z-10 bg-gray-50 border-b border-gray-200 px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase tracking-wide">Actions</th>
                      )}
                    </tr>
                  </thead>
                  <tbody>
                    {devices.length === 0 ? (
                      <EmptyRow colSpan={isAdmin ? 8 : 6}>
                        {/* Issue #1334: the message must be true for this
                            viewer. An empty placeholder is the previous
                            filters' answer while the new one loads, so it
                            says nothing about the current filters yet. */}
                        {rows.loading ? (
                          <span role="status" aria-live="polite">
                            Loading devices...
                          </span>
                        ) : total > 0 ? (
                          // A page past the end (the last rows were deleted):
                          // devices exist, this page just holds none of them.
                          <span>
                            {NO_DEVICES_ON_PAGE_TEXT}{" "}
                            <button
                              type="button"
                              onClick={() => setSkip(0)}
                              className="text-blue-600 hover:underline"
                            >
                              Go to the first page
                            </button>
                          </span>
                        ) : filtersApplied ? (
                          <span>
                            {NO_FILTER_MATCH_TEXT}{" "}
                            <button
                              type="button"
                              onClick={clearFilters}
                              className="text-blue-600 hover:underline"
                            >
                              Clear filters
                            </button>
                          </span>
                        ) : (
                          <span data-testid="inventory-no-devices">
                            <NoDevicesMessage isAdmin={isAdmin} scope="all" />
                          </span>
                        )}
                      </EmptyRow>
                    ) : (
                      devices.map((device) => {
                        const expanded = expandedIds.has(device.id);
                        return (
                          <Fragment key={device.id}>
                            <DeviceRow device={device} isAdmin={isAdmin} onCopy={handleCopy} onClick={() => navigate(`/inventory/${device.id}`)} selected={selected.has(device.id)} onToggle={() => toggleOne(device.id)} checkboxProps={rows.checkboxProps} showCheckbox={isAdmin} expanded={expanded} onToggleExpand={() => toggleExpand(device.id)} />
                            {expanded && (
                              <ExpandedPortsRow
                                device={device}
                                colSpan={isAdmin ? 8 : 6}
                              />
                            )}
                          </Fragment>
                        );
                      })
                    )}
                  </tbody>
                </table>
                </div>
              )}
              <Pagination
                total={total}
                skip={skip}
                limit={limit}
                onPageChange={setSkip}
                pageSizeOptions={PAGE_SIZE_OPTIONS}
                onPageSizeChange={handlePageSizeChange}
              />
            </div>
          </ListFilterLayout>
        </section>
      </div>
      <ConfirmDialog
        open={showDeleteConfirm}
        title="Delete devices"
        description={`Are you sure you want to delete ${selected.size} device(s)? This action cannot be undone.`}
        confirmLabel="Delete"
        destructive
        onConfirm={handleBulkDelete}
        onCancel={() => setShowDeleteConfirm(false)}
      />
    </div>
  );
}
