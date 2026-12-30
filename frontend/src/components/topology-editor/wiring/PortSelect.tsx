import { useId } from "react";
import { LoadError } from "@/components/ui/LoadError";
import { BREAK_ANYWHERE_CLASS, containedText, isolated } from "@/lib/operatorText";
import { STATUS_WORDS, type VisualsById } from "./portRule";
import { RefreshFailedNotice } from "./RefreshFailedNotice";
import type { PortSideData } from "./usePortAvailability";

interface PortSelectProps {
  /** What the field is called, before the device's name: "Source port". */
  label: string;
  deviceName: string;
  data: PortSideData;
  visuals: VisualsById;
  /** The id of the picked port, or "". */
  value: string;
  onChange: (portId: string) => void;
  disabled: boolean;
}

const FIELD_CLASS = "w-full border rounded px-3 py-2 text-sm";

/**
 * One device's ports as a select, for a dialog that picks a single port: the
 * list form of `PortColumn`, over the same statuses. An option takes text only,
 * so its label holds the port's name through `isolated`; its value is the id.
 */
export function PortSelect({ label, deviceName, data, visuals, value, onChange, disabled }: PortSelectProps) {
  const id = useId();
  const picked = visuals.get(value);

  function renderField() {
    if (data.loadError) {
      return (
        <LoadError
          what={data.loadError.what}
          error={data.loadError.error}
          onRetry={data.loadError.retry}
          retrying={data.loadError.retrying}
        />
      );
    }
    if (data.isLoading) return <p className="text-sm text-gray-400">Loading ports...</p>;
    if (data.ports.length === 0) {
      return (
        <select id={id} disabled className={`${FIELD_CLASS} bg-gray-50 text-gray-400`}>
          <option>No ports configured</option>
        </select>
      );
    }
    return (
      <select
        id={id}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        disabled={disabled}
        className={`${FIELD_CLASS} font-mono disabled:bg-gray-50 disabled:text-gray-400`}
      >
        <option value="">Select a port</option>
        {data.ports.map((port) => {
          const { status = "free", cabled = false } = visuals.get(port.id) ?? {};
          const note = status !== "free" ? STATUS_WORDS[status].option : cabled ? "" : "(no cable)";
          return (
            <option key={port.id} value={port.id} disabled={status !== "free"}>
              {isolated(port.name)}
              {note && ` ${note}`}
            </option>
          );
        })}
      </select>
    );
  }

  return (
    <div>
      <label htmlFor={id} className="block text-sm font-medium text-gray-700 mb-1">
        {label} (<bdi className={BREAK_ANYWHERE_CLASS}>{containedText(deviceName)}</bdi>)
      </label>
      {data.refreshError && !data.loadError && <RefreshFailedNotice failure={data.refreshError} />}
      {renderField()}
      {picked && !picked.cabled && (
        <p className="text-xs text-red-500 mt-1">This port has no physical cable connected</p>
      )}
    </div>
  );
}
