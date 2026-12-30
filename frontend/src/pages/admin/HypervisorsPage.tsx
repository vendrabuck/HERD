import { useState } from "react";
import toast from "react-hot-toast";
import {
  usePaginatedHypervisors,
  useCreateHypervisor,
  useUpdateHypervisor,
  useDeleteHypervisor,
} from "@/api/hypervisors";
import { useSecrets } from "@/api/secrets";
import { useDeviceGroups } from "@/api/deviceGroups";
import { Modal } from "@/components/ui/Modal";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { Pagination } from "@/components/ui/Pagination";
import type { Hypervisor } from "@/types/hypervisor.types";
import { answerLostText, toastWriteFailure } from "@/lib/removalOutcome";
import { BREAK_ANYWHERE_CLASS, containedText, isolated } from "@/lib/operatorText";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { NameOrWords } from "@/components/ui/NameOrWords";
import { deletedSecretText, groupLabel, secretLabel } from "@/lib/nameLabels";
import { loadState, noItems } from "@/lib/loadState";
import { HELD_CONTROL_CLASS, useReadAfterAction } from "@/hooks/useReadAfterAction";

const REGISTER_ANSWER_LOST_TEXT = answerLostText("the hypervisor may have been registered");
const UPDATE_ANSWER_LOST_TEXT = answerLostText("the hypervisor may have been updated");

interface FormState {
  name: string;
  description: string;
  endpoint: string;
  hypervisorType: string;
  secretId: string;
  enabled: boolean;
  // Empty string means no device group: the hypervisor's dynamic templates are
  // admin-only (issue #1053).
  deviceGroupId: string;
}

const EMPTY_FORM: FormState = {
  name: "",
  description: "",
  endpoint: "",
  hypervisorType: "",
  secretId: "",
  enabled: true,
  deviceGroupId: "",
};

const DELETE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the hypervisor may have been deleted. Check the list before trying again.";

export function HypervisorsPage() {
  const [skip, setSkip] = useState(0);
  const limit = 50;
  const hypervisorsQuery = usePaginatedHypervisors(skip, limit);
  // An edit or a delete reads the list again without waiting for that read
  // (issue #1799), so the rows' Edit and Delete are held until it lands or
  // fails, also across leaving the page and coming back (useReadAfterAction):
  // a row the server already changed is never acted on again from the old
  // list.
  const listRead = useReadAfterAction(hypervisorsQuery, ["hypervisors"]);
  const { data } = hypervisorsQuery;
  const state = loadState(hypervisorsQuery, noItems);
  const hypervisors = data?.items ?? [];
  const total = data?.total ?? 0;
  const secretsQuery = useSecrets();
  const { data: secrets } = secretsQuery;
  const deviceGroupsQuery = useDeviceGroups();
  const { data: deviceGroups } = deviceGroupsQuery;

  const createHypervisor = useCreateHypervisor();
  const updateHypervisor = useUpdateHypervisor();
  const deleteHypervisor = useDeleteHypervisor();

  const [showCreate, setShowCreate] = useState(false);
  const [editTarget, setEditTarget] = useState<Hypervisor | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<Hypervisor | null>(null);
  const [form, setForm] = useState<FormState>(EMPTY_FORM);

  const closeCreateModal = () => {
    setShowCreate(false);
    setForm(EMPTY_FORM);
  };

  const openEditModal = (h: Hypervisor) => {
    setEditTarget(h);
    setForm({
      name: h.name,
      description: h.description ?? "",
      endpoint: h.endpoint,
      hypervisorType: h.hypervisor_type,
      secretId: h.secret_id,
      enabled: h.enabled,
      deviceGroupId: h.device_group_id ?? "",
    });
  };

  const closeEditModal = () => {
    setEditTarget(null);
    setForm(EMPTY_FORM);
  };

  const validateForm = (): boolean => {
    if (!form.name.trim()) {
      toast.error("Name is required");
      return false;
    }
    if (!form.endpoint.trim()) {
      toast.error("Endpoint is required");
      return false;
    }
    if (!form.hypervisorType.trim()) {
      toast.error("Hypervisor type is required");
      return false;
    }
    if (!form.secretId) {
      toast.error("A secret is required");
      return false;
    }
    return true;
  };

  const handleCreate = async () => {
    if (!validateForm()) return;
    try {
      await createHypervisor.mutateAsync({
        name: form.name.trim(),
        description: form.description.trim() || undefined,
        endpoint: form.endpoint.trim(),
        hypervisor_type: form.hypervisorType.trim(),
        secret_id: form.secretId,
        enabled: form.enabled,
        device_group_id: form.deviceGroupId || null,
      });
      toast.success("Hypervisor registered");
      closeCreateModal();
    } catch (err: unknown) {
      toastWriteFailure(err, REGISTER_ANSWER_LOST_TEXT, "Failed to register hypervisor");
    }
  };

  const handleUpdate = async () => {
    if (!editTarget) return;
    if (!validateForm()) return;
    try {
      await updateHypervisor.mutateAsync({
        id: editTarget.id,
        data: {
          name: form.name.trim(),
          // Issue #1654: null clears a blank description; an omitted key
          // would keep the stored text.
          description: form.description.trim() || null,
          endpoint: form.endpoint.trim(),
          hypervisor_type: form.hypervisorType.trim(),
          secret_id: form.secretId,
          enabled: form.enabled,
          device_group_id: form.deviceGroupId || null,
        },
      });
      listRead.succeeded();
      toast.success("Hypervisor updated");
      closeEditModal();
    } catch (err: unknown) {
      toastWriteFailure(err, UPDATE_ANSWER_LOST_TEXT, "Failed to update hypervisor");
    }
  };

  const handleDelete = async () => {
    if (!deleteTarget) return;
    try {
      await deleteHypervisor.mutateAsync(deleteTarget.id);
      listRead.succeeded();
      toast.success("Hypervisor deleted");
    } catch (err: unknown) {
      toastWriteFailure(err, DELETE_ANSWER_LOST_TEXT, "Failed to delete hypervisor");
    }
    setDeleteTarget(null);
  };

  // Issue #456: a deleted secret leaves an orphaned reference; the table and
  // the form say so (`deletedSecretText`). While secrets are still loading,
  // absence proves nothing, so the words say that instead (issue #2152).
  const secretIsOrphaned = (id: string) => Boolean(secrets && !secrets.some((s) => s.id === id));

  // Issue #1650: a secret a service manages (a webhook signing key) is never a
  // hypervisor credential, so the picker offers only unmanaged secrets. The
  // server is the real gate (inventory refuses a managed secret); the picker
  // only stops offering what it would refuse. A hypervisor pointed at a managed
  // secret before the secret was marked keeps it: the edit form shows it as the
  // current, disabled choice, and saving without choosing another keeps it while
  // the endpoint and the type stay as stored. Inventory refuses a change to either
  // with a 422 until another secret is chosen (INV-HYP-17); that 422 is toasted
  // like any other refusal.
  const pickableSecrets = secrets?.filter((s) => !s.managed_by);
  const currentManagedSecret = form.secretId
    ? secrets?.find((s) => s.id === form.secretId && s.managed_by)
    : undefined;

  // Issue #1053: the device group names who may see and book the hypervisor's
  // dynamic templates; none means admins only. A group the list does not
  // contain (deleted, or not yet loaded) reads as `groupLabel`'s words.

  const renderForm = (onSubmit: () => void, submitLabel: string, pending: boolean) => (
    <div className="space-y-4">
      <div>
        <label htmlFor="hv-name" className="block text-sm font-medium text-gray-700 mb-1">
          Name
        </label>
        <input
          id="hv-name"
          type="text"
          value={form.name}
          onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
          className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
        />
      </div>
      <div>
        <label htmlFor="hv-description" className="block text-sm font-medium text-gray-700 mb-1">
          Description
        </label>
        <textarea
          id="hv-description"
          value={form.description}
          onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))}
          rows={2}
          className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
        />
      </div>
      <div>
        <label htmlFor="hv-endpoint" className="block text-sm font-medium text-gray-700 mb-1">
          Endpoint
        </label>
        <input
          id="hv-endpoint"
          type="text"
          placeholder="https://proxmox.example.local:8006"
          value={form.endpoint}
          onChange={(e) => setForm((f) => ({ ...f, endpoint: e.target.value }))}
          className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
        />
      </div>
      <div>
        <label htmlFor="hv-type" className="block text-sm font-medium text-gray-700 mb-1">
          Hypervisor Type
        </label>
        <input
          id="hv-type"
          type="text"
          placeholder="proxmox, vsphere, libvirt..."
          value={form.hypervisorType}
          onChange={(e) => setForm((f) => ({ ...f, hypervisorType: e.target.value }))}
          className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
        />
      </div>
      <div>
        <label htmlFor="hv-secret" className="block text-sm font-medium text-gray-700 mb-1">
          Secret
        </label>
        <select
          id="hv-secret"
          value={form.secretId}
          onChange={(e) => setForm((f) => ({ ...f, secretId: e.target.value }))}
          className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
        >
          <option value="">Select a secret</option>
          {form.secretId && secretIsOrphaned(form.secretId) && (
            <option value={form.secretId}>{deletedSecretText(form.secretId)}</option>
          )}
          {/* A secret's name in an option's label, which takes text only, goes
              through `isolated`; the value stays the id (issue #1854). */}
          {currentManagedSecret && (
            <option value={currentManagedSecret.id} disabled>
              {isolated(currentManagedSecret.name)} (managed by {currentManagedSecret.managed_by})
            </option>
          )}
          {pickableSecrets?.map((s) => (
            <option key={s.id} value={s.id}>
              {isolated(s.name)} ({s.type})
            </option>
          ))}
        </select>
        {currentManagedSecret && (
          <p className="text-xs text-amber-600 mt-1">
            This hypervisor uses a secret the {currentManagedSecret.managed_by} service manages.
            Saving keeps it only while the endpoint and the type stay as they are; to change
            either, select another secret.
          </p>
        )}
        {form.secretId && secretIsOrphaned(form.secretId) && (
          <p className="text-xs text-amber-600 mt-1">
            This hypervisor references a secret that no longer exists. Saving keeps the stored
            reference; select a live secret to repair it.
          </p>
        )}
        {loadState(secretsQuery) === "error" && (
          <LoadError
            what="secrets"
            error={secretsQuery.error}
            onRetry={() => void secretsQuery.refetch()}
            retrying={secretsQuery.isFetching}
            className="mt-2"
          />
        )}
        {secrets && secrets.length === 0 && (
          <p className="text-xs text-amber-600 mt-1">
            No secrets exist yet. Create one under Administration, Secrets first, then register
            the hypervisor.
          </p>
        )}
        {secrets && secrets.length > 0 && pickableSecrets?.length === 0 && (
          <p className="text-xs text-amber-600 mt-1">
            Every secret is managed by a service. Create a hypervisor credential under
            Administration, Secrets first, then register the hypervisor.
          </p>
        )}
      </div>
      <div>
        <label htmlFor="hv-device-group" className="block text-sm font-medium text-gray-700 mb-1">
          Bookable by device group
        </label>
        <select
          id="hv-device-group"
          value={form.deviceGroupId}
          onChange={(e) => setForm((f) => ({ ...f, deviceGroupId: e.target.value }))}
          className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
        >
          <option value="">Admins only</option>
          {form.deviceGroupId && !deviceGroups?.some((g) => g.id === form.deviceGroupId) && (
            <option value={form.deviceGroupId}>
              {groupLabel(form.deviceGroupId, deviceGroupsQuery).text}
            </option>
          )}
          {deviceGroups?.map((g) => (
            <option key={g.id} value={g.id}>
              {g.name}
            </option>
          ))}
        </select>
        {loadState(deviceGroupsQuery) === "error" && (
          <LoadError
            what="device groups"
            error={deviceGroupsQuery.error}
            onRetry={() => void deviceGroupsQuery.refetch()}
            retrying={deviceGroupsQuery.isFetching}
            className="mt-2"
          />
        )}
        <p className="text-xs text-gray-500 mt-1">
          Users whose user groups have a permission on this device group can see and book the
          dynamic templates that use this hypervisor. Admins can always book them.
        </p>
      </div>
      <div className="flex items-center gap-2">
        <input
          id="hv-enabled"
          type="checkbox"
          checked={form.enabled}
          onChange={(e) => setForm((f) => ({ ...f, enabled: e.target.checked }))}
          className="h-4 w-4 rounded border-gray-300 text-blue-600 focus:ring-blue-500"
        />
        <label htmlFor="hv-enabled" className="text-sm font-medium text-gray-700">
          Enabled
        </label>
      </div>
      <p className="text-xs text-gray-500 -mt-2">
        While disabled, bookings of this hypervisor&apos;s dynamic templates are refused and no new
        instances are created on it. Instances that already exist are still torn down.
      </p>
      <div className="flex justify-end gap-2 pt-2">
        <button
          type="button"
          onClick={editTarget ? closeEditModal : closeCreateModal}
          className="px-4 py-2 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 transition-colors"
        >
          Cancel
        </button>
        <button
          type="button"
          onClick={onSubmit}
          disabled={pending}
          className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 disabled:opacity-50 transition-colors"
        >
          {pending ? "Saving..." : submitLabel}
        </button>
      </div>
    </div>
  );

  return (
    <div className="h-full overflow-y-auto">
      <div className="px-6 xl:px-12 2xl:px-16 py-8">
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-lg font-semibold text-gray-900">Hypervisors</h2>
          <button
            onClick={() => setShowCreate(true)}
            className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 transition-colors"
          >
            Register Hypervisor
          </button>
        </div>

        <div className="bg-white rounded-lg border border-gray-200 overflow-hidden">
          <LoadErrorNotice what="hypervisors" query={hypervisorsQuery} isEmpty={noItems} className="m-4" />
          {state === "loading" ? (
            <p className="text-sm text-gray-500 px-4 py-4">Loading hypervisors...</p>
          ) : state === "error" ? (
            <LoadError
              what="hypervisors"
              error={hypervisorsQuery.error}
              onRetry={() => void hypervisorsQuery.refetch()}
              retrying={hypervisorsQuery.isFetching}
              className="m-4"
            />
          ) : state === "empty" ? (
            <p className="text-sm text-gray-500 px-4 py-4">No hypervisors found</p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[800px] text-sm text-left">
                <thead className="bg-gray-50 text-gray-600 uppercase text-xs">
                  <tr>
                    <th className="px-4 py-3">Name</th>
                    <th className="px-4 py-3">Type</th>
                    <th className="px-4 py-3">Endpoint</th>
                    <th className="px-4 py-3">Secret</th>
                    <th className="px-4 py-3">Bookable by</th>
                    <th className="px-4 py-3">Enabled</th>
                    <th className="px-4 py-3">Date</th>
                    <th className="px-4 py-3">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-100">
                  {hypervisors.map((h) => (
                    <tr key={h.id} className="hover:bg-gray-50">
                      <td className="px-4 py-3 font-medium text-gray-900">{h.name}</td>
                      <td className="px-4 py-3 text-gray-600">{h.hypervisor_type}</td>
                      <td className="px-4 py-3 text-gray-600 font-mono text-xs">{h.endpoint}</td>
                      <td className="px-4 py-3 text-gray-600">
                        <NameOrWords
                          label={secretLabel(h.secret_id, secretsQuery)}
                          kind="Secret"
                          id={h.secret_id}
                          warning={secretIsOrphaned(h.secret_id)}
                        />
                      </td>
                      <td className="px-4 py-3 text-gray-600">
                        {h.device_group_id ? (
                          <NameOrWords
                            label={groupLabel(h.device_group_id, deviceGroupsQuery)}
                            kind="Device group"
                            id={h.device_group_id}
                          />
                        ) : (
                          "Admins only"
                        )}
                      </td>
                      <td className="px-4 py-3 text-gray-600">{h.enabled ? "Yes" : "No"}</td>
                      <td className="px-4 py-3 text-gray-500">
                        {new Date(h.created_at).toLocaleDateString()}
                      </td>
                      <td className="px-4 py-3">
                        <div className="flex gap-2">
                          <button
                            {...listRead.hold(() => openEditModal(h))}
                            className={`text-xs text-blue-600 hover:text-blue-800 ${HELD_CONTROL_CLASS}`}
                          >
                            Edit
                          </button>
                          <button
                            {...listRead.hold(() => setDeleteTarget(h))}
                            className={`text-xs text-red-600 hover:text-red-800 ${HELD_CONTROL_CLASS}`}
                          >
                            Delete
                          </button>
                        </div>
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

      {/* One Modal shared by create and edit: rendering two Modal instances
          simultaneously would mount the form (with fixed input ids) twice in
          the DOM at once, since Modal always renders its children and only
          toggles visibility imperatively via showModal()/close(). */}
      <Modal
        open={showCreate || !!editTarget}
        onClose={editTarget ? closeEditModal : closeCreateModal}
        title={editTarget ? "Edit Hypervisor" : "Register Hypervisor"}
        className="max-w-md"
      >
        {editTarget
          ? renderForm(handleUpdate, "Save", updateHypervisor.isPending)
          : renderForm(handleCreate, "Register", createHypervisor.isPending)}
      </Modal>

      <ConfirmDialog
        open={!!deleteTarget}
        title="Delete Hypervisor"
        description={
          <>
            Delete &quot;
            {deleteTarget && <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(deleteTarget.name)}</bdi>}
            &quot;? This cannot be undone. Deletion will fail if templates reference it.
          </>
        }
        confirmLabel="Delete"
        destructive
        onConfirm={handleDelete}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  );
}
