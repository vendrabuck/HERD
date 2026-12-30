import { useState } from "react";
import toast from "react-hot-toast";
import {
  usePaginatedConnections,
  useCreateConnection,
  useCreateConnectionsBulk,
  useDeleteConnection,
} from "@/api/connections";
import { useAllDeviceNames, useDeviceSearch } from "@/api/inventory";
import { pairRefusal } from "@/components/topology-editor/wiring/portRule";
import { usePorts } from "@/api/ports";
import { Modal } from "@/components/ui/Modal";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { Pagination } from "@/components/ui/Pagination";
import { MultiConnectDialog } from "@/components/admin/connections/MultiConnectDialog";
import { SharingDialog } from "@/components/admin/connections/SharingDialog";
import { ShareableChainsPanel } from "@/components/admin/connections/ShareableChainsPanel";
import { DeviceSearchResults } from "@/components/devices/DeviceSearchResults";
import { cn } from "@/lib/cn";
import type { ConnectionCreate, ConnectionSharing } from "@/types/connection.types";
import {
  createConnectionErrorText,
  deleteConnectionRefusalText,
  sharingActionLabel,
} from "@/lib/connectionSharing";
import { toastRemovalFailure } from "@/lib/removalOutcome";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { NameOrWords } from "@/components/ui/NameOrWords";
import { listedDeviceLabel } from "@/lib/nameLabels";
import { loadState, noEntries, noItems } from "@/lib/loadState";
import { HELD_CONTROL_CLASS, useReadAfterAction } from "@/hooks/useReadAfterAction";

// The multi-connection dialog is the default create surface; the original
// single-pair modal survives behind this toggle, the same way the topology
// editor keeps QuickConnectPopover alongside its wiring dialog.
type CreateMode = "multi" | "single";

const DELETE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the connection may have been deleted. Check the list before trying again.";

export function ConnectionsPage() {
  const [skip, setSkip] = useState(0);
  const limit = 50;
  const [filterDeviceSearch, setFilterDeviceSearch] = useState("");
  const [filterDeviceId, setFilterDeviceId] = useState<string | undefined>(undefined);

  const connectionsQuery = usePaginatedConnections(skip, limit, filterDeviceId);
  // A removal reads the list again without waiting for that read (issue
  // #1799), so the rows' actions are held until it lands or fails, also
  // across leaving the page and coming back (useReadAfterAction): a row the
  // server already took is never acted on again from the old list.
  const listRead = useReadAfterAction(connectionsQuery, ["connections"]);
  const { data } = connectionsQuery;
  const state = loadState(connectionsQuery, noItems);
  const connections = data?.items ?? [];
  const total = data?.total ?? 0;

  // Fetch all device names for resolution in the table
  const deviceNamesQuery = useAllDeviceNames();

  // Filter device search results
  const [filterSearchInput, setFilterSearchInput] = useState("");
  const { active: filterSearchActive, query: filterDevices } = useDeviceSearch(filterSearchInput, 1);

  const createConnection = useCreateConnection();
  const createConnectionsBulk = useCreateConnectionsBulk();
  const deleteConnection = useDeleteConnection();

  // Create modal state
  const [createMode, setCreateMode] = useState<CreateMode>("multi");
  const [showCreate, setShowCreate] = useState(false);
  const [showMulti, setShowMulti] = useState(false);
  const [deleteId, setDeleteId] = useState<string | null>(null);
  // ADR 0019 BB-SHARE-3: the chain whose sharing the admin is changing, and
  // whether the page lists its switch-to-switch chains.
  const [sharingChange, setSharingChange] = useState<{ id: string; target: ConnectionSharing } | null>(null);
  const [showChains, setShowChains] = useState(false);

  // Create form state
  const [deviceASearch, setDeviceASearch] = useState("");
  const [deviceAId, setDeviceAId] = useState("");
  const [deviceAName, setDeviceAName] = useState("");
  const [portA, setPortA] = useState("");
  const [deviceBSearch, setDeviceBSearch] = useState("");
  const [deviceBId, setDeviceBId] = useState("");
  const [deviceBName, setDeviceBName] = useState("");
  const [portB, setPortB] = useState("");
  const [connectionType, setConnectionType] = useState("ethernet");
  const [notes, setNotes] = useState("");

  // Device search for create modal
  const { active: deviceASearchActive, query: deviceAResults } = useDeviceSearch(deviceASearch);
  const { active: deviceBSearchActive, query: deviceBResults } = useDeviceSearch(deviceBSearch);

  // Port fetching for selected devices
  const portsAQuery = usePorts(deviceAId || undefined);
  const portsBQuery = usePorts(deviceBId || undefined);
  const portsStateA = loadState(portsAQuery, noEntries);
  const portsStateB = loadState(portsBQuery, noEntries);
  const portsA = portsStateA === "loaded" ? (portsAQuery.data ?? []) : [];
  const portsB = portsStateB === "loaded" ? (portsBQuery.data ?? []) : [];

  const handleCreate = async () => {
    if (!deviceAId) {
      toast.error("Device A is required");
      return;
    }
    if (!portA) {
      toast.error("Port A is required");
      return;
    }
    if (!deviceBId) {
      toast.error("Device B is required");
      return;
    }
    if (!portB) {
      toast.error("Port B is required");
      return;
    }
    const refusal = pairRefusal({ source: deviceAId, target: deviceBId }, portA, portB);
    if (refusal) {
      toast.error(refusal);
      return;
    }
    const body: ConnectionCreate = {
      device_a_id: deviceAId,
      port_a: portA,
      device_b_id: deviceBId,
      port_b: portB,
      connection_type: connectionType.trim() || "ethernet",
      notes: notes.trim() || undefined,
    };
    try {
      await createConnection.mutateAsync(body);
      toast.success("Connection created");
      closeCreateModal();
    } catch (err: unknown) {
      toast.error(createConnectionErrorText(err));
    }
  };

  const openCreate = () => {
    if (createMode === "multi") setShowMulti(true);
    else setShowCreate(true);
  };

  // Fires only when every row of the batch was created; a partially rejected
  // batch keeps the dialog open with its failures flagged, so this must never
  // be reached for one.
  const handleBulkSuccess = (created: number) => {
    toast.success(created === 1 ? "Created 1 connection" : `Created ${created} connections`);
    setShowMulti(false);
  };

  const handleDelete = async () => {
    if (!deleteId) return;
    try {
      await deleteConnection.mutateAsync(deleteId);
      listRead.succeeded();
      toast.success("Connection deleted");
    } catch (err: unknown) {
      toastRemovalFailure(err, DELETE_ANSWER_LOST_TEXT, deleteConnectionRefusalText);
    }
    setDeleteId(null);
  };

  const closeCreateModal = () => {
    setShowCreate(false);
    setDeviceASearch("");
    setDeviceAId("");
    setDeviceAName("");
    setPortA("");
    setDeviceBSearch("");
    setDeviceBId("");
    setDeviceBName("");
    setPortB("");
    setConnectionType("ethernet");
    setNotes("");
  };

  const selectDeviceA = (id: string, name: string) => {
    setDeviceAId(id);
    setDeviceAName(name);
    setDeviceASearch("");
    setPortA("");
  };

  const selectDeviceB = (id: string, name: string) => {
    setDeviceBId(id);
    setDeviceBName(name);
    setDeviceBSearch("");
    setPortB("");
  };

  const handleFilterDevice = (id: string, name: string) => {
    setFilterDeviceId(id);
    setFilterDeviceSearch(name);
    setFilterSearchInput("");
    setSkip(0);
  };

  const clearFilter = () => {
    setFilterDeviceId(undefined);
    setFilterDeviceSearch("");
    setFilterSearchInput("");
    setSkip(0);
  };

  const deviceLabel = (id: string) => listedDeviceLabel(id, deviceNamesQuery);
  const deviceName = (id: string) => deviceLabel(id).text;

  return (
    <div className="h-full overflow-y-auto">
      <div className="px-6 xl:px-12 2xl:px-16 py-8">
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-lg font-semibold text-gray-900">Connections</h2>
          <div className="flex items-center gap-3">
            <div className="flex gap-1" role="group" aria-label="Create mode">
              {(["multi", "single"] as CreateMode[]).map((mode) => (
                <button
                  key={mode}
                  type="button"
                  onClick={() => setCreateMode(mode)}
                  aria-pressed={createMode === mode}
                  title={
                    mode === "multi"
                      ? "Stage many cables between two devices and register them in one batch"
                      : "Register a single cable, one pair of ports at a time"
                  }
                  className={cn(
                    "px-3 py-1.5 text-sm font-medium rounded transition-colors",
                    createMode === mode
                      ? "bg-gray-900 text-white"
                      : "bg-gray-100 text-gray-700 hover:bg-gray-200",
                  )}
                >
                  {mode === "multi" ? "Multi" : "Single"}
                </button>
              ))}
            </div>
            <button
              onClick={openCreate}
              className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 transition-colors"
            >
              Create Connection
            </button>
          </div>
        </div>

        {/* Device filter */}
        <div className="mb-4 relative">
          <div className="flex items-center gap-2">
            <input
              type="text"
              placeholder="Filter by device name..."
              value={filterDeviceId ? filterDeviceSearch : filterSearchInput}
              onChange={(e) => {
                if (filterDeviceId) {
                  clearFilter();
                }
                setFilterSearchInput(e.target.value);
              }}
              className="w-full max-w-sm px-3 py-2 text-sm border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-blue-500"
            />
            {filterDeviceId && (
              <button
                onClick={clearFilter}
                className="px-3 py-2 text-sm text-gray-600 hover:text-gray-900 bg-gray-100 rounded-lg hover:bg-gray-200 transition-colors"
              >
                Clear
              </button>
            )}
            <button
              type="button"
              onClick={() => setShowChains((v) => !v)}
              aria-pressed={showChains}
              title="Check which connections on this page lie on a chain between two Layer 2 switches that can be shared"
              className={cn(
                "ml-auto px-3 py-2 text-sm font-medium rounded-lg transition-colors whitespace-nowrap",
                showChains ? "bg-gray-900 text-white" : "bg-gray-100 text-gray-700 hover:bg-gray-200",
              )}
            >
              Shareable chains
            </button>
          </div>
          {filterSearchActive && !filterDeviceId && (
            <DeviceSearchResults
              query={filterDevices}
              onPick={(d) => handleFilterDevice(d.id, d.name)}
              className="z-10 max-w-sm max-h-48"
              itemClassName="px-3 py-2 text-sm"
            />
          )}
        </div>

        {showChains && state === "loaded" && (
          <ShareableChainsPanel
            connections={connections}
            nameOf={deviceName}
            onOpen={(id, target) => setSharingChange({ id, target })}
          />
        )}

        <div className="bg-white rounded-lg border border-gray-200 overflow-hidden">
          <LoadErrorNotice what="connections" query={connectionsQuery} isEmpty={noItems} className="m-4" />
          {state === "loading" ? (
            <p className="text-sm text-gray-500 px-4 py-4">Loading connections...</p>
          ) : state === "error" ? (
            <LoadError
              what="connections"
              error={connectionsQuery.error}
              onRetry={() => void connectionsQuery.refetch()}
              retrying={connectionsQuery.isFetching}
              className="m-4"
            />
          ) : state === "empty" ? (
            <p className="text-sm text-gray-500 px-4 py-4">No connections found</p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[800px] text-sm text-left">
                <thead className="bg-gray-50 text-gray-600 uppercase text-xs">
                  <tr>
                    <th className="px-4 py-3">Side A</th>
                    <th className="px-4 py-3">Side B</th>
                    <th className="px-4 py-3">Type</th>
                    <th className="px-4 py-3">Sharing</th>
                    <th className="px-4 py-3">Notes</th>
                    <th className="px-4 py-3">Created By</th>
                    <th className="px-4 py-3">Date</th>
                    <th className="px-4 py-3">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-100">
                  {connections.map((conn) => (
                    <tr key={conn.id} className="hover:bg-gray-50">
                      <td className="px-4 py-3">
                        <div className="font-medium text-gray-900">
                          <NameOrWords
                            label={deviceLabel(conn.device_a_id)}
                            kind="Device"
                            id={conn.device_a_id}
                          />
                        </div>
                        <div className="text-gray-600 font-mono text-xs">{conn.port_a}</div>
                      </td>
                      <td className="px-4 py-3">
                        <div className="font-medium text-gray-900">
                          <NameOrWords
                            label={deviceLabel(conn.device_b_id)}
                            kind="Device"
                            id={conn.device_b_id}
                          />
                        </div>
                        <div className="text-gray-600 font-mono text-xs">{conn.port_b}</div>
                      </td>
                      <td className="px-4 py-3 text-gray-600">{conn.connection_type}</td>
                      <td className="px-4 py-3">
                        {conn.sharing === "shared" ? (
                          <span className="inline-flex px-2 py-0.5 text-xs font-medium rounded bg-gray-100 text-gray-700">
                            Shared
                          </span>
                        ) : (
                          <span className="text-gray-500">Exclusive</span>
                        )}
                      </td>
                      <td className="px-4 py-3 text-gray-500 truncate max-w-[200px]">
                        {conn.notes || "-"}
                      </td>
                      <td className="px-4 py-3 text-gray-600">{conn.created_by}</td>
                      <td className="px-4 py-3 text-gray-500">
                        {new Date(conn.created_at).toLocaleDateString()}
                      </td>
                      <td className="px-4 py-3 whitespace-nowrap">
                        <button
                          {...listRead.hold(() =>
                            setSharingChange({
                              id: conn.id,
                              target: conn.sharing === "shared" ? "exclusive" : "shared",
                            }),
                          )}
                          className={`text-xs text-blue-600 hover:text-blue-800 mr-3 ${HELD_CONTROL_CLASS}`}
                        >
                          {sharingActionLabel(conn.sharing)}
                        </button>
                        <button
                          {...listRead.hold(() => setDeleteId(conn.id))}
                          className={`text-xs text-red-600 hover:text-red-800 ${HELD_CONTROL_CLASS}`}
                        >
                          Delete
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <Pagination total={total} skip={skip} limit={limit} onPageChange={setSkip} />
        </div>
      </div>

      {/* Mounted only while open: each open starts from a fresh DOM, and the
          closed form's controls (its two "Search devices..." inputs and its
          Cancel button) are never in the document for a first-match locator
          to land on instead of the open multi dialog's. */}
      {showCreate && (
      <Modal
        open
        onClose={closeCreateModal}
        title="Create Connection"
        className="max-w-lg"
      >
        <div className="space-y-4">
          {/* Device A */}
          <div>
            <label className="block text-sm font-medium text-gray-700 mb-1">Device A</label>
            {deviceAId ? (
              <div className="flex items-center gap-2">
                <span className="text-sm text-gray-900">{deviceAName}</span>
                <button
                  type="button"
                  onClick={() => { setDeviceAId(""); setDeviceAName(""); setPortA(""); }}
                  className="text-xs text-gray-500 hover:text-gray-700"
                >
                  Change
                </button>
              </div>
            ) : (
              <div className="relative">
                <input
                  type="text"
                  placeholder="Search devices..."
                  value={deviceASearch}
                  onChange={(e) => setDeviceASearch(e.target.value)}
                  className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
                />
                {deviceASearchActive && (
                  <DeviceSearchResults
                    query={deviceAResults}
                    onPick={(d) => selectDeviceA(d.id, d.name)}
                    className="z-10 max-h-40"
                    itemClassName="px-3 py-2 text-sm"
                  />
                )}
              </div>
            )}
          </div>

          {/* Port A */}
          <div>
            <label htmlFor="conn-port-a" className="block text-sm font-medium text-gray-700 mb-1">Port A</label>
            <select
              id="conn-port-a"
              value={portA}
              onChange={(e) => setPortA(e.target.value)}
              disabled={!deviceAId}
              className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100 disabled:text-gray-400"
            >
              <option value="">{deviceAId ? "Select port" : "Select device first"}</option>
              {portsA.map((p) => (
                <option key={p.id} value={p.name}>{p.name}</option>
              ))}
            </select>
            {deviceAId && portsStateA === "error" && (
              <LoadError
                what="this device's ports"
                error={portsAQuery.error}
                onRetry={() => void portsAQuery.refetch()}
                retrying={portsAQuery.isFetching}
                className="mt-2"
              />
            )}
            {deviceAId && portsStateA === "empty" && (
              <p className="text-xs text-gray-400 mt-1">No ports configured on this device</p>
            )}
          </div>

          {/* Device B */}
          <div>
            <label className="block text-sm font-medium text-gray-700 mb-1">Device B</label>
            {deviceBId ? (
              <div className="flex items-center gap-2">
                <span className="text-sm text-gray-900">{deviceBName}</span>
                <button
                  type="button"
                  onClick={() => { setDeviceBId(""); setDeviceBName(""); setPortB(""); }}
                  className="text-xs text-gray-500 hover:text-gray-700"
                >
                  Change
                </button>
              </div>
            ) : (
              <div className="relative">
                <input
                  type="text"
                  placeholder="Search devices..."
                  value={deviceBSearch}
                  onChange={(e) => setDeviceBSearch(e.target.value)}
                  className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
                />
                {deviceBSearchActive && (
                  <DeviceSearchResults
                    query={deviceBResults}
                    onPick={(d) => selectDeviceB(d.id, d.name)}
                    className="z-10 max-h-40"
                    itemClassName="px-3 py-2 text-sm"
                  />
                )}
              </div>
            )}
          </div>

          {/* Port B */}
          <div>
            <label htmlFor="conn-port-b" className="block text-sm font-medium text-gray-700 mb-1">Port B</label>
            <select
              id="conn-port-b"
              value={portB}
              onChange={(e) => setPortB(e.target.value)}
              disabled={!deviceBId}
              className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100 disabled:text-gray-400"
            >
              <option value="">{deviceBId ? "Select port" : "Select device first"}</option>
              {portsB.map((p) => (
                <option key={p.id} value={p.name}>{p.name}</option>
              ))}
            </select>
            {deviceBId && portsStateB === "error" && (
              <LoadError
                what="this device's ports"
                error={portsBQuery.error}
                onRetry={() => void portsBQuery.refetch()}
                retrying={portsBQuery.isFetching}
                className="mt-2"
              />
            )}
            {deviceBId && portsStateB === "empty" && (
              <p className="text-xs text-gray-400 mt-1">No ports configured on this device</p>
            )}
          </div>

          {/* Connection Type */}
          <div>
            <label htmlFor="conn-type" className="block text-sm font-medium text-gray-700 mb-1">Connection Type</label>
            <input
              id="conn-type"
              type="text"
              value={connectionType}
              onChange={(e) => setConnectionType(e.target.value)}
              className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
          </div>

          {/* Notes */}
          <div>
            <label htmlFor="conn-notes" className="block text-sm font-medium text-gray-700 mb-1">Notes</label>
            <textarea
              id="conn-notes"
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              rows={2}
              className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
          </div>

          <div className="flex justify-end gap-2 pt-2">
            <button
              type="button"
              onClick={closeCreateModal}
              className="px-4 py-2 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 transition-colors"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={handleCreate}
              disabled={createConnection.isPending}
              className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 disabled:opacity-50 transition-colors"
            >
              {createConnection.isPending ? "Creating..." : "Create"}
            </button>
          </div>
        </div>
      </Modal>
      )}

      {/* Mounted only while open so its device/port queries never run in the
          background behind the single-pair modal. */}
      {showMulti && (
        <MultiConnectDialog
          open
          onSubmit={(items) => createConnectionsBulk.mutateAsync(items)}
          onSuccess={handleBulkSuccess}
          onCancel={() => setShowMulti(false)}
        />
      )}

      {sharingChange && (
        <SharingDialog
          connectionId={sharingChange.id}
          target={sharingChange.target}
          nameOf={deviceName}
          onClose={() => setSharingChange(null)}
        />
      )}

      <ConfirmDialog
        open={deleteId !== null}
        title="Delete Connection"
        description="Are you sure you want to delete this connection? This cannot be undone."
        confirmLabel="Delete"
        destructive
        onConfirm={handleDelete}
        onCancel={() => setDeleteId(null)}
      />
    </div>
  );
}
