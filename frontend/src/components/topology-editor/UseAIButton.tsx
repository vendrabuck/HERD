import { HELD_CONTROL_CLASS, holdControl } from "@/hooks/useReadAfterAction";
import { aiUnavailableReason } from "@/lib/aiUnavailable";
import { isAdminRole } from "@/lib/roles";
import { useAuthStore } from "@/stores/authStore";
import type { AIStatusResponse } from "@/types/ai.types";

/** The editor's Use AI button, by what the AI status answered; none before it did (AI-UI-1). */
export function UseAIButton({
  status,
  canvasReady,
  held,
  onOpen,
}: {
  status: AIStatusResponse | undefined;
  canvasReady: boolean;
  /** Why the canvas takes no edit now, and the element on the page that says it. */
  held: { reason: string; reasonId: string } | null;
  onOpen: () => void;
}) {
  const viewerRole = useAuthStore((s) => s.user?.role);
  if (!status) return null;
  if (status.enabled) {
    return (
      <button
        {...holdControl(held !== null, onOpen)}
        aria-describedby={held?.reasonId}
        title={held?.reason}
        disabled={!canvasReady}
        className={`text-sm text-purple-600 hover:text-purple-800 px-2 py-1 rounded hover:bg-purple-50 ${HELD_CONTROL_CLASS}`}
      >
        Use AI
      </button>
    );
  }
  // The status answered and AI is off, so the button shows disabled with the
  // reason (lib/aiUnavailable.ts) on hover and as its description. aria-disabled,
  // not disabled, keeps it in the tab order, so the reason stays reachable by
  // keyboard; it has no click handler.
  const reason = aiUnavailableReason(status, isAdminRole(viewerRole));
  return (
    <>
      <button
        type="button"
        aria-disabled="true"
        aria-describedby="use-ai-off-reason"
        title={reason}
        className="text-sm text-purple-600 px-2 py-1 rounded opacity-50 cursor-not-allowed"
      >
        Use AI
      </button>
      <span id="use-ai-off-reason" className="sr-only">
        {reason}
      </span>
    </>
  );
}
