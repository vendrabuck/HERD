import type { DeviceNames } from "@/hooks/useDeviceNames";

interface Props {
  deviceIds: readonly string[];
  /** The dialog's own name source (RES-VIEW-5). */
  label: DeviceNames["label"];
}

/** The reservation's devices on the dialog's Details tab, one line each. */
export function ReservationDevicesList({ deviceIds, label }: Props) {
  return (
    <div>
      <span className="text-gray-500">Devices ({deviceIds.length})</span>
      <ul className="mt-1 space-y-0.5">
        {deviceIds.map((id) => {
          const { text, named } = label(id);
          return (
            <li
              key={id}
              className={`font-mono text-xs ${named ? "text-gray-700" : "text-gray-500"}`}
            >
              {text}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
