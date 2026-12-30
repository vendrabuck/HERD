import { useState, useDeferredValue, useEffect, useId, useMemo, useRef } from "react";
import { Plus, type LucideIcon } from "lucide-react";
import { useAllDevices } from "@/api/inventory";
import { useTemplates } from "@/api/templates";
import { NETWORK_ELEMENT_TYPES } from "@/lib/networkElements";
import type { Device, TopologyType } from "@/types/device.types";
import type { DeviceTemplate } from "@/types/template.types";
import type { NetworkElementType } from "@/types/topology.types";
import { ADD_TO_CANVAS_HINT, addToCanvasLabel, type CanvasAddRequest } from "@/lib/canvasAdd";
import { isAdminRole } from "@/lib/roles";
import { useAuthStore } from "@/stores/authStore";
import { ReadFailure, UnreadChoicesOption } from "@/components/ui/ReadFailure";
import { isList, loadState, noEntries } from "@/lib/loadState";
import { NoDevicesMessage } from "@/components/devices/NoDevicesMessage";
import { OwnerAccessNotice } from "@/components/devices/OwnerDeviceAccess";
import {
  NO_OWNER_JUDGEMENT,
  ownerCannotSeeText,
  type OwnerDeviceAccess,
} from "@/lib/ownerDeviceAccess";
import {
  ALL_MATCHING_ON_CANVAS_TEXT,
  ALL_ON_CANVAS_TEXT,
  NO_FILTER_MATCH_TEXT,
} from "@/lib/deviceEmptyState";

interface AddProps {
  // Absent: the canvas is read-only, and no add button renders at all.
  onAdd?: () => void;
  // True while the canvas is not ready to take a node.
  disabled?: boolean;
}

function AddToCanvasButton({
  name,
  onAdd,
  disabled,
  unavailableReason,
  index,
}: AddProps & { name: string; unavailableReason?: string; index?: number }) {
  const reasonId = useId();
  if (!onAdd) return null;
  const blocked = Boolean(unavailableReason);
  return (
    <>
      <button
        type="button"
        data-add-to-canvas={index}
        onClick={() => {
          if (!blocked) onAdd();
        }}
        disabled={disabled}
        aria-disabled={blocked || undefined}
        aria-describedby={blocked ? reasonId : undefined}
        aria-label={addToCanvasLabel(name)}
        title={blocked ? unavailableReason : "Add to canvas"}
        className="shrink-0 inline-flex items-center justify-center w-6 h-6 rounded text-gray-600 hover:text-blue-700 hover:bg-white cursor-pointer transition-colors focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-blue-600 disabled:opacity-40 disabled:cursor-not-allowed aria-disabled:opacity-40 aria-disabled:cursor-not-allowed"
      >
        <Plus className="w-4 h-4" aria-hidden="true" />
      </button>
      {blocked && (
        <span id={reasonId} className="sr-only">
          {unavailableReason}
        </span>
      )}
    </>
  );
}

function TemplateIcon({ device }: { device: Device }) {
  if (device.template_icon) {
    return (
      <img
        src={device.template_icon}
        alt={device.template_name ?? ""}
        className="w-5 h-5 object-contain"
      />
    );
  }
  return <span className="inline-block w-5 h-5 bg-gray-300 rounded" />;
}

function DeviceCard({
  device,
  ownerReason,
  onAdd,
  disabled,
  index,
}: { device: Device; ownerReason?: string; index: number } & AddProps) {
  // The owner's reason stands before the status (issue #2169): a device the
  // reservation's owner cannot see stays refused once it is available.
  const unavailableReason =
    ownerReason ?? (device.status === "AVAILABLE" ? undefined : `Not available: ${device.status}`);
  const canAdd = unavailableReason === undefined;

  const onDragStart = (e: React.DragEvent) => {
    if (!canAdd) {
      e.preventDefault();
      return;
    }
    e.dataTransfer.setData("application/herd-device", JSON.stringify(device));
    e.dataTransfer.effectAllowed = "copy";
  };

  const topologyColor =
    device.topology_type === "PHYSICAL"
      ? "border-blue-300 bg-blue-50"
      : "border-purple-300 bg-purple-50";

  return (
    <div
      draggable={canAdd}
      onDragStart={onDragStart}
      className={`
        flex items-center gap-2 p-2 rounded border cursor-grab active:cursor-grabbing
        hover:shadow-sm transition-shadow select-none
        ${topologyColor}
        ${canAdd ? "" : "opacity-50 cursor-not-allowed"}
      `}
      title={unavailableReason ?? "Drag onto canvas"}
    >
      <TemplateIcon device={device} />
      <div className="flex-1 min-w-0">
        <p className="text-sm font-medium truncate">{device.name}</p>
        <p className="text-xs text-gray-500 truncate">{device.template_name ?? "No template"}</p>
      </div>
      <span
        className={`text-xs px-1 py-0.5 rounded shrink-0 ${
          device.topology_type === "PHYSICAL"
            ? "bg-blue-200 text-blue-800"
            : "bg-purple-200 text-purple-800"
        }`}
      >
        {device.topology_type === "PHYSICAL" ? "PHY" : "CLD"}
      </span>
      {/* Issue #1323: the keyboard way to do what the drag does. An
          unavailable device refuses the add the way it refuses the drag,
          and says why to assistive technology (aria-disabled keeps it
          focusable so the reason is reachable). */}
      <AddToCanvasButton
        name={device.name}
        onAdd={onAdd}
        disabled={disabled}
        index={index}
        unavailableReason={unavailableReason}
      />
    </div>
  );
}

function DynamicTemplateCard({ template, onAdd, disabled }: { template: DeviceTemplate } & AddProps) {
  const onDragStart = (e: React.DragEvent) => {
    e.dataTransfer.setData(
      "application/herd-dynamic-template",
      JSON.stringify({ id: template.id, name: template.name, icon: template.icon }),
    );
    e.dataTransfer.effectAllowed = "copy";
  };

  return (
    <div
      draggable
      onDragStart={onDragStart}
      className="flex items-center gap-2 p-2 rounded border border-dashed border-purple-300 bg-purple-50 cursor-grab active:cursor-grabbing hover:shadow-sm transition-shadow select-none"
      title="Drag onto canvas"
    >
      {template.icon ? (
        <img src={template.icon} alt={template.name} className="w-5 h-5 object-contain" />
      ) : (
        <span className="inline-block w-5 h-5 bg-gray-300 rounded" />
      )}
      <div className="flex-1 min-w-0">
        <p className="text-sm font-medium truncate">{template.name}</p>
        <p className="text-xs text-gray-500 truncate">Hypervisor-backed</p>
      </div>
      <span className="text-xs px-1 py-0.5 rounded shrink-0 bg-purple-200 text-purple-800">DYN</span>
      <AddToCanvasButton name={template.name} onAdd={onAdd} disabled={disabled} />
    </div>
  );
}

function NetworkElementCard({
  type,
  label,
  icon: Icon,
  onAdd,
  disabled,
}: {
  type: NetworkElementType;
  label: string;
  icon: LucideIcon;
} & AddProps) {
  const onDragStart = (e: React.DragEvent) => {
    e.dataTransfer.setData(
      "application/herd-network-element",
      JSON.stringify({ element_type: type, label }),
    );
    e.dataTransfer.effectAllowed = "copy";
  };

  return (
    <div
      draggable
      onDragStart={onDragStart}
      className="flex items-center gap-2 p-2 rounded border border-dashed border-gray-300 bg-gray-50 cursor-grab active:cursor-grabbing hover:shadow-sm transition-shadow select-none"
      title="Drag onto canvas"
    >
      <span className="inline-flex items-center justify-center w-5 h-5 rounded bg-gray-200 text-gray-600 shrink-0">
        <Icon className="w-3.5 h-3.5" />
      </span>
      <div className="flex-1 min-w-0">
        <p className="text-sm font-medium truncate">{label}</p>
        <p className="text-xs text-gray-500 truncate">Reachability hub</p>
      </div>
      <AddToCanvasButton name={label} onAdd={onAdd} disabled={disabled} />
    </div>
  );
}

function ChevronIcon({ expanded }: { expanded: boolean }) {
  return (
    <svg
      className={`w-4 h-4 text-gray-400 transition-transform ${expanded ? "rotate-90" : ""}`}
      fill="none"
      viewBox="0 0 24 24"
      stroke="currentColor"
      strokeWidth={2}
    >
      <path strokeLinecap="round" strokeLinejoin="round" d="M9 5l7 7-7 7" />
    </svg>
  );
}

/**
 * Why a device list with no card to show is empty (issue #1334), given the
 * server's answer for the current search and filters:
 * - `none`: the answer is empty and no search or filter was sent, so the
 *   viewer has no device of this kind at all (the role decides the copy);
 * - `onCanvas`: every device in the answer is already on the canvas;
 * - `filter`: a search or filter sent with the request matched nothing, or the
 *   "Show reserved resources" toggle hides what the canvas does not.
 */
function emptyReason(
  devices: Device[],
  canvasIdSet: Set<string>,
  hasActiveFilter: boolean,
): "none" | "onCanvas" | "filter" {
  if (devices.length === 0) return hasActiveFilter ? "filter" : "none";
  if (devices.every((device) => canvasIdSet.has(device.id))) return "onCanvas";
  return "filter";
}

interface EquipmentBrowserProps {
  canvasDeviceIds?: string[];
  // Issue #1323: places a row's item on the canvas without a drag, and says
  // whether the canvas took it. Absent (a read-only canvas), no row offers an
  // add button.
  onAddToCanvas?: (request: CanvasAddRequest) => boolean;
  // True while the canvas cannot take a node yet: every add button is disabled.
  addDisabled?: boolean;
  // Issue #2169: in live edit, which devices the reservation's owner cannot see,
  // so an admin's save would refuse them. Absent outside live edit.
  ownerAccess?: OwnerDeviceAccess;
}

/** The dynamic templates: hypervisor-backed, no physical device. Absent when the list
 * was read and holds none; a list that could not be read says so. */
function DynamicTemplatesSection({
  onAddToCanvas,
  addDisabled,
}: Pick<EquipmentBrowserProps, "onAddToCanvas" | "addDisabled">) {
  const [showDynamic, setShowDynamic] = useState(true);
  // Separate query on purpose: the device list's dut_only shape stays untouched.
  const dynamicTemplatesQuery = useTemplates("dynamic");
  const dynamicTemplates =
    loadState(dynamicTemplatesQuery, noEntries) === "loaded" ? dynamicTemplatesQuery.data : undefined;
  return (
    <>
      <ReadFailure what="dynamic templates" query={dynamicTemplatesQuery} isValid={isList} compact className="m-2 shrink-0" />
      {dynamicTemplates && (
        <div className="border-t border-gray-200 bg-white">
          <button
            type="button"
            onClick={() => setShowDynamic((v) => !v)}
            aria-expanded={showDynamic}
            className="w-full flex items-center justify-between px-3 py-2 text-xs font-semibold text-gray-700 hover:bg-gray-50 transition-colors"
          >
            Dynamic templates ({dynamicTemplates.length})
            <ChevronIcon expanded={showDynamic} />
          </button>
          {showDynamic && (
            <div className="px-2 pb-2 space-y-1.5 max-h-40 overflow-y-auto">
              {dynamicTemplates.map((t) => (
                <DynamicTemplateCard
                  key={t.id}
                  template={t}
                  onAdd={
                    onAddToCanvas
                      ? () =>
                          onAddToCanvas({
                            kind: "dynamicTemplate",
                            template: { id: t.id, name: t.name, icon: t.icon },
                          })
                      : undefined
                  }
                  disabled={addDisabled}
                />
              ))}
            </div>
          )}
        </div>
      )}
    </>
  );
}

export function EquipmentBrowser({
  canvasDeviceIds = [],
  onAddToCanvas,
  addDisabled = false,
  ownerAccess = NO_OWNER_JUDGEMENT,
}: EquipmentBrowserProps) {
  const [templateFilter, setTemplateFilter] = useState("");
  const [topoFilter, setTopoFilter] = useState<TopologyType | "">("");
  const [search, setSearch] = useState("");
  const [showReserved, setShowReserved] = useState(true);
  const [showNetworkElements, setShowNetworkElements] = useState(true);
  const deferredSearch = useDeferredValue(search);
  const isAdmin = isAdminRole(useAuthStore((s) => s.user?.role));

  const templatesQuery = useTemplates("device");
  const templates = loadState(templatesQuery, undefined, isList) === "loaded" ? templatesQuery.data : undefined;
  const deviceSearch = deferredSearch.trim();
  const devicesQuery = useAllDevices({
    template_id: templateFilter || undefined,
    topology_type: topoFilter || undefined,
    dut_only: true,
    search: deviceSearch || undefined,
  });
  const { data: devices } = devicesQuery;

  const canvasIdSet = useMemo(() => new Set(canvasDeviceIds), [canvasDeviceIds]);

  // Distinguish "inventory is genuinely empty" from "a filter matched nothing".
  // deferredSearch mirrors the value the device query actually ran with.
  const hasActiveFilter =
    Boolean(templateFilter) || Boolean(topoFilter) || deviceSearch.length > 0;

  const filteredDevices = useMemo(() => {
    if (!devices) return [];

    return devices.filter((device) => {
      if (canvasIdSet.has(device.id)) return false;
      if (!showReserved && device.exclusive && device.status === "RESERVED") {
        return false;
      }
      return true;
    });
  }, [devices, canvasIdSet, showReserved]);

  // Why the list shows no card (issue #1334); read only once the answer is in
  // and nothing is left to show.
  const paletteEmptyReason = emptyReason(devices ?? [], canvasIdSet, hasActiveFilter);

  // Issue #1323: a device the add button placed leaves this list (the canvas
  // hides it, TOPO-UI-3), and the button that had focus goes with it. Focus
  // moves to the add button now at the same position (the next row), the last
  // one when the list got shorter than that, or the search field when the
  // list is empty, so a keyboard user can keep adding without starting over.
  const listRef = useRef<HTMLDivElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const pendingFocusRef = useRef<{ deviceId: string; index: number } | null>(null);
  useEffect(() => {
    const pending = pendingFocusRef.current;
    if (!pending) return;
    if (filteredDevices.some((d) => d.id === pending.deviceId)) return;
    pendingFocusRef.current = null;
    const buttons = listRef.current?.querySelectorAll<HTMLButtonElement>("button[data-add-to-canvas]") ?? [];
    const next = buttons[Math.min(pending.index, buttons.length - 1)];
    (next ?? searchRef.current)?.focus();
  }, [filteredDevices]);

  const addDevice = (device: Device, index: number) => {
    if (!onAddToCanvas) return;
    if (onAddToCanvas({ kind: "device", device })) {
      pendingFocusRef.current = { deviceId: device.id, index };
    }
  };

  return (
    <div className="flex flex-col w-56 max-h-[70vh] bg-gray-50 rounded-lg overflow-hidden">
      {/* Header */}
      <div className="px-3 py-3 border-b border-gray-200 bg-white">
        <h2 className="text-sm font-semibold text-gray-800 mb-2">Equipment Browser</h2>

        {/* Search */}
        <label htmlFor="eq-search" className="sr-only">Search devices</label>
        <input
          id="eq-search"
          ref={searchRef}
          type="text"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search devices..."
          className="w-full text-xs border border-gray-300 rounded px-2 py-1 mb-1.5 bg-white"
        />

        {/* Template filter */}
        <label htmlFor="eq-type-filter" className="sr-only">Template filter</label>
        <select
          id="eq-type-filter"
          value={templateFilter}
          onChange={(e) => setTemplateFilter(e.target.value)}
          className="w-full text-xs border border-gray-300 rounded px-2 py-1 mb-1.5 bg-white"
        >
          <option value="">All templates</option>
          {templates?.map((t) => (
            <option key={t.id} value={t.id}>
              {t.name}
            </option>
          ))}
          <UnreadChoicesOption query={templatesQuery} isValid={isList} />
        </select>
        <ReadFailure what="templates" query={templatesQuery} isValid={isList} compact className="mb-1.5" />

        {/* Topology filter */}
        <label htmlFor="eq-topo-filter" className="sr-only">Topology type filter</label>
        <select
          id="eq-topo-filter"
          value={topoFilter}
          onChange={(e) => setTopoFilter(e.target.value as TopologyType | "")}
          className="w-full text-xs border border-gray-300 rounded px-2 py-1 mb-1.5 bg-white"
        >
          <option value="">All lab types</option>
          <option value="PHYSICAL">Physical</option>
          <option value="CLOUD">Cloud</option>
        </select>

        {/* Show reserved toggle */}
        <label className="flex items-center gap-1.5 text-xs text-gray-600 mt-0.5">
          <input
            type="checkbox"
            checked={showReserved}
            onChange={(e) => setShowReserved(e.target.checked)}
            className="rounded border-gray-300"
          />
          Show reserved resources
        </label>
      </div>

      <OwnerAccessNotice
        access={ownerAccess}
        className="px-3 py-2 border-b border-gray-200 bg-white"
      />

      {/* Outside the list, which gives up its height first when the panel is full. */}
      <ReadFailure
        what="devices"
        query={devicesQuery}
        of={`${templateFilter} ${topoFilter} ${deviceSearch}`}
        compact
        className="mx-2 mt-2 shrink-0"
      />

      {/* Device list */}
      <div ref={listRef} className="flex-1 overflow-y-auto p-2 space-y-1.5">
        {loadState(devicesQuery) === "loading" && (
          <p role="status" aria-live="polite" className="text-xs text-gray-500 text-center py-4">Loading devices...</p>
        )}
        {devices && filteredDevices.length === 0 && (
          <p data-testid="equipment-empty" className="text-xs text-gray-500 text-center py-4">
            {paletteEmptyReason === "none" ? (
              <NoDevicesMessage isAdmin={isAdmin} scope="managed" />
            ) : paletteEmptyReason === "onCanvas" ? (
              hasActiveFilter ? ALL_MATCHING_ON_CANVAS_TEXT : ALL_ON_CANVAS_TEXT
            ) : (
              NO_FILTER_MATCH_TEXT
            )}
          </p>
        )}
        {filteredDevices.map((device, index) => (
          <DeviceCard
            key={device.id}
            device={device}
            ownerReason={
              ownerAccess.refuses(device.id) ? ownerCannotSeeText(ownerAccess.ownerName) : undefined
            }
            index={index}
            onAdd={onAddToCanvas ? () => addDevice(device, index) : undefined}
            disabled={addDisabled}
          />
        ))}
      </div>

      <DynamicTemplatesSection onAddToCanvas={onAddToCanvas} addDisabled={addDisabled} />

      {/* Network elements: the four v1 types are static, not fetched, so
          unlike the dynamic-templates section this one always renders (ADR
          0012 "Editing surface"). */}
      <div className="border-t border-gray-200 bg-white">
        <button
          type="button"
          onClick={() => setShowNetworkElements((v) => !v)}
          aria-expanded={showNetworkElements}
          className="w-full flex items-center justify-between px-3 py-2 text-xs font-semibold text-gray-700 hover:bg-gray-50 transition-colors"
        >
          Network elements
          <ChevronIcon expanded={showNetworkElements} />
        </button>
        {showNetworkElements && (
          <div className="px-2 pb-2 space-y-1.5">
            {NETWORK_ELEMENT_TYPES.map((entry) => (
              <NetworkElementCard
                key={entry.type}
                type={entry.type}
                label={entry.label}
                icon={entry.icon}
                onAdd={
                  onAddToCanvas
                    ? () =>
                        onAddToCanvas({
                          kind: "networkElement",
                          element_type: entry.type,
                          label: entry.label,
                        })
                    : undefined
                }
                disabled={addDisabled}
              />
            ))}
          </div>
        )}
      </div>

      {/* Legend */}
      <div className="px-3 py-2 border-t border-gray-200 bg-white">
        <p className="text-xs text-gray-500 mb-1">
          {onAddToCanvas ? ADD_TO_CANVAS_HINT : "Drag devices onto canvas"}
        </p>
        <div className="flex gap-2">
          <span className="flex items-center gap-1 text-xs">
            <span className="w-2 h-2 rounded-full bg-blue-400 inline-block" />
            Physical
          </span>
          <span className="flex items-center gap-1 text-xs">
            <span className="w-2 h-2 rounded-full bg-purple-400 inline-block" />
            Cloud
          </span>
        </div>
      </div>
    </div>
  );
}
