import { useState } from "react";
import toast from "react-hot-toast";
import { useCreateConnection, useReadDeviceConnections } from "@/api/connections";
import { useDeviceSearch } from "@/api/inventory";
import { usePorts } from "@/api/ports";
import { DeviceSearchResults } from "@/components/devices/DeviceSearchResults";
import { pairRefusal } from "@/components/topology-editor/wiring/portRule";
import { LoadError } from "@/components/ui/LoadError";
import { Modal } from "@/components/ui/Modal";
import { useOneSend } from "@/hooks/useOneSend";
import { createAnswerLostText, createConnectionErrorText } from "@/lib/connectionSharing";
import { loadState, noEntries } from "@/lib/loadState";
import { REFUSES_WITH_4XX_OR_503, toastWriteFailure } from "@/lib/removalOutcome";
import type { Connection, ConnectionCreate } from "@/types/connection.types";
import { existingPairKeys, pairKey, type CableEnds } from "./bulkStaging";
import { CablesUnreadNotice } from "./CablesUnreadNotice";
import { useCablesReadAgain } from "./useCablesReadAgain";

/** The form for one connection. Mounted for one opening, so each starts empty. */
export function CreateConnectionDialog({ onClose }: { onClose: () => void }) {
  const createConnection = useCreateConnection();
  const oneSend = useOneSend();
  const check = useCablesReadAgain(useReadDeviceConnections());
  // The creates with no usable answer, the newest first, each with the connections of its
  // Device A as they were read again (issue #2574).
  const [lost, setLost] = useState<{ sent: ConnectionCreate; cables: Connection[] }[]>([]);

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

  // What was read of the two ports chosen now, whichever of them is Device A's: the newest
  // read of either device counts, and only a pair that was sent can still be on its way.
  const joinsThePair = (cables: readonly CableEnds[]) =>
    existingPairKeys(cables, deviceAId, deviceBId).has(pairKey(portA, portB));
  const lastRead = lost.find(({ sent }) => [deviceAId, deviceBId].includes(sent.device_a_id));
  const isStored = lastRead !== undefined && joinsThePair(lastRead.cables);
  const wasSent = joinsThePair(lost.map(({ sent }) => sent));

  const handleCreate = () => {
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
    void oneSend(async (isShown) => {
      try {
        await createConnection.mutateAsync(body);
        toast.success("Connection created");
        if (isShown()) onClose();
      } catch (err: unknown) {
        toastWriteFailure(err, createAnswerLostText(1), createConnectionErrorText);
        if (REFUSES_WITH_4XX_OR_503(err) && isShown()) {
          void check.readAgain(deviceAId, (cables) => setLost((before) => [{ sent: body, cables }, ...before]));
        }
      }
    });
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

  return (
    <Modal
      open
      onClose={onClose}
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

        <CablesUnreadNotice check={check} count={1} />
        {!check.isUnread && (isStored || wasSent) && (
          <p role="status" className="text-xs text-amber-700">
            {isStored
              ? "The connections were read again: a connection between these two ports is stored. Create adds a second one."
              : "The connections were read again: no connection between these two ports was there yet. The create may still be running, so wait a moment before you create it again."}
          </p>
        )}

        <div className="flex justify-end gap-2 pt-2">
          <button
            type="button"
            onClick={onClose}
            className="px-4 py-2 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 transition-colors"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={handleCreate}
            disabled={createConnection.isPending || check.isUnread}
            className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 disabled:opacity-50 transition-colors"
          >
            {createConnection.isPending ? "Creating..." : "Create"}
          </button>
        </div>
      </div>
    </Modal>
  );
}
