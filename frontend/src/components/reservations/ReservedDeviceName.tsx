import { Link } from "react-router-dom";
import { ROW_PRIMARY_CONTROL_CLASS } from "@/lib/rowNavigation";

interface Props {
  deviceId: string;
  /** The device's name, or the words that stand for it (`reservationDeviceLabel`). */
  text: string;
  /** Whether the device's page opens for the viewer (`opensDevicePage`). */
  opens: boolean;
}

/** A device's name in the reservation dialog: a link to the device's page where that page opens. */
export function ReservedDeviceName({ deviceId, text, opens }: Props) {
  if (!opens) return <>{text}</>;
  return (
    <Link
      to={`/inventory/${deviceId}`}
      className={`text-blue-600 hover:text-blue-800 ${ROW_PRIMARY_CONTROL_CLASS}`}
    >
      {text}
    </Link>
  );
}
