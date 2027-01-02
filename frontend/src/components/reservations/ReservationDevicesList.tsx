import type { DeviceNames } from "@/hooks/useDeviceNames";
import { opensDevicePage } from "@/lib/devicePage";
import type { ReservationStatus } from "@/types/reservation.types";
import { ReservedDeviceName } from "./ReservedDeviceName";

interface Props {
  deviceIds: readonly string[];
  status: ReservationStatus;
  /** The dialog's own name source, which read each device (RES-VIEW-5). */
  names: Pick<DeviceNames, "label" | "device">;
}

/** The reservation's devices on the dialog's Details tab, one line each (RES-VIEW-12). */
export function ReservationDevicesList({ deviceIds, status, names }: Props) {
  return (
    <div>
      <span className="text-gray-500">Devices ({deviceIds.length})</span>
      <ul className="mt-1 space-y-0.5">
        {deviceIds.map((id) => {
          const { text, named } = names.label(id);
          return (
            <li
              key={id}
              className={`font-mono text-xs ${named ? "text-gray-700" : "text-gray-500"}`}
            >
              <ReservedDeviceName
                deviceId={id}
                text={text}
                opens={opensDevicePage(names.device(id), status)}
              />
            </li>
          );
        })}
      </ul>
    </div>
  );
}
