import { useState, useMemo } from "react";
import { Link } from "react-router-dom";
import toast from "react-hot-toast";
import { usePorts, useCreatePort, useCreatePortsBulk, useDeletePort } from "@/api/ports";
import { useTemplates } from "@/api/templates";
import { useDeviceConnections } from "@/api/connections";
import { useAllDeviceNames } from "@/api/inventory";
import { DynamicFieldRenderer } from "@/components/devices/DynamicFieldRenderer";
import { ValuesWithheldBadge } from "@/components/devices/ValuesWithheldBadge";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { Modal } from "@/components/ui/Modal";
import { deletePortErrorText, errorDetail } from "@/lib/errors";
import { toastRemovalFailure } from "@/lib/removalOutcome";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import { LoadError } from "@/components/ui/LoadError";
import { loadState, noEntries } from "@/lib/loadState";
import { definedFieldTypes, fieldValueText } from "@/lib/untypedFieldKeys";
import type { Port } from "@/types/port.types";
import type { DeviceTemplate } from "@/types/template.types";
import { HELD_CONTROL_CLASS, useReadAfterAction } from "@/hooks/useReadAfterAction";

interface PortsSectionProps {
  deviceId: string;
  isAdmin?: boolean;
}

const DELETE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the port may have been deleted. Check the list before trying again.";

export function PortsSection({ deviceId, isAdmin }: PortsSectionProps) {
  const portsQuery = usePorts(deviceId);
  // A removal reads the list again without waiting for that read (issue
  // #1799), so the rows' actions are held until it lands or fails, also
  // across leaving the page and coming back (useReadAfterAction): a row the
  // server already took is never acted on again from the old list.
  const listRead = useReadAfterAction(portsQuery, ["ports", deviceId]);
  const { data: ports } = portsQuery;
  const portsState = loadState(portsQuery, noEntries);
  const portTemplatesQuery = useTemplates("port");
  const { data: portTemplates } = portTemplatesQuery;
  // Each loaded port template's field types, by template id: a port's values
  // show by the device page's rule (fieldValueText, INV-PORT-11), so a port
  // whose template is not in the loaded list shows every value masked.
  const portFieldTypes = useMemo(
    () => new Map((portTemplates ?? []).map((t) => [t.id, definedFieldTypes(t.sections)])),
    [portTemplates],
  );
  const createPort = useCreatePort();
  const createPortsBulk = useCreatePortsBulk();
  const deletePort = useDeletePort();

  const connectionsQuery = useDeviceConnections(deviceId);
  const { data: connections } = connectionsQuery;
  const { data: deviceNameMap } = useAllDeviceNames();

  const connectionMap = useMemo(() => {
    const map = new Map<string, { deviceId: string; deviceName: string; portName: string }>();
    if (!connections) return map;
    for (const conn of connections) {
      const isA = conn.device_a_id === deviceId;
      const thisPort = isA ? conn.port_a : conn.port_b;
      const otherDeviceId = isA ? conn.device_b_id : conn.device_a_id;
      const otherPort = isA ? conn.port_b : conn.port_a;
      const otherName = deviceNameMap?.get(otherDeviceId) ?? otherDeviceId.slice(0, 8) + "...";
      map.set(thisPort, { deviceId: otherDeviceId, deviceName: otherName, portName: otherPort });
    }
    return map;
  }, [connections, deviceId, deviceNameMap]);

  const [showForm, setShowForm] = useState(false);
  const [name, setName] = useState("");
  const [templateId, setTemplateId] = useState("");
  const [fieldData, setFieldData] = useState<Record<string, unknown>>({});
  const [deleteTarget, setDeleteTarget] = useState<Port | null>(null);

  const [showBulkModal, setShowBulkModal] = useState(false);
  const [bulkPrefix, setBulkPrefix] = useState("");
  const [bulkStart, setBulkStart] = useState(0);
  const [bulkInstances, setBulkInstances] = useState(1);
  const [bulkTemplateId, setBulkTemplateId] = useState("");
  const [bulkFieldData, setBulkFieldData] = useState<Record<string, unknown>>({});

  const selectedTemplate: DeviceTemplate | undefined = portTemplates?.find(
    (t) => t.id === templateId,
  );
  const bulkSelectedTemplate: DeviceTemplate | undefined = portTemplates?.find(
    (t) => t.id === bulkTemplateId,
  );

  const handleTemplateChange = (id: string) => {
    setTemplateId(id);
    setFieldData({});
  };

  const resetForm = () => {
    setName("");
    setTemplateId("");
    setFieldData({});
    setShowForm(false);
  };

  const handleCreate = async () => {
    if (!name.trim()) {
      toast.error("Port name is required");
      return;
    }
    if (!templateId) {
      toast.error("Select a port template");
      return;
    }
    try {
      await createPort.mutateAsync({
        deviceId,
        data: {
          name: name.trim(),
          template_id: templateId,
          field_data: fieldData,
        },
      });
      toast.success("Port added");
      resetForm();
    } catch (err: unknown) {
      const msg = errorDetail(err, "Failed to create port");
      toast.error(msg);
    }
  };

  const resetBulkForm = () => {
    setBulkPrefix("");
    setBulkStart(0);
    setBulkInstances(1);
    setBulkTemplateId("");
    setBulkFieldData({});
    setShowBulkModal(false);
  };

  const handleBulkCreate = async () => {
    if (!bulkPrefix.trim()) {
      toast.error("Name prefix is required");
      return;
    }
    if (!bulkTemplateId) {
      toast.error("Select a port template");
      return;
    }
    try {
      const result = await createPortsBulk.mutateAsync({
        deviceId,
        data: {
          name_prefix: bulkPrefix.trim(),
          starting_index: bulkStart,
          instances: bulkInstances,
          template_id: bulkTemplateId,
          field_data: bulkFieldData,
        },
      });
      toast.success(`${result.length} ports created`);
      resetBulkForm();
    } catch (err: unknown) {
      const msg = errorDetail(err, "Failed to create ports");
      toast.error(msg);
    }
  };

  const handleDelete = async () => {
    if (!deleteTarget) return;
    try {
      await deletePort.mutateAsync(deleteTarget.id);
      listRead.succeeded();
      toast.success("Port deleted");
    } catch (err: unknown) {
      toastRemovalFailure(err, DELETE_ANSWER_LOST_TEXT, deletePortErrorText);
    }
    setDeleteTarget(null);
  };

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-semibold text-gray-700">Ports</h3>
        {isAdmin && !showForm && (
          <div className="flex gap-3">
            <button
              type="button"
              onClick={() => setShowForm(true)}
              className="text-sm text-blue-600 hover:text-blue-800"
            >
              + Add Port
            </button>
            <button
              type="button"
              onClick={() => setShowBulkModal(true)}
              className="text-sm text-blue-600 hover:text-blue-800"
            >
              + Add Multiple Ports
            </button>
          </div>
        )}
      </div>

      {portsState === "loading" && (
        <p className="text-sm text-gray-400">Loading ports...</p>
      )}

      {portsState === "error" && (
        <LoadError
          what="this device's ports"
          error={portsQuery.error}
          onRetry={() => void portsQuery.refetch()}
          retrying={portsQuery.isFetching}
        />
      )}

      {/* A failed connections fetch would leave every Connected To cell
          reading "-", as if nothing were cabled (issue #1320). */}
      {portsState === "loaded" && loadState(connectionsQuery) === "error" && (
        <LoadError
          what="this device's connections"
          error={connectionsQuery.error}
          onRetry={() => void connectionsQuery.refetch()}
          retrying={connectionsQuery.isFetching}
          className="mb-2"
        />
      )}

      {ports && portsState === "loaded" && (
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-gray-200 bg-gray-50">
              <th className="px-3 py-1.5 text-left text-xs font-medium text-gray-500">
                Name
              </th>
              <th className="px-3 py-1.5 text-left text-xs font-medium text-gray-500">
                Template
              </th>
              <th className="px-3 py-1.5 text-left text-xs font-medium text-gray-500">
                Fields
              </th>
              <th className="px-3 py-1.5 text-left text-xs font-medium text-gray-500">
                Connected To
              </th>
              {isAdmin && (
                <th className="px-3 py-1.5 text-left text-xs font-medium text-gray-500">
                  Actions
                </th>
              )}
            </tr>
          </thead>
          <tbody>
            {ports.map((p) => (
              <tr key={p.id} className="border-b border-gray-100">
                <td className="px-3 py-1.5 font-medium text-gray-900">
                  {p.name}
                </td>
                <td className="px-3 py-1.5 text-gray-500">
                  {p.template_name ?? "-"}
                </td>
                <td className="px-3 py-1.5 text-gray-500">
                  {Object.entries(p.field_data)
                    .map(
                      ([k, v]) =>
                        `${k}: ${fieldValueText(portFieldTypes.get(p.template_id) ?? null, k, v)}`,
                    )
                    .join(", ") || "-"}
                  {p.field_data_withheld === true && <ValuesWithheldBadge />}
                </td>
                <td className="px-3 py-1.5 text-gray-500">
                  {connectionMap.get(p.name) ? (
                    <Link
                      to={`/inventory/${connectionMap.get(p.name)!.deviceId}`}
                      className="text-blue-600 hover:text-blue-800 hover:underline"
                    >
                      {connectionMap.get(p.name)!.deviceName}, {connectionMap.get(p.name)!.portName}
                    </Link>
                  ) : (
                    "-"
                  )}
                </td>
                {isAdmin && (
                  <td className="px-3 py-1.5">
                    <button
                      type="button"
                      {...listRead.hold(() => setDeleteTarget(p))}
                      className={`text-red-500 hover:text-red-700 ${HELD_CONTROL_CLASS}`}
                    >
                      Delete
                    </button>
                  </td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {portsState === "empty" && !showForm && (
        <p className="text-sm text-gray-400">No ports configured</p>
      )}

      {showForm && (
        <div className="border border-gray-200 rounded-lg p-3 space-y-3 bg-gray-50">
          <div>
            <label
              htmlFor="port-name"
              className="block text-sm font-medium text-gray-700 mb-1"
            >
              Port name
            </label>
            <input
              id="port-name"
              type="text"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="e.g. GigE0/1"
              className="w-full border border-gray-300 rounded px-2 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
          </div>
          <div>
            <label
              htmlFor="port-template"
              className="block text-sm font-medium text-gray-700 mb-1"
            >
              Port template
            </label>
            <select
              id="port-template"
              value={templateId}
              onChange={(e) => handleTemplateChange(e.target.value)}
              className="w-full border border-gray-300 rounded px-2 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            >
              <option value="">Select a port template...</option>
              {portTemplates?.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.name}
                </option>
              ))}
            </select>
          </div>
          {loadState(portTemplatesQuery) === "error" && (
            <LoadError
              what="port templates"
              error={portTemplatesQuery.error}
              onRetry={() => void portTemplatesQuery.refetch()}
              retrying={portTemplatesQuery.isFetching}
            />
          )}
          {selectedTemplate && (
            <DynamicFieldRenderer
              sections={selectedTemplate.sections}
              fieldData={fieldData}
              onChange={setFieldData}
            />
          )}
          <div className="flex gap-2">
            <button
              type="button"
              onClick={handleCreate}
              disabled={createPort.isPending}
              className="px-3 py-1.5 text-sm font-medium text-white bg-blue-600 rounded hover:bg-blue-700 disabled:opacity-50 transition-colors"
            >
              {createPort.isPending ? "Adding..." : "Add Port"}
            </button>
            <button
              type="button"
              onClick={resetForm}
              className="px-3 py-1.5 text-sm font-medium text-gray-700 bg-gray-200 rounded hover:bg-gray-300 transition-colors"
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      <ConfirmDialog
        open={!!deleteTarget}
        title="Delete Port"
        description={
          <>
            Delete port &quot;
            {deleteTarget && <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(deleteTarget.name)}</bdi>}
            &quot;? This cannot be undone.
          </>
        }
        confirmLabel="Delete"
        destructive
        onConfirm={handleDelete}
        onCancel={() => setDeleteTarget(null)}
      />

      <Modal
        open={showBulkModal}
        onClose={resetBulkForm}
        title="Add Multiple Ports"
      >
        <div className="space-y-4">
          <div>
            <label
              htmlFor="bulk-prefix"
              className="block text-sm font-medium text-gray-700 mb-1"
            >
              Name prefix
            </label>
            <input
              id="bulk-prefix"
              type="text"
              value={bulkPrefix}
              onChange={(e) => setBulkPrefix(e.target.value)}
              placeholder="e.g. fastethernet0/1/"
              className="w-full border border-gray-300 rounded px-2 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
          </div>
          <div className="flex gap-3">
            <div className="flex-1">
              <label
                htmlFor="bulk-start"
                className="block text-sm font-medium text-gray-700 mb-1"
              >
                Starting index
              </label>
              <input
                id="bulk-start"
                type="number"
                min={0}
                value={bulkStart}
                onChange={(e) => setBulkStart(Number(e.target.value))}
                className="w-full border border-gray-300 rounded px-2 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
              />
            </div>
            <div className="flex-1">
              <label
                htmlFor="bulk-instances"
                className="block text-sm font-medium text-gray-700 mb-1"
              >
                Instances
              </label>
              <input
                id="bulk-instances"
                type="number"
                min={1}
                max={200}
                value={bulkInstances}
                onChange={(e) => setBulkInstances(Number(e.target.value))}
                className="w-full border border-gray-300 rounded px-2 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
              />
            </div>
          </div>
          <div>
            <label
              htmlFor="bulk-template"
              className="block text-sm font-medium text-gray-700 mb-1"
            >
              Port template
            </label>
            <select
              id="bulk-template"
              value={bulkTemplateId}
              onChange={(e) => {
                setBulkTemplateId(e.target.value);
                setBulkFieldData({});
              }}
              className="w-full border border-gray-300 rounded px-2 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            >
              <option value="">Select a port template...</option>
              {portTemplates?.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.name}
                </option>
              ))}
            </select>
          </div>
          {loadState(portTemplatesQuery) === "error" && (
            <LoadError
              what="port templates"
              error={portTemplatesQuery.error}
              onRetry={() => void portTemplatesQuery.refetch()}
              retrying={portTemplatesQuery.isFetching}
            />
          )}
          {bulkSelectedTemplate && (
            <DynamicFieldRenderer
              sections={bulkSelectedTemplate.sections}
              fieldData={bulkFieldData}
              onChange={setBulkFieldData}
            />
          )}
          {bulkPrefix && bulkInstances > 0 && (
            <p className="text-sm text-gray-500">
              Will create: {bulkPrefix}{bulkStart} through {bulkPrefix}{bulkStart + bulkInstances - 1}
            </p>
          )}
          <div className="flex gap-2 justify-end">
            <button
              type="button"
              onClick={resetBulkForm}
              className="px-3 py-1.5 text-sm font-medium text-gray-700 bg-gray-200 rounded hover:bg-gray-300 transition-colors"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={handleBulkCreate}
              disabled={createPortsBulk.isPending}
              className="px-3 py-1.5 text-sm font-medium text-white bg-blue-600 rounded hover:bg-blue-700 disabled:opacity-50 transition-colors"
            >
              {createPortsBulk.isPending ? "Creating..." : "Create"}
            </button>
          </div>
        </div>
      </Modal>
    </div>
  );
}
