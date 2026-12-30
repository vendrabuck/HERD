import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import {
  useTopologyTemplates,
  useDeleteTopologyTemplate,
  useTopologyTemplate,
  useInstantiateTemplate,
} from "@/api/topologyTemplates";
import type { TopologyTemplate } from "@/api/topologyTemplates";
import { useAllDevices } from "@/api/inventory";
import { useAuthStore } from "@/stores/authStore";
import { isAdminRole } from "@/lib/roles";
import { Modal } from "@/components/ui/Modal";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { Pagination } from "@/components/ui/Pagination";
import toast from "react-hot-toast";
import { answerLostText, toastWriteFailure } from "@/lib/removalOutcome";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { loadState, noItems } from "@/lib/loadState";
import { ownValue } from "@/lib/ownValue";
import { BREAK_ANYWHERE_CLASS, containedText, isolated } from "@/lib/operatorText";
import {
  BACK_TO_TOPOLOGIES_LABEL,
  NO_TOPOLOGY_TEMPLATES_LEAD,
  NO_TOPOLOGY_TEMPLATES_LINK,
  NO_TOPOLOGY_TEMPLATES_REST,
  TOPOLOGIES_PATH,
} from "@/lib/topologyTemplateLinks";
import { HELD_CONTROL_CLASS, useReadAfterAction, type ReadAfterAction } from "@/hooks/useReadAfterAction";

const CREATE_ANSWER_LOST_TEXT = answerLostText("the topology may have been created", "the Topologies page");

const DELETE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the template may have been deleted. Check the list before trying again.";

export function TopologyTemplatesPage() {
  const user = useAuthStore((s) => s.user);
  const isAdmin = isAdminRole(user?.role);
  const navigate = useNavigate();

  const [skip, setSkip] = useState(0);
  const limit = 50;
  const templatesQuery = useTopologyTemplates(skip, limit);
  // A removal reads the list again without waiting for that read (issue
  // #1799), so the rows' actions are held until it lands or fails, also
  // across leaving the page and coming back (useReadAfterAction): a row the
  // server already took is never acted on again from the old list.
  const listRead = useReadAfterAction(templatesQuery, ["topology-templates"]);
  const { data } = templatesQuery;
  const state = loadState(templatesQuery, noItems);
  const templates = data?.items ?? [];
  const total = data?.total ?? 0;

  const deleteTemplate = useDeleteTopologyTemplate();
  const [deleteId, setDeleteId] = useState<string | null>(null);
  const [useTemplateId, setUseTemplateId] = useState<string | null>(null);

  // A refused or failed delete is shown and handled here, so the promise
  // `ConfirmDialog` waits on always fulfils; the dialog closes either way.
  const handleDelete = async () => {
    if (!deleteId) return;
    try {
      await deleteTemplate.mutateAsync(deleteId);
      listRead.succeeded();
    } catch (err: unknown) {
      toastWriteFailure(err, DELETE_ANSWER_LOST_TEXT, "Failed to delete template");
    }
    setDeleteId(null);
  };

  return (
    <div className="h-full overflow-y-auto">
      <div className="max-w-6xl mx-auto px-6 py-6">
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-lg font-semibold text-gray-900">
            Topology Templates
            {data && <span className="ml-2 text-sm text-gray-400 font-normal">({total})</span>}
          </h2>
          {/* Issue #1328: the way back to the page that links here. */}
          <Link
            to={TOPOLOGIES_PATH}
            className="px-3 py-1.5 text-sm font-medium text-gray-700 bg-gray-100 hover:bg-gray-200 rounded-lg transition-colors"
          >
            {BACK_TO_TOPOLOGIES_LABEL}
          </Link>
        </div>

        <div className="bg-white rounded-lg border border-gray-200 overflow-hidden">
          <LoadErrorNotice what="topology templates" query={templatesQuery} isEmpty={noItems} className="m-4" />
          {state === "loading" && (
            <p role="status" className="text-sm text-gray-400 text-center py-8">
              Loading templates...
            </p>
          )}
          {state === "error" && (
            <LoadError
              what="topology templates"
              error={templatesQuery.error}
              onRetry={() => void templatesQuery.refetch()}
              retrying={templatesQuery.isFetching}
              className="m-4"
            />
          )}
          {state === "empty" && (
            <p data-testid="topology-templates-empty" className="text-sm text-gray-400 text-center py-8 px-4">
              {NO_TOPOLOGY_TEMPLATES_LEAD}{" "}
              <Link to={TOPOLOGIES_PATH} className="text-blue-600 hover:underline">
                {NO_TOPOLOGY_TEMPLATES_LINK}
              </Link>{" "}
              {NO_TOPOLOGY_TEMPLATES_REST}
            </p>
          )}
          {state === "loaded" && (
            <table className="w-full">
              <thead>
                <tr className="border-b border-gray-200 bg-gray-50">
                  <th className="px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase">Name</th>
                  <th className="px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase">Owner</th>
                  <th className="px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase">Description</th>
                  <th className="px-4 py-2 text-right"></th>
                </tr>
              </thead>
              <tbody>
                {templates.map((t) => (
                  <TemplateRow
                    key={t.id}
                    t={t}
                    canManage={isAdmin || t.created_by === user?.id}
                    onUse={() => setUseTemplateId(t.id)}
                    deleteHold={listRead.hold(() => setDeleteId(t.id))}
                  />
                ))}
              </tbody>
            </table>
          )}
          <Pagination total={total} skip={skip} limit={limit} onPageChange={setSkip} />
        </div>

        <ConfirmDialog
          open={!!deleteId}
          title="Delete template?"
          description="This permanently deletes the template definition. Existing topologies are unaffected."
          confirmLabel="Delete"
          destructive
          onConfirm={handleDelete}
          onCancel={() => setDeleteId(null)}
        />

        {useTemplateId && (
          <InstantiateTemplateDialog
            templateId={useTemplateId}
            onClose={() => setUseTemplateId(null)}
            onCreated={(topologyId) => {
              setUseTemplateId(null);
              navigate(`/topology/${topologyId}`);
            }}
          />
        )}
      </div>
    </div>
  );
}

function TemplateRow({
  t,
  canManage,
  onUse,
  deleteHold,
}: {
  t: TopologyTemplate;
  canManage: boolean;
  onUse: () => void;
  /** Delete's click and its held state (`useReadAfterAction`'s `hold`). */
  deleteHold: ReturnType<ReadAfterAction["hold"]>;
}) {
  return (
    <tr className="border-b border-gray-100 hover:bg-gray-50">
      <td className="px-4 py-3 text-sm font-medium text-gray-900">{t.name}</td>
      <td className="px-4 py-3 text-sm text-gray-500">{t.owner_name || t.created_by.slice(0, 8)}</td>
      <td className="px-4 py-3 text-sm text-gray-500">{t.description ?? ""}</td>
      <td className="px-4 py-3 text-right">
        <div className="flex justify-end gap-1">
          <button
            type="button"
            onClick={onUse}
            className="text-xs text-blue-600 hover:text-blue-800 px-2 py-1 rounded hover:bg-blue-50"
          >
            Use
          </button>
          {canManage && (
            <button
              type="button"
              {...deleteHold}
              className={`text-xs text-red-600 hover:text-red-800 px-2 py-1 rounded hover:bg-red-50 ${HELD_CONTROL_CLASS}`}
            >
              Delete
            </button>
          )}
        </div>
      </td>
    </tr>
  );
}

function InstantiateTemplateDialog({
  templateId,
  onClose,
  onCreated,
}: {
  templateId: string;
  onClose: () => void;
  onCreated: (topologyId: string) => void;
}) {
  const templateQuery = useTopologyTemplate(templateId);
  const { data: template } = templateQuery;
  const templateState = loadState(templateQuery);
  const devicesQuery = useAllDevices();
  const { data: devices } = devicesQuery;
  const instantiate = useInstantiateTemplate();

  const [name, setName] = useState("");
  const [assignments, setAssignments] = useState<Record<string, string>>({});

  // A stored canvas is JSON a caller wrote, so a role that is not text (a
  // number, `true`) is left out rather than reaching `isolated`; cabling,
  // which keys roles by text, then refuses the instantiate itself.
  const roles =
    template?.canvas_data?.nodes
      .map((n) => n.data?.device?.role)
      .filter((r): r is string => typeof r === "string" && r !== "") ?? [];
  const uniqueRoles = Array.from(new Set(roles));

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim()) return;
    for (const role of uniqueRoles) {
      if (!ownValue(assignments, role)) {
        // A role's name is operator text inside the toast's sentence (issue #1854).
        toast.error(`Pick a device for role ${isolated(role)}`, { className: BREAK_ANYWHERE_CLASS });
        return;
      }
    }
    try {
      const topology = await instantiate.mutateAsync({
        id: templateId,
        name: name.trim(),
        role_assignments: assignments,
      });
      onCreated(topology.id);
    } catch (err: unknown) {
      toastWriteFailure(err, CREATE_ANSWER_LOST_TEXT, "Instantiate failed");
    }
  };

  return (
    <Modal
      open
      onClose={onClose}
      title={
        template ? (
          <>
            Instantiate &quot;<bdi className={BREAK_ANYWHERE_CLASS}>{containedText(template.name)}</bdi>&quot;
          </>
        ) : (
          "Instantiate"
        )
      }
    >
      {templateState === "loading" && <p className="text-xs text-gray-400">Loading template...</p>}
      {templateState === "error" && (
        <LoadError
          what="this template"
          error={templateQuery.error}
          onRetry={() => void templateQuery.refetch()}
          retrying={templateQuery.isFetching}
        />
      )}
      {template && (
        <form onSubmit={handleSubmit}>
          <label htmlFor="instantiate-name" className="block text-sm font-medium text-gray-700 mb-1">
            New topology name
          </label>
          <input
            id="instantiate-name"
            type="text"
            value={name}
            onChange={(e) => setName(e.target.value)}
            autoFocus
            className="w-full px-3 py-2 border border-gray-300 rounded text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
          />

          <div className="mt-4 space-y-2">
            <p className="text-xs font-medium text-gray-700">Role to device map</p>
            {uniqueRoles.length > 0 && loadState(devicesQuery) === "error" && (
              <LoadError
                what="devices"
                error={devicesQuery.error}
                onRetry={() => void devicesQuery.refetch()}
                retrying={devicesQuery.isFetching}
              />
            )}
            {uniqueRoles.length === 0 && (
              <p className="text-xs text-gray-500">This template has no roles to assign.</p>
            )}
            {uniqueRoles.map((role) => (
              <div key={role} className="flex items-center gap-2">
                <span className="text-xs text-gray-700 w-32 truncate">{role}</span>
                <select
                  value={ownValue(assignments, role) ?? ""}
                  onChange={(e) =>
                    setAssignments({ ...assignments, [role]: e.target.value })
                  }
                  className="flex-1 px-2 py-1 border border-gray-300 rounded text-xs"
                >
                  <option value="">Select a device...</option>
                  {(devices ?? []).map((d) => (
                    // An option's label takes text only: the device's and its
                    // template's names go through `isolated`, the value stays
                    // the id (issue #1854).
                    <option key={d.id} value={d.id}>
                      {isolated(d.name)} ({d.template_name ? isolated(d.template_name) : "?"})
                    </option>
                  ))}
                </select>
              </div>
            ))}
          </div>

          <div className="flex justify-end gap-2 mt-4">
            <button
              type="button"
              onClick={onClose}
              className="px-4 py-2 text-sm text-gray-600 hover:text-gray-800"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={!name.trim() || instantiate.isPending}
              className="px-4 py-2 bg-blue-600 text-white text-sm rounded hover:bg-blue-700 disabled:opacity-50"
            >
              {instantiate.isPending ? "Creating..." : "Create"}
            </button>
          </div>
        </form>
      )}
    </Modal>
  );
}
