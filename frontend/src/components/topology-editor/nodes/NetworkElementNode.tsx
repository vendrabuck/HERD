import { useState, useRef, useEffect } from "react";
import { Handle, Position, type NodeProps } from "@xyflow/react";
import { useTopologyStore } from "@/stores/topologyStore";
import { elementTypeLabel } from "@/lib/networkElements";
import { UNNAMED_ELEMENT_LABEL, canvasRecord, canvasText } from "@/lib/canvasValues";
import { ElementTypeIcon } from "../ElementTypeIcon";
import type { NetworkElementNode as NetworkElementNodeType } from "@/types/topology.types";

// Dashed NEUTRAL gray, deliberately distinct from DynamicPlaceholderNode's
// dashed purple (ADR 0012 "Canvas shape"): the two ephemeral-looking node
// kinds must not be confusable, since one persists (this) and one does not
// (the placeholder). Gray is also the herd-design neutral, reserving color
// (blue/purple) for what it already means elsewhere on the canvas.
export function NetworkElementNode({
  id,
  data,
  selected,
  isConnectable,
}: NodeProps<NetworkElementNodeType>) {
  // False while the page's canvas takes no edit (its `nodesConnectable`). A Commit ends an
  // open rename before it holds the canvas (TOPO-UIFORK-18); a version preview opened by a
  // click that moves no focus does not, and what is typed then must not go into its canvas.
  const isHeld = isConnectable === false;
  // Issue #1784: the stored `data` and `data.element` can be null or absent
  // (canvasRecord): one that is not an object draws as an element of unknown
  // type, and a label that is not text draws as UNNAMED_ELEMENT_LABEL (a
  // wrong type at either is a second line behind cabling's check).
  const nodeData = canvasRecord(data);
  const element = canvasRecord(nodeData.element);
  const isProposal = !!nodeData.isProposal;
  // A previewed version draws as a ghost too, but nothing in it is proposed.
  const isGhost = isProposal || !!nodeData.isPreview;
  const label = canvasText(element.label, UNNAMED_ELEMENT_LABEL);
  // The rename input starts from the stored label only when it is text.
  const storedLabel = canvasText(element.label, "");
  const setNetworkElementLabel = useTopologyStore((s) => s.setNetworkElementLabel);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(storedLabel);
  const inputRef = useRef<HTMLInputElement>(null);

  // Enter (commit) and Escape (cancel) both end the edit by unmounting the
  // input, and an unmount fires the input's native blur, which re-invokes
  // this component's onBlur={commit} handler from a stale closure. Without
  // this guard: Enter commits, the resulting blur commits AGAIN (harmless
  // but redundant, and one commit too many if the store write has a side
  // effect); Escape cancels, but the stale-closure blur then commits the
  // pre-cancel draft anyway, silently overwriting the user's cancel. The
  // ref (not state, since it must be readable synchronously inside the same
  // blur callback that flips it) tracks whether this edit session already
  // ended, by either path, so commit is a no-op afterward.
  const editEndedRef = useRef(true);

  useEffect(() => {
    if (editing) inputRef.current?.focus();
  }, [editing]);

  // Issue #1784: the stored type can be any string; an unknown one draws a
  // generic icon and shows the type as its label.
  const typeLabel = elementTypeLabel(element.element_type);

  const commit = () => {
    if (editEndedRef.current) return;
    // Kept open with its text, to be stored once the canvas takes edits again.
    if (isHeld) return;
    editEndedRef.current = true;
    const trimmed = draft.trim();
    // An empty draft keeps the stored label, whatever it is, and so does a
    // draft equal to the stored label's text (a stored number stays a number).
    if (trimmed.length > 0 && trimmed !== storedLabel) setNetworkElementLabel(id, trimmed);
    setEditing(false);
  };

  const cancel = () => {
    editEndedRef.current = true;
    setDraft(storedLabel);
    setEditing(false);
  };

  return (
    <div
      className={`
        relative rounded-lg border-2 border-dashed border-gray-400 bg-gray-100
        p-3 min-w-[140px] shadow-sm cursor-grab text-gray-700
        ${selected ? "ring-2 ring-offset-1 ring-yellow-400" : ""}
        ${isGhost ? "opacity-70" : ""}
      `}
    >
      {isProposal && (
        <span className="absolute -top-2 -right-2 text-[10px] font-bold px-1.5 py-0.5 rounded bg-purple-600 text-white shadow">
          PROPOSED
        </span>
      )}

      {/* Elements have no ports: exactly one target handle, no source handles. */}
      <Handle type="target" id="element" position={Position.Top} className="!bg-gray-500" />

      <div className="flex flex-col items-center gap-1">
        <span className="inline-flex items-center justify-center w-8 h-8 rounded bg-gray-200 text-gray-600">
          <ElementTypeIcon type={element.element_type} className="w-4 h-4" />
        </span>
        <span className="text-[10px] uppercase tracking-wide text-gray-500">
          {typeLabel}
        </span>

        {editing ? (
          <input
            ref={inputRef}
            type="text"
            value={draft}
            readOnly={isHeld}
            onChange={(e) => setDraft(e.target.value)}
            onBlur={commit}
            onKeyDown={(e) => {
              if (e.key === "Enter") commit();
              if (e.key === "Escape") cancel();
            }}
            aria-label={`Label for ${typeLabel}`}
            className="nodrag w-full text-sm font-semibold text-center border border-gray-300 rounded px-1 py-0.5 bg-white text-gray-900 focus:outline-none focus:ring-2 focus:ring-blue-500"
          />
        ) : (
          <button
            type="button"
            onDoubleClick={() => {
              setDraft(storedLabel);
              editEndedRef.current = false;
              setEditing(true);
            }}
            aria-label={`Edit label for ${label}`}
            title="Double-click to rename"
            className="nodrag text-sm font-semibold text-center leading-tight bg-transparent border-none p-0 cursor-text hover:underline"
          >
            {label}
          </button>
        )}
      </div>
    </div>
  );
}
