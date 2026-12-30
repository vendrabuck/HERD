import type { ToastOptions } from "react-hot-toast";
import toast from "react-hot-toast";
import {
  aiCommitTopologyUnwireableDetail,
  aiCommitWindowConflictDetail,
  bookedInWindowText,
  errorDetail,
  responseStatus,
  windowConflictLines,
  type DeviceNameLookup,
} from "@/lib/errors";
// Plain-words rendering of cabling's InvalidEdge.reason vocabulary, shared
// with the topology editor's edge labels (issue #1066).
import { invalidEdgeReasonText } from "@/lib/edgeProblems";
import { BREAK_ANYWHERE_CLASS, isolated } from "@/lib/operatorText";
import { REFUSES_WITH_4XX_OR_503 } from "@/lib/removalOutcome";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import type { AICommitResponse } from "@/types/ai.types";

/**
 * The words by which a refusal's text says that the topology the commit made
 * may be left (`TOPOLOGY_LEFT_TEXT`,
 * services/ai-orchestrator/app/services/committer.py, issue #2322); a toast
 * holding them stays until dismissed.
 * `tests/unit/test_ai_commit_failure_words_parity.py` compares the two.
 */
export const TOPOLOGY_LEFT_WORDS = "could not be deleted and may be left in your topologies";

/** What a failed AI commit says, in the dialog and in a toast, and how the toast is shown. */
export interface AICommitFailure {
  text: string;
  /** The person has to look somewhere or remove something: the toast waits for Dismiss. */
  stays: boolean;
  /** The text holds a name with no place to break, so the toast takes `BREAK_ANYWHERE_CLASS`. */
  holdsNames: boolean;
}

/**
 * What the dialog says when nothing tells whether the commit worked (issue
 * #2321): both places to look, the topology by the name it was asked for. The
 * commit does not stop because the browser stopped waiting, and a booking is
 * listed only once it is made, so the person is told to wait first.
 */
export function commitOutcomeUnknown(topologyName: string): AICommitFailure {
  const text =
    "No usable answer came back, so the topology and the reservation may have been created, " +
    "and the commit may still be running. Wait a few minutes, then look on the Reservations " +
    `page, and for ${isolated(topologyName)} on the Topologies page, before you commit again.`;
  return { text, stays: true, holdsNames: true };
}

/**
 * Whether a commit's 2xx answer is one the dialog can use. Any other says
 * that the commit ran, not what it made, so its outcome is not known.
 */
export function isAICommitAnswer(answer: unknown): answer is AICommitResponse {
  if (!answer || typeof answer !== "object") return false;
  const { topology_id, reservation_id, config_results } = answer as Record<string, unknown>;
  return (
    typeof topology_id === "string" &&
    typeof reservation_id === "string" &&
    Array.isArray(config_results) &&
    config_results.every((result) => result !== null && typeof result === "object")
  );
}

/**
 * What a failed commit says (AI-UI-7, AI-UI-24). It says that the
 * commit failed, or was refused, only when the server said so: a 4xx or a
 * 503, or another 5xx with the service's own sentence. A 502's sentence says
 * itself what failed or what may be booked, so it is shown as it is. Every
 * other failure (no answer, one the client could not read, a gateway's own
 * 502 or 504, a 500 with no sentence) leaves the outcome unknown
 * (`REFUSES_WITH_4XX_OR_503`).
 */
export function aiCommitFailure(
  err: unknown,
  topologyName: string,
  nameOf: DeviceNameLookup,
): AICommitFailure {
  const unwireable = aiCommitTopologyUnwireableDetail(err);
  if (unwireable) {
    // A role's name goes through `isolated` (issue #1854), so none breaks
    // its line or reorders the rest of it.
    const lines = unwireable.invalid_edges.map(
      (edge) =>
        `${isolated(edge.source_role)} to ${isolated(edge.target_role)}: ${invalidEdgeReasonText(edge.reason)}`,
    );
    return withLeft(["Commit failed: cannot wire this topology", ...lines], unwireable.topology_left);
  }
  // Issue #2140: a device lost to another booking since the proposal was made
  // is named as the proposal names it, with when it is free again; the
  // reservations sentence is not shown.
  const conflict = aiCommitWindowConflictDetail(err);
  if (conflict) {
    const lines = windowConflictLines(conflict.conflicts, nameOf);
    return withLeft(
      [`Commit refused: ${bookedInWindowText(conflict.conflicts.length)}`, ...lines],
      conflict.topology_left,
    );
  }
  const detail = errorDetail(err, "");
  const status = responseStatus(err);
  const saidByTheService = detail !== "" && status !== null && status >= 500;
  if (REFUSES_WITH_4XX_OR_503(err) && !saidByTheService) {
    return commitOutcomeUnknown(topologyName);
  }
  const left = detail.includes(TOPOLOGY_LEFT_WORDS);
  if (status === 502) return { text: detail, stays: true, holdsNames: true };
  return {
    text: detail ? `Commit failed: ${detail}` : "Commit failed",
    stays: left,
    holdsNames: left,
  };
}

/** A structured refusal's lines, then the service's sentence for a topology it left (issue #2322). */
function withLeft(lines: string[], left: unknown): AICommitFailure {
  const said = typeof left === "string" && left.trim() !== "";
  return {
    text: (said ? [...lines, isolated(left)] : lines).join("\n"),
    stays: said,
    holdsNames: true,
  };
}

export function toastAICommitFailure({ text, stays, holdsNames }: AICommitFailure): void {
  const options: Pick<ToastOptions, "className"> | undefined = holdsNames
    ? { className: BREAK_ANYWHERE_CLASS }
    : undefined;
  if (stays) toastErrorUntilDismissed(text, options);
  else if (options) toast.error(text, options);
  else toast.error(text);
}
