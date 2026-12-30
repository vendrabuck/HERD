import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import toast from "react-hot-toast";
import { useQueryClient } from "@tanstack/react-query";
import { usePaginatedTemplates, useDeleteTemplate, useCreateTemplate } from "@/api/templates";
import { useAuthStore } from "@/stores/authStore";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { copyName } from "@/lib/copyName";
import { loadState, noItems } from "@/lib/loadState";
import { isAdminRole } from "@/lib/roles";
import { ROW_PRIMARY_CONTROL_CLASS, rowClick } from "@/lib/rowNavigation";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { Pagination } from "@/components/ui/Pagination";
import { BulkImportExport } from "@/components/ui/BulkImportExport";
import { exportTemplates, importTemplates } from "@/api/bulk";
import type { DeviceTemplate } from "@/types/template.types";
import { answerLostText, toastWriteFailure } from "@/lib/removalOutcome";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import { HELD_CONTROL_CLASS, useReadAfterAction } from "@/hooks/useReadAfterAction";

const COPY_ANSWER_LOST_TEXT = answerLostText("the copy may have been created");

function fieldCount(template: DeviceTemplate): number {
  return template.sections.reduce((sum, s) => sum + (s.fields?.length ?? 0), 0);
}

function CopyIcon() {
  return (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" className="w-4 h-4">
      <path d="M7 3.5A1.5 1.5 0 0 1 8.5 2h3.879a1.5 1.5 0 0 1 1.06.44l3.122 3.12A1.5 1.5 0 0 1 17 6.622V12.5a1.5 1.5 0 0 1-1.5 1.5h-1v-3.379a3 3 0 0 0-.879-2.121L10.5 5.379A3 3 0 0 0 8.379 4.5H7v-1Z" />
      <path d="M4.5 6A1.5 1.5 0 0 0 3 7.5v9A1.5 1.5 0 0 0 4.5 18h7a1.5 1.5 0 0 0 1.5-1.5v-5.879a1.5 1.5 0 0 0-.44-1.06L9.44 6.439A1.5 1.5 0 0 0 8.378 6H4.5Z" />
    </svg>
  );
}

const TYPE_FILTER_OPTIONS = [
  { label: "All", value: "" },
  { label: "Device", value: "device" },
  { label: "Port", value: "port" },
  { label: "Dynamic", value: "dynamic" },
];

const DELETE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the template may have been deleted. Check the list before trying again.";

export function TemplatesPage() {
  const navigate = useNavigate();
  const [typeFilter, setTypeFilter] = useState("");
  const [skip, setSkip] = useState(0);
  const limit = 50;
  const templatesQuery = usePaginatedTemplates(typeFilter || undefined, skip, limit);
  // A removal reads the list again without waiting for that read (issue
  // #1799), so the rows' actions are held until it lands or fails, also
  // across leaving the page and coming back (useReadAfterAction): a row the
  // server already took is never acted on again from the old list.
  const listRead = useReadAfterAction(templatesQuery, ["templates"]);
  const { data } = templatesQuery;
  const state = loadState(templatesQuery, noItems);
  const templates = data?.items ?? [];
  const total = data?.total ?? 0;
  const deleteTemplate = useDeleteTemplate();
  const createTemplate = useCreateTemplate();
  const user = useAuthStore((s) => s.user);
  const isAdmin = isAdminRole(user?.role);
  const queryClient = useQueryClient();

  const [deleteTarget, setDeleteTarget] = useState<DeviceTemplate | null>(null);

  const handleTypeFilterChange = (value: string) => {
    setTypeFilter(value);
    setSkip(0);
  };

  const handleCopy = async (t: DeviceTemplate) => {
    try {
      // Carry every creatable field through so the copy round-trips the backend
      // validators: dynamic templates require driver_id AND hypervisor_id, device
      // templates require driver_id plus vendor/model (issue #473). hypervisor_id
      // and driver_id are null on the types they do not apply to, which the
      // backend accepts (only a non-null value is type-checked).
      await createTemplate.mutateAsync({
        name: copyName(t.name),
        template_type: t.template_type as "device" | "port" | "dynamic",
        driver_id: t.driver_id,
        hypervisor_id: t.hypervisor_id,
        exclusive: t.exclusive,
        icon: t.icon ?? undefined,
        description: t.description ?? undefined,
        vendor: t.vendor,
        model: t.model,
        part_number: t.part_number,
        poll_interval_seconds: t.poll_interval_seconds,
        sections: JSON.parse(JSON.stringify(t.sections)),
      });
      toast.success("Template duplicated");
    } catch (err: unknown) {
      toastWriteFailure(err, COPY_ANSWER_LOST_TEXT, "Failed to duplicate template");
    }
  };

  const handleDelete = async () => {
    if (!deleteTarget) return;
    try {
      await deleteTemplate.mutateAsync(deleteTarget.id);
      listRead.succeeded();
      toast.success("Template deleted");
    } catch (err: unknown) {
      toastWriteFailure(err, DELETE_ANSWER_LOST_TEXT, "Failed to delete template");
    }
    setDeleteTarget(null);
  };

  return (
    <div className="h-full overflow-y-auto">
      <div className="px-6 xl:px-12 2xl:px-16 py-6 space-y-6">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-4">
            <h2 className="text-lg font-semibold text-gray-900">
              Templates
              {data && (
                <span className="ml-2 text-sm text-gray-400 font-normal">
                  ({total})
                </span>
              )}
            </h2>
            <select
              value={typeFilter}
              onChange={(e) => handleTypeFilterChange(e.target.value)}
              className="border border-gray-300 rounded-lg px-3 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            >
              {TYPE_FILTER_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>
          {isAdmin && (
            <div className="flex items-center gap-3">
              <BulkImportExport
                resourceLabel="templates"
                onExport={exportTemplates}
                onImport={importTemplates}
                onImported={() => queryClient.invalidateQueries({ queryKey: ["templates"] })}
              />
              <button
                onClick={() => navigate("/templates/new")}
                className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 transition-colors"
              >
                Create Template
              </button>
            </div>
          )}
        </div>

        <div className="bg-white rounded-lg border border-gray-200 overflow-hidden">
          <LoadErrorNotice what="templates" query={templatesQuery} isEmpty={noItems} className="m-4" />
          {state === "loading" && (
            <p
              role="status"
              aria-live="polite"
              className="text-sm text-gray-400 text-center py-8"
            >
              Loading templates...
            </p>
          )}
          {state === "error" && (
            <LoadError
              what="templates"
              error={templatesQuery.error}
              onRetry={() => void templatesQuery.refetch()}
              retrying={templatesQuery.isFetching}
              className="m-4"
            />
          )}
          {state === "empty" && (
            <p className="text-sm text-gray-400 text-center py-8">
              No templates found
            </p>
          )}
          {state === "loaded" && (
            <div className="overflow-x-auto">
            <table className="w-full min-w-[700px]">
              <thead>
                <tr className="border-b border-gray-200 bg-gray-50">
                  <th className="px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase">
                    Icon
                  </th>
                  <th className="px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase">
                    Name
                  </th>
                  <th className="px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase">
                    Type
                  </th>
                  <th className="px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase">
                    Description
                  </th>
                  <th className="px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase">
                    Sections
                  </th>
                  <th className="px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase">
                    Fields
                  </th>
                  {isAdmin && (
                    <th className="px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase">
                      Actions
                    </th>
                  )}
                </tr>
              </thead>
              <tbody>
                {templates.map((t) => (
                  <tr
                    key={t.id}
                    className="border-b border-gray-100 hover:bg-gray-50 cursor-pointer"
                    onClick={rowClick(() => navigate(`/templates/${t.id}`))}
                  >
                    <td className="px-4 py-2">
                      {t.icon ? (
                        <img
                          src={t.icon}
                          alt={t.name}
                          className="w-8 h-8 object-contain rounded"
                        />
                      ) : (
                        <span className="inline-block w-8 h-8 bg-gray-200 rounded" />
                      )}
                    </td>
                    <td className="px-4 py-2 text-sm font-medium text-gray-900">
                      <Link to={`/templates/${t.id}`} className={ROW_PRIMARY_CONTROL_CLASS}>
                        {t.name}
                      </Link>
                    </td>
                    <td className="px-4 py-2 text-sm text-gray-500 capitalize">
                      {t.template_type}
                    </td>
                    <td className="px-4 py-2 text-sm text-gray-500">
                      {t.description ?? "-"}
                    </td>
                    <td className="px-4 py-2 text-sm text-gray-600">
                      {t.sections.length}
                    </td>
                    <td className="px-4 py-2 text-sm text-gray-600">
                      {fieldCount(t)}
                    </td>
                    {isAdmin && (
                      <td className="px-4 py-2 flex items-center gap-2">
                        <button
                          onClick={(e) => {
                            e.stopPropagation();
                            handleCopy(t);
                          }}
                          title="Duplicate template"
                          className="text-gray-400 hover:text-blue-600 transition-colors"
                        >
                          <CopyIcon />
                        </button>
                        <button
                          {...listRead.hold((e) => {
                            e.stopPropagation();
                            setDeleteTarget(t);
                          })}
                          className={`text-sm text-red-500 hover:text-red-700 ${HELD_CONTROL_CLASS}`}
                        >
                          Delete
                        </button>
                      </td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
            </div>
          )}
          <Pagination total={total} skip={skip} limit={limit} onPageChange={setSkip} />
        </div>
      </div>

      <ConfirmDialog
        open={!!deleteTarget}
        title="Delete Template"
        description={
          <>
            Delete &quot;
            {deleteTarget && <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(deleteTarget.name)}</bdi>}
            &quot;? This cannot be undone. Templates with existing devices cannot be deleted.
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
