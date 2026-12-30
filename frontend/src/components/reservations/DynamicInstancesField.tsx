import type { Dispatch, SetStateAction } from "react";
import { ReadFailure, type FailableQuery } from "@/components/ui/ReadFailure";
import { clampCount, MAX_DYNAMIC_REQUESTS, type DynamicEntry } from "@/lib/dynamicEntries";
import { isList, loadState, noEntries } from "@/lib/loadState";
import { templateLabel } from "@/lib/nameLabels";
import { isAdminRole } from "@/lib/roles";
import { useAuthStore } from "@/stores/authStore";
import type { DeviceTemplate } from "@/types/template.types";

/** The create dialog's Dynamic instances block: rows of template and count (DYN-UI-1). */
export function DynamicInstancesField({
  entries: dynamicEntries,
  onChange: setDynamicEntries,
  templatesQuery: dynamicTemplatesQuery,
  overCap,
}: {
  entries: DynamicEntry[];
  onChange: Dispatch<SetStateAction<DynamicEntry[]>>;
  templatesQuery: FailableQuery<DeviceTemplate[]>;
  overCap: boolean;
}) {
  const dynamicTemplatesState = loadState(dynamicTemplatesQuery, noEntries);
  const dynamicTemplates =
    dynamicTemplatesState === "loaded" ? (dynamicTemplatesQuery.data ?? []) : [];
  const isAdmin = isAdminRole(useAuthStore((s) => s.user?.role));

  const addEntry = () => {
    if (dynamicTemplates.length === 0) return;
    setDynamicEntries((entries) => [...entries, { templateId: dynamicTemplates[0].id, count: 1 }]);
  };

  const updateEntry = (index: number, patch: Partial<DynamicEntry>) => {
    setDynamicEntries((entries) =>
      entries.map((entry, i) => (i === index ? { ...entry, ...patch } : entry)),
    );
  };

  const removeEntry = (index: number) => {
    setDynamicEntries((entries) => entries.filter((_, i) => i !== index));
  };

  return (
    <div>
      <p className="block text-sm font-medium text-gray-700 mb-1">Dynamic instances</p>
      {dynamicEntries.length === 0 && (
        <p className="text-xs text-gray-500 mb-2">
          Book hypervisor-backed instances from a dynamic template.
        </p>
      )}
      <div className="space-y-2">
        {dynamicEntries.map((entry, i) => (
          <div key={i} className="flex items-center gap-2">
            <select
              aria-label={`Dynamic template ${i + 1}`}
              value={entry.templateId}
              onChange={(e) => updateEntry(i, { templateId: e.target.value })}
              className="flex-1 border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            >
              {/* An entry the canvas brought is shown as itself, also while the
                  list is out, after it failed, and when the list lacks it. */}
              {!dynamicTemplates.some((t) => t.id === entry.templateId) && (
                <option value={entry.templateId}>
                  {templateLabel(entry.templateId, dynamicTemplatesQuery, isAdmin).text}
                </option>
              )}
              {dynamicTemplates.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.name}
                </option>
              ))}
            </select>
            <input
              aria-label={`Instance count ${i + 1}`}
              type="number"
              min={1}
              max={MAX_DYNAMIC_REQUESTS}
              value={entry.count}
              onChange={(e) => updateEntry(i, { count: clampCount(e.target.valueAsNumber) })}
              className="w-20 border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
            <button
              type="button"
              aria-label={`Remove dynamic request ${i + 1}`}
              onClick={() => removeEntry(i)}
              className="text-xs text-red-600 hover:text-red-800 px-2 py-1 rounded hover:bg-red-50"
            >
              Remove
            </button>
          </div>
        ))}
      </div>
      <button
        type="button"
        onClick={addEntry}
        disabled={dynamicTemplates.length === 0}
        className="mt-2 text-sm font-medium text-blue-600 hover:text-blue-800 disabled:opacity-50 disabled:cursor-not-allowed"
      >
        Add dynamic instance
      </button>
      {dynamicTemplatesState === "loading" && (
        <p className="text-xs text-gray-400 mt-1">Loading dynamic templates...</p>
      )}
      {dynamicTemplatesState === "empty" && (
        <p className="text-xs text-gray-400 mt-1">No dynamic templates available</p>
      )}
      <ReadFailure
        what="dynamic templates"
        query={dynamicTemplatesQuery}
        isValid={isList}
        compact
        className="mt-1"
      />
      {overCap && (
        <p role="alert" className="text-xs text-red-600 mt-1">
          A reservation can include at most {MAX_DYNAMIC_REQUESTS} dynamic instances
        </p>
      )}
    </div>
  );
}
