import { Link } from "react-router-dom";
import { NameOrWords } from "@/components/ui/NameOrWords";
import type { CableFarEnd } from "@/lib/cableFarEnds";

/**
 * What a cabled port is connected to, as `<device>, <port>` (issue #2154), on
 * the device page, the Inventory list, and a reservation's Inventory tab: a
 * link to a device the viewer may read, plain text for one they may not, and
 * words where the name could not be had (`NameOrWords`). No part of an id is
 * ever the text.
 */
export function CableFarEnds({ ends }: { ends: readonly CableFarEnd[] }) {
  return ends.map((end) => {
    const text = (
      <>
        <NameOrWords label={end.label} kind="Device" id={end.deviceId} />, {end.portName}
      </>
    );
    return (
      <div key={end.connectionId}>
        {end.readable ? (
          <Link
            to={`/inventory/${end.deviceId}`}
            className="text-blue-600 hover:text-blue-800 hover:underline"
          >
            {text}
          </Link>
        ) : (
          <span className="text-gray-700">{text}</span>
        )}
      </div>
    );
  });
}
