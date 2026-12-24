import { useMemo, useState } from "react";
import toast from "react-hot-toast";

import { Modal } from "@/components/ui/Modal";
import { createAvailabilityRequest } from "@/lib/availability";
import { WindowAvailability } from "@/components/reservations/WindowAvailability";
import { useAICommit } from "@/api/ai";
import {
  aiCommitTopologyUnwireableDetail,
  aiCommitWindowConflictDetail,
  bookedInWindowText,
  errorDetail,
  responseStatus,
  windowConflictLines,
} from "@/lib/errors";
import { UNKNOWN_DEVICE_LABEL } from "@/lib/canvasValues";
// Plain-words rendering of cabling's InvalidEdge.reason vocabulary, shared
// with the topology editor's edge labels (issue #1066).
import { invalidEdgeReasonText } from "@/lib/edgeProblems";
import { BREAK_ANYWHERE_CLASS, isolated } from "@/lib/operatorText";
import { commitConfigProblemText } from "@/lib/aiCommitConfigToast";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import { defaultWindowInputs, toLocalInputValue } from "@/lib/localDateTimeInput";
import type {
  AICommitRequest,
  AICommitResponse,
  AIGenerateResponse,
} from "@/types/ai.types";

interface AICommitDialogProps {
  open: boolean;
  proposal: AIGenerateResponse | null;
  onClose: () => void;
  onCommitted: (result: AICommitResponse) => void;
}

export const WINDOW_CHANGED_NOTE =
  "Devices were chosen for the earlier window; the new window is checked when you commit.";

// The most characters a topology name may hold: cabling's `NAME_MAX_LENGTH`
// (services/cabling/app/schemas/_types.py), which the commit route holds the name to.
export const TOPOLOGY_NAME_MAX_LENGTH = 100;

// `AI: <purpose> (<time>)`, within TOPOLOGY_NAME_MAX_LENGTH UTF-16 units: the input's
// `maxLength` counts those, and the code points the server counts are never more. A
// long purpose is cut from its end, never inside a surrogate pair; the prefix and the
// time are kept whole.
function defaultTopologyName(purpose: string, now: Date): string {
  const prefix = "AI: ";
  const suffix = ` (${toLocalInputValue(now).replace("T", " ")})`;
  const room = Math.max(0, TOPOLOGY_NAME_MAX_LENGTH - prefix.length - suffix.length);
  let cut = purpose.slice(0, room);
  if (cut.length < purpose.length && /[\uD800-\uDBFF]$/.test(cut)) cut = cut.slice(0, -1);
  return prefix + cut + suffix;
}

// Issue #1948: each proposal object gets a number the first time the dialog sees it,
// so the form below is keyed by the proposal it shows. A new proposal (a second
// generation while the first is pending) mounts a new form, whose window starts from
// that proposal's window, never from the one before.
const proposalNumbers = new WeakMap<AIGenerateResponse, number>();
let lastProposalNumber = 0;

function proposalNumber(proposal: AIGenerateResponse): number {
  let n = proposalNumbers.get(proposal);
  if (n === undefined) {
    lastProposalNumber += 1;
    n = lastProposalNumber;
    proposalNumbers.set(proposal, n);
  }
  return n;
}

interface FormProps {
  open: boolean;
  proposal: AIGenerateResponse;
  onClose: () => void;
  onCommitted: (result: AICommitResponse) => void;
}

function CommitForm({ open, proposal, onClose, onCommitted }: FormProps) {
  const commit = useAICommit();
  const now = new Date();
  // Issue #1948: the times start from the window the devices were chosen for;
  // a proposal generated without one starts from the usual defaults.
  const [plannedWindow] = useState(() =>
    proposal.window
      ? {
          start: toLocalInputValue(new Date(proposal.window.start_time)),
          end: toLocalInputValue(new Date(proposal.window.end_time)),
        }
      : null,
  );
  const [initialWindow] = useState(() => plannedWindow ?? defaultWindowInputs(now));
  const defaultName = defaultTopologyName(proposal.purpose || "proposal", now);

  const [name, setName] = useState(defaultName);
  const [startTime, setStartTime] = useState(initialWindow.start);
  const [endTime, setEndTime] = useState(initialWindow.end);
  const windowChanged =
    plannedWindow !== null && (startTime !== plannedWindow.start || endTime !== plannedWindow.end);
  // The window asked about and committed: while the person has not changed the times,
  // the proposal's own instants, so the reservation books exactly the window the
  // devices were chosen for (the inputs hold minutes in the viewer's zone, which can
  // lose seconds or name an ambiguous hour); otherwise the typed times.
  const bookedStart =
    proposal.window && !windowChanged ? proposal.window.start_time : startTime;
  const bookedEnd = proposal.window && !windowChanged ? proposal.window.end_time : endTime;
  const [purpose, setPurpose] = useState(proposal.purpose ?? "");
  const [applyConfigs, setApplyConfigs] = useState(false);

  // Issue #1939: once both times make a window, say which proposed devices
  // another booking holds in it and when each is free again. Advice only: a
  // failed check never blocks Commit, and the commit's own refusal still comes
  // from the server. Nothing is asked while the dialog is closed: the form
  // stays mounted under a closed dialog while a proposal is held.
  const proposedIds = useMemo(
    () => proposal.devices.filter((d) => d.device).map((d) => d.device!.id),
    [proposal.devices],
  );
  const proposedNames = useMemo(
    () => new Map(proposal.devices.filter((d) => d.device).map((d) => [d.device!.id, d.device!.name])),
    [proposal.devices],
  );
  // A device is named as the proposal names it; one it does not hold reads as
  // words, never its id, in the busy list (`nameOf`) and in the refusal toast
  // (`windowConflictLines`) (issue #2140).
  const nameOf = (id: string) => proposedNames.get(id) ?? UNKNOWN_DEVICE_LABEL;
  const availabilityRequest = useMemo(
    () => createAvailabilityRequest(open, proposedIds, bookedStart, bookedEnd),
    [open, proposedIds, bookedStart, bookedEnd],
  );

  const configCount = proposal.devices.filter(
    (d) => d.device && d.config && Object.keys(d.config).length > 0,
  ).length;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim()) {
      toast.error("Topology name is required");
      return;
    }
    if (new Date(endTime) <= new Date(startTime)) {
      toast.error("End time must be after start time");
      return;
    }

    const req: AICommitRequest = {
      topology_name: name.trim(),
      purpose: purpose.trim() || null,
      start_time: new Date(bookedStart).toISOString(),
      end_time: new Date(bookedEnd).toISOString(),
      devices: proposal.devices
        .filter((d) => d.device)
        .map((d) => ({
          role: d.role,
          device_id: d.device!.id,
          config: d.config ?? null,
          connection_type: d.device!.connection_type ?? null,
        })),
      edges: proposal.edges.map((edge) => ({
        source_role: edge.source_role,
        target_role: edge.target_role,
        layer: edge.layer,
      })),
      elements: proposal.elements.map((element) => ({
        role: element.role,
        element_type: element.element_type,
        label: element.label,
        attrs: element.attrs,
      })),
      apply_configs: applyConfigs,
    };

    try {
      const result = await commit.mutateAsync(req);
      // Issue #2066: name each device whose config did not apply, by its
      // proposal role, with the reason the commit's answer gives. The dialog
      // closes and the editor moves on, so the toast stays until dismissed.
      const problemText = commitConfigProblemText(result.config_results);
      if (problemText !== null) {
        toastErrorUntilDismissed(problemText, { className: BREAK_ANYWHERE_CLASS });
      } else {
        toast.success("Topology and reservation created");
      }
      onCommitted(result);
      onClose();
    } catch (err) {
      const unwireable = aiCommitTopologyUnwireableDetail(err);
      if (unwireable) {
        // A role's name goes through `isolated` (issue #1854), so none breaks
        // its line or reorders the rest of it.
        const lines = unwireable.invalid_edges.map(
          (edge) =>
            `${isolated(edge.source_role)} to ${isolated(edge.target_role)}: ${invalidEdgeReasonText(edge.reason)}`,
        );
        toast.error(`Commit failed: cannot wire this topology\n${lines.join("\n")}`, {
          className: BREAK_ANYWHERE_CLASS,
        });
        return;
      }
      // Issue #2140: a device lost to another booking since the proposal was
      // made is named as the proposal names it, with when it is free again;
      // the reservations sentence, which names devices by id, is not shown.
      const conflict = aiCommitWindowConflictDetail(err);
      if (conflict) {
        const lines = windowConflictLines(conflict.conflicts, (id) => proposedNames.get(id));
        toast.error(
          [`Commit refused: ${bookedInWindowText(conflict.conflicts.length)}`, ...lines].join("\n"),
          { className: BREAK_ANYWHERE_CLASS },
        );
      } else {
        const detail = errorDetail(err, "");
        const text = detail ? `Commit failed: ${detail}` : "Commit failed";
        // Issue #2260: a commit's 502 says what may be booked or left, and where to look,
        // in more words than four seconds are enough for.
        if (detail && responseStatus(err) === 502) toastErrorUntilDismissed(text);
        else toast.error(text);
      }
    }
  };

  return (
    <form onSubmit={handleSubmit} className="space-y-4">
      <p className="text-sm text-gray-600">
        Creates a new topology and reservation from the accepted proposal.{" "}
        {proposal.devices.length} devices, {proposal.edges.length} edges.
      </p>

      <div>
        <label htmlFor="ai-commit-name" className="block text-sm font-medium text-gray-700 mb-1">
          Topology name
        </label>
        <input
          id="ai-commit-name"
          type="text"
          required
          value={name}
          onChange={(e) => setName(e.target.value)}
          maxLength={TOPOLOGY_NAME_MAX_LENGTH}
          className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
        />
      </div>

      <div className="grid grid-cols-2 gap-3">
        <div>
          <label
            htmlFor="ai-commit-start"
            className="block text-sm font-medium text-gray-700 mb-1"
          >
            Start time
          </label>
          <input
            id="ai-commit-start"
            type="datetime-local"
            required
            value={startTime}
            onChange={(e) => setStartTime(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
          />
        </div>
        <div>
          <label
            htmlFor="ai-commit-end"
            className="block text-sm font-medium text-gray-700 mb-1"
          >
            End time
          </label>
          <input
            id="ai-commit-end"
            type="datetime-local"
            required
            value={endTime}
            onChange={(e) => setEndTime(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
          />
        </div>
      </div>

      {windowChanged && (
        <p className="text-xs text-amber-700" role="status">
          {WINDOW_CHANGED_NOTE}
        </p>
      )}

      {/* Keyed on `open`: the window the dialog opens with is asked at once,
          and each later change once it has settled (issue #1968). */}
      <WindowAvailability
        key={open ? "open" : "closed"}
        request={availabilityRequest}
        nameOf={nameOf}
      />

      <div>
        <label
          htmlFor="ai-commit-purpose"
          className="block text-sm font-medium text-gray-700 mb-1"
        >
          Purpose
        </label>
        <input
          id="ai-commit-purpose"
          type="text"
          value={purpose}
          onChange={(e) => setPurpose(e.target.value)}
          className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
        />
      </div>

      {configCount > 0 && (
        <div className="flex items-start gap-2 rounded-md border border-purple-200 bg-purple-50 p-3">
          <input
            id="ai-commit-apply-configs"
            type="checkbox"
            checked={applyConfigs}
            onChange={(e) => setApplyConfigs(e.target.checked)}
            className="mt-0.5"
          />
          <label htmlFor="ai-commit-apply-configs" className="text-sm text-gray-700">
            Apply device configs after commit ({configCount} device
            {configCount === 1 ? "" : "s"} have suggested config). Needs admin, or a manage
            grant on each device; per-device failures are reported, not rolled back.
          </label>
        </div>
      )}

      <div className="flex justify-end gap-2 pt-2">
        <button
          type="button"
          onClick={onClose}
          disabled={commit.isPending}
          className="px-4 py-2 text-sm text-gray-700 hover:bg-gray-100 rounded-md disabled:opacity-50"
        >
          Cancel
        </button>
        <button
          type="submit"
          disabled={commit.isPending}
          className="px-4 py-2 text-sm bg-purple-600 text-white hover:bg-purple-700 rounded-md disabled:opacity-50"
        >
          {commit.isPending ? "Committing..." : "Commit"}
        </button>
      </div>
    </form>
  );
}

export function AICommitDialog({ open, proposal, onClose, onCommitted }: AICommitDialogProps) {
  // Issue #1948: the form belongs to one proposal and one opening. Keyed by both, so
  // no state outlives either: each opening starts from the proposal's window (or,
  // with none, from defaults counted from that moment) with the name, purpose, and
  // config choice fresh, and what the person typed lasts until the dialog closes.
  const [openings, setOpenings] = useState(open ? 1 : 0);
  const [wasOpen, setWasOpen] = useState(open);
  if (open !== wasOpen) {
    setWasOpen(open);
    if (open) setOpenings((n) => n + 1);
  }
  return (
    <Modal open={open} onClose={onClose} title="Commit AI proposal" className="max-w-xl">
      {proposal && (
        <CommitForm
          key={`${proposalNumber(proposal)}:${openings}`}
          open={open}
          proposal={proposal}
          onClose={onClose}
          onCommitted={onCommitted}
        />
      )}
    </Modal>
  );
}
