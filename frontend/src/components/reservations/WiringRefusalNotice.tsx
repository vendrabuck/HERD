import { UNKNOWN_DEVICE_LABEL } from "@/lib/canvasValues";
import {
  WIRING_REFUSED_SHORT_TEXT,
  WIRING_REFUSED_TEXT,
  refusalCauseSentences,
  refusalNextSentences,
  type ShownWiringRefusal,
} from "@/lib/wiringRefusal";

const NOTICE_CLASS =
  "rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900";

/**
 * The notice for an ACTIVE reservation whose wiring was refused when it
 * started (`shownWiringRefusal`). The Wiring tab shows the full text: the
 * cause, with each held port's device as `deviceText` names it (the shared
 * name source's label, issue #2141: a name, or words, never the id), and
 * whether HERD tries again or what to do. With
 * `onShowDetails`, the reservation modal's other tabs show one line and a
 * button that opens the Wiring tab, so the full text never shows twice.
 * `role="status"`: the modal still works, so it is announced politely.
 */
export function WiringRefusalNotice({
  refusal,
  deviceText = () => UNKNOWN_DEVICE_LABEL,
  onShowDetails,
}: {
  refusal: ShownWiringRefusal;
  deviceText?: (deviceId: string) => string;
  onShowDetails?: () => void;
}) {
  if (onShowDetails) {
    return (
      <div
        role="status"
        data-testid="wiring-refusal-notice"
        className={`flex items-center justify-between gap-4 ${NOTICE_CLASS}`}
      >
        <p>{WIRING_REFUSED_SHORT_TEXT}</p>
        <button
          type="button"
          onClick={onShowDetails}
          className="shrink-0 px-2 py-1 text-xs font-medium text-amber-800 bg-white border border-amber-300 rounded hover:bg-amber-100 transition-colors"
        >
          Open Wiring tab
        </button>
      </div>
    );
  }
  // Without readable details the notice says only that wiring was refused.
  const body = refusal.details
    ? [...refusalCauseSentences(refusal.details, deviceText), ...refusalNextSentences(refusal)]
    : [];
  return (
    <div role="status" data-testid="wiring-refusal-notice" className={`space-y-1 ${NOTICE_CLASS}`}>
      <p className="font-medium">{WIRING_REFUSED_TEXT}</p>
      {body.length > 0 && <p data-testid="wiring-refusal-detail">{body.join(" ")}</p>}
    </div>
  );
}
