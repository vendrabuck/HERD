import { useMemo, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { isAxiosError } from "axios";
import toast from "react-hot-toast";
import {
  useDevice,
  useUpdateDevice,
  useDeleteDevice,
  deleteDeviceErrorMessage,
  deviceCabledCount,
} from "@/api/inventory";
import { useTemplate } from "@/api/templates";
import { useAuthStore } from "@/stores/authStore";
import { isAdminRole } from "@/lib/roles";
import { DynamicFieldRenderer } from "@/components/devices/DynamicFieldRenderer";
import { PortsSection } from "@/components/devices/PortsSection";
import { FieldDataWithheldNotice } from "@/components/devices/FieldDataWithheldNotice";
import { DeviceConfigSection } from "@/components/device-config/DeviceConfigSection";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { DeviceInfoPanel } from "@/components/inventory/DeviceInfoPanel";
import { deviceEditPayload, type DeviceEditFields } from "@/lib/deviceEdit";
import type { TopologyType, DeviceStatus } from "@/types/device.types";
import { answerLostText, toastWriteFailure } from "@/lib/removalOutcome";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { isPlainObject, loadState } from "@/lib/loadState";
import { ownValue } from "@/lib/ownValue";
import {
  definedFieldTypes,
  fieldValueText,
  untypedFieldKeys,
  withoutFieldKey,
} from "@/lib/untypedFieldKeys";

const UPDATE_ANSWER_LOST_TEXT = answerLostText("the device may have been updated", "the device's page");

const STATUS_COLORS: Record<string, string> = {
  AVAILABLE: "bg-green-100 text-green-800",
  RESERVED: "bg-yellow-100 text-yellow-800",
  OFFLINE: "bg-gray-100 text-gray-600",
  MAINTENANCE: "bg-red-100 text-red-700",
};

const TOPOLOGY_COLORS: Record<string, string> = {
  PHYSICAL: "bg-blue-100 text-blue-800",
  CLOUD: "bg-purple-100 text-purple-800",
};

const DELETE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the device may have been deleted. Check the list before trying again.";

export function DevicePage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const deviceQuery = useDevice(id);
  const { data: device } = deviceQuery;
  const deviceState = loadState(deviceQuery, undefined, isPlainObject);
  const templateQuery = useTemplate(device?.template_id);
  const { data: template } = templateQuery;
  // Which stored values the page shows in clear (fieldValueText, INV-DEV-13).
  const fieldTypes = useMemo(() => definedFieldTypes(template?.sections), [template]);
  const updateDevice = useUpdateDevice();
  const deleteDevice = useDeleteDevice();
  const user = useAuthStore((s) => s.user);
  const isAdmin = isAdminRole(user?.role);

  const [editing, setEditing] = useState(false);
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  // Set when the delete is refused with device_cabled (issue #940): a toast alone
  // is gone before the admin can act, so the refusal stays on the page with a link
  // to where the cables are removed.
  const [cabledRefusal, setCabledRefusal] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [topologyType, setTopologyType] = useState<TopologyType>("PHYSICAL");
  const [status, setStatus] = useState<DeviceStatus>("AVAILABLE");
  const [fieldData, setFieldData] = useState<Record<string, unknown>>({});
  // The device as it stood when Edit was clicked (issue #1020). Save sends only
  // the fields that differ from it, so a value the admin did not touch, such as
  // a status provisioning changed meanwhile, is never written back stale.
  const [baseline, setBaseline] = useState<DeviceEditFields | null>(null);
  // Whether the answer the baseline came from left keys out (INV-DEV-20). Save
  // always sends field_data, which replaces the stored value, only while the
  // device's current answer still says so too: a refetch during the edit that
  // shows the device repaired puts Save back on INV-DEV-15, so a save with
  // nothing changed sends nothing over a repair this page has already seen.
  const [baselineWithheld, setBaselineWithheld] = useState(false);

  const startEditing = () => {
    if (!device) return;
    const current: DeviceEditFields = {
      name: device.name,
      topology_type: device.topology_type,
      status: device.status,
      field_data: device.field_data,
    };
    setBaseline(current);
    setBaselineWithheld(device.field_data_withheld === true);
    setName(current.name);
    setTopologyType(current.topology_type);
    setStatus(current.status);
    setFieldData(current.field_data);
    setEditing(true);
  };

  const handleSave = async () => {
    if (!name.trim()) {
      toast.error("Name is required");
      return;
    }
    if (!baseline) return;
    const data = deviceEditPayload(
      baseline,
      { name, topology_type: topologyType, status, field_data: fieldData },
      baselineWithheld && device?.field_data_withheld === true,
    );
    if (Object.keys(data).length === 0) {
      setEditing(false);
      return;
    }
    try {
      await updateDevice.mutateAsync({ id: id!, data });
      toast.success("Device updated");
      setEditing(false);
    } catch (err: unknown) {
      toastWriteFailure(err, UPDATE_ANSWER_LOST_TEXT, "Failed to update device");
    }
  };

  const handleDelete = async () => {
    setCabledRefusal(null);
    try {
      await deleteDevice.mutateAsync(id!);
      toast.success("Device deleted");
      navigate("/inventory");
    } catch (err: unknown) {
      if (deviceCabledCount(err) !== null) setCabledRefusal(deleteDeviceErrorMessage(err));
      toastWriteFailure(err, DELETE_ANSWER_LOST_TEXT, deleteDeviceErrorMessage, undefined, {
        className: BREAK_ANYWHERE_CLASS,
      });
    }
    setShowDeleteConfirm(false);
  };

  const handleCancel = () => {
    setEditing(false);
  };

  if (deviceState === "loading") {
    return (
      <div className="h-full flex items-center justify-center">
        <p className="text-sm text-gray-400">Loading device...</p>
      </div>
    );
  }

  // Issue #1320: a 404 reads "Device not found" (also when a refetch finds the
  // device gone); any other failed load is a load error with Retry, never a
  // page (or an editor) without its device. A failed refetch of a device
  // already shown keeps the page, with LoadErrorNotice above it.
  const deviceMissing =
    isAxiosError(deviceQuery.error) && deviceQuery.error.response?.status === 404;
  if (!deviceMissing && deviceState === "error") {
    return (
      <div className="h-full overflow-y-auto">
        <div className="max-w-6xl mx-auto px-6 py-6 space-y-4">
          <button
            onClick={() => navigate("/inventory")}
            className="text-sm text-blue-600 hover:text-blue-800"
          >
            Back to Inventory
          </button>
          <LoadError
            what="this device"
            error={deviceQuery.error}
            onRetry={() => void deviceQuery.refetch()}
            retrying={deviceQuery.isFetching}
          />
        </div>
      </div>
    );
  }

  if (deviceMissing || !device) {
    return (
      <div className="h-full flex items-center justify-center">
        <p className="text-sm text-red-500">Device not found</p>
      </div>
    );
  }

  return (
    <div className="h-full overflow-y-auto">
      <div className="max-w-6xl mx-auto px-6 py-6 flex gap-6">
        <aside className="w-60 shrink-0">
          <div className="bg-white rounded-lg border border-gray-200 p-4 sticky top-6">
            <DeviceInfoPanel device={device} />
          </div>
        </aside>
        <div className="flex-1 min-w-0 space-y-6">
        <div className="flex items-center justify-between">
          <h2 className="text-lg font-semibold text-gray-900">
            {editing ? "Edit Device" : "Device Details"}
          </h2>
          <div className="flex gap-2">
            <button
              onClick={() => navigate("/inventory")}
              className="px-4 py-2 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 transition-colors"
            >
              Back
            </button>
            {editing ? (
              <>
                <button
                  onClick={handleCancel}
                  className="px-4 py-2 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 transition-colors"
                >
                  Cancel
                </button>
                <button
                  onClick={handleSave}
                  disabled={updateDevice.isPending}
                  className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 disabled:opacity-50 transition-colors"
                >
                  {updateDevice.isPending ? "Saving..." : "Save"}
                </button>
              </>
            ) : (
              isAdmin && (
                <>
                  <button
                    onClick={() => setShowDeleteConfirm(true)}
                    className="px-4 py-2 text-sm font-medium text-red-600 bg-red-50 rounded-lg hover:bg-red-100 transition-colors"
                  >
                    Delete
                  </button>
                  <button
                    onClick={startEditing}
                    className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 transition-colors"
                  >
                    Edit
                  </button>
                </>
              )
            )}
          </div>
        </div>

        <LoadErrorNotice what="this device" query={deviceQuery} isValid={isPlainObject} />

        {cabledRefusal && (
          <div
            role="alert"
            className="rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900"
          >
            <p>{cabledRefusal}</p>
            <Link to="/admin/connections" className="font-medium text-blue-700 hover:underline">
              Open Connections
            </Link>
          </div>
        )}

        <FieldDataWithheldNotice withheld={device.field_data_withheld} canSave={isAdmin} />

        <div className="bg-white rounded-lg border border-gray-200 p-4 space-y-4">
          {editing ? (
            <div className="grid grid-cols-3 gap-4">
              <div>
                <label htmlFor="dev-name" className="block text-sm font-medium text-gray-700 mb-1">
                  Name
                </label>
                <input
                  id="dev-name"
                  type="text"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
                />
              </div>
              <div>
                <label htmlFor="dev-topology" className="block text-sm font-medium text-gray-700 mb-1">
                  Topology Type
                </label>
                <select
                  id="dev-topology"
                  value={topologyType}
                  onChange={(e) => setTopologyType(e.target.value as TopologyType)}
                  className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
                >
                  <option value="PHYSICAL">Physical</option>
                  <option value="CLOUD">Cloud</option>
                </select>
              </div>
              <div>
                <label htmlFor="dev-status" className="block text-sm font-medium text-gray-700 mb-1">
                  Status
                </label>
                <select
                  id="dev-status"
                  value={status}
                  onChange={(e) => setStatus(e.target.value as DeviceStatus)}
                  className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
                >
                  <option value="AVAILABLE">Available</option>
                  <option value="RESERVED">Reserved</option>
                  <option value="OFFLINE">Offline</option>
                  <option value="MAINTENANCE">Maintenance</option>
                </select>
              </div>
            </div>
          ) : (
            <>
              <div className="flex items-center gap-4">
                {device.template_icon ? (
                  <img
                    src={device.template_icon}
                    alt={device.template_name ?? ""}
                    className="w-12 h-12 object-contain rounded border border-gray-200"
                  />
                ) : (
                  <span className="inline-block w-12 h-12 bg-gray-200 rounded" />
                )}
                <div>
                  <h3 className="text-base font-semibold text-gray-900">{device.name}</h3>
                  <p className="text-sm text-gray-500">{device.template_name ?? "No template"}</p>
                </div>
              </div>
              <div className="grid grid-cols-3 gap-4 pt-2">
                <div>
                  <p className="text-xs font-medium text-gray-500 uppercase mb-1">Topology</p>
                  <span className={`text-xs px-1.5 py-0.5 rounded ${TOPOLOGY_COLORS[device.topology_type]}`}>
                    {device.topology_type}
                  </span>
                </div>
                <div>
                  <p className="text-xs font-medium text-gray-500 uppercase mb-1">Status</p>
                  <span className={`text-xs px-1.5 py-0.5 rounded font-medium ${STATUS_COLORS[device.status]}`}>
                    {device.status}
                  </span>
                </div>
                <div>
                  <p className="text-xs font-medium text-gray-500 uppercase mb-1">ID</p>
                  <p className="text-sm text-gray-600 font-mono">{device.id}</p>
                </div>
              </div>
            </>
          )}

          {/* Without its template the device's field values cannot be shown
              or edited, so a failed template load says so (issue #1320). */}
          {loadState(templateQuery) === "error" && (
            <LoadError
              what="this device's template"
              error={templateQuery.error}
              onRetry={() => void templateQuery.refetch()}
              retrying={templateQuery.isFetching}
            />
          )}

          {editing ? (
            <>
              <div>
                <p className="text-sm font-medium text-gray-700 mb-1">
                  Template: {device.template_name ?? "None"} (not editable)
                </p>
              </div>
              {template && (
                <DynamicFieldRenderer
                  sections={template.sections}
                  fieldData={fieldData}
                  onChange={setFieldData}
                />
              )}
              {template && template.template_type !== "dynamic" && (
                <UntypedFieldValues
                  keys={untypedFieldKeys(fieldData, template.sections)}
                  fieldData={fieldData}
                  fieldTypes={fieldTypes}
                  onRemove={(key) => setFieldData(withoutFieldKey(fieldData, key))}
                />
              )}
            </>
          ) : (
            template &&
            (template.sections.length > 0 ||
              untypedFieldKeys(device.field_data, template.sections).length > 0) && (
              <div className="pt-2 space-y-3">
                {template.sections.map((section) => (
                  <div key={section.name}>
                    <p className="text-sm font-semibold text-gray-700 mb-1">{section.name}</p>
                    <div className="grid grid-cols-2 gap-x-6 gap-y-1">
                      {section.fields.map((field) => {
                        const display = fieldValueText(
                          fieldTypes,
                          field.key,
                          ownValue(device.field_data, field.key),
                        );
                        return (
                          <div key={field.key} className="flex justify-between text-sm py-0.5">
                            <span className="text-gray-500">{field.label}</span>
                            <span className="text-gray-900">{display}</span>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                ))}
                {template.template_type !== "dynamic" && (
                  <UntypedFieldValues
                    keys={untypedFieldKeys(device.field_data, template.sections)}
                    fieldData={device.field_data}
                    fieldTypes={fieldTypes}
                  />
                )}
              </div>
            )
          )}
        </div>

        <div className="bg-white rounded-lg border border-gray-200 p-4">
          <PortsSection deviceId={device.id} isAdmin={isAdmin} />
        </div>

        <DeviceConfigSection deviceId={device.id} />

        <ConfirmDialog
          open={showDeleteConfirm}
          title="Delete Device"
          description={
            <>
              Delete device &quot;<bdi className={BREAK_ANYWHERE_CLASS}>{containedText(device.name)}</bdi>&quot;? This
              will also delete all ports. This cannot be undone.
            </>
          }
          confirmLabel="Delete"
          destructive
          onConfirm={handleDelete}
          onCancel={() => setShowDeleteConfirm(false)}
        />
        </div>
      </div>
    </div>
  );
}

/**
 * The device's stored values under keys its template does not define as a field
 * (INV-DEV-17). Each shows as `********` (`fieldValueText`), like a password
 * field, since inventory treats it as password-typed (INV-RED-4); in the edit
 * form each has a Remove button, and Save then sends the field data without it.
 * Nothing renders when there is no such key.
 */
function UntypedFieldValues({
  keys,
  fieldData,
  fieldTypes,
  onRemove,
}: {
  keys: string[];
  fieldData: Readonly<Record<string, unknown>>;
  fieldTypes: ReadonlyMap<string, unknown>;
  onRemove?: (key: string) => void;
}) {
  if (keys.length === 0) return null;
  return (
    <div className="pt-2" data-testid="untyped-field-values">
      <p className="text-sm font-semibold text-gray-700 mb-1">Values with no template field</p>
      <p className="text-xs text-gray-500 mb-1">
        The template no longer defines these keys, so their values are hidden.
      </p>
      <div className="grid grid-cols-2 gap-x-6 gap-y-1">
        {keys.map((key) => {
          const display = fieldValueText(fieldTypes, key, ownValue(fieldData, key));
          return (
            <div key={key} className="flex justify-between items-center text-sm py-0.5">
              <span className="text-gray-500 font-mono">{key}</span>
              <span className="flex items-center gap-2">
                <span className="text-gray-900">{display}</span>
                {onRemove && (
                  <button
                    type="button"
                    onClick={() => onRemove(key)}
                    className="text-xs text-red-600 hover:text-red-800"
                    aria-label={`Remove ${key}`}
                  >
                    Remove
                  </button>
                )}
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
}
