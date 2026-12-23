import { useState, useMemo } from "react";

export interface TransferItem {
  id: string;
  label: string;
  sublabel?: string;
}

interface TransferListProps {
  availableItems: TransferItem[];
  assignedItems: TransferItem[];
  onAssign: (ids: string[]) => void;
  onUnassign: (ids: string[]) => void;
  availableLabel?: string;
  assignedLabel?: string;
  isLoading?: boolean;
}

const NO_TICKS: ReadonlySet<string> = new Set();

/**
 * One pane: its search, the items the search lists, and the ticks. A tick is
 * held only while its item is listed (issue #2269): one that a new search, or a
 * new read of the items, takes from the list is dropped for good, so it does not
 * come back ticked. `ticked` is therefore always ids of rows on screen, and it is
 * what the button counts and what a move takes. `dropped` is how many ticks went
 * that way since the last tick, untick, or move here, and the pane says so.
 *
 * The list pages' `rowsOnScreen` does not fit here: it holds rows inert while they
 * are older than the filters shown, and this search filters items the page already
 * has, in the same render as the keystroke, so the rows listed always answer it.
 */
function usePane(items: TransferItem[]) {
  const [search, setSearch] = useState("");
  const [ticks, setTicks] = useState<ReadonlySet<string>>(NO_TICKS);
  const [dropped, setDropped] = useState(0);

  const listed = useMemo(() => {
    const q = search.toLowerCase();
    return items
      .filter(
        (item) =>
          !q ||
          item.label.toLowerCase().includes(q) ||
          (item.sublabel && item.sublabel.toLowerCase().includes(q))
      )
      .sort((a, b) => a.label.localeCompare(b.label));
  }, [items, search]);

  const ticked: ReadonlySet<string> = new Set(
    listed.filter((item) => ticks.has(item.id)).map((item) => item.id)
  );
  // Adjusting state during render: `ticked` is a subset of `ticks`, so this
  // settles after one pass.
  if (ticked.size !== ticks.size) {
    setTicks(ticked);
    setDropped(dropped + ticks.size - ticked.size);
  }

  const toggle = (id: string) => {
    const next = new Set(ticked);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setTicks(next);
    setDropped(0);
  };

  const move = (send: (ids: string[]) => void) => {
    if (ticked.size === 0) return;
    send([...ticked]);
    setTicks(NO_TICKS);
    setDropped(0);
  };

  return { search, setSearch, listed, ticked, dropped, toggle, move };
}

/** What a move button shows: how many items it moves, once there are any. */
const moveText = (count: number) => (count === 0 ? "Move" : `Move ${count}`);

/** What a pane says of the ticks it dropped, or nothing when it dropped none. */
function droppedText(count: number) {
  if (count === 0) return "";
  return count === 1
    ? "1 ticked item is no longer listed, so it was unticked."
    : `${count} ticked items are no longer listed, so they were unticked.`;
}

// Two lines are reserved: the text takes two in a dialog's pane, and the rows under
// the pointer must not move when it appears.
const DROPPED_CLASS = "min-h-8 text-xs text-gray-600";

const MOVE_BUTTON_CLASS =
  "min-w-24 px-2 py-1 text-sm whitespace-nowrap border border-gray-300 rounded hover:bg-gray-100 disabled:opacity-30 disabled:cursor-not-allowed";

export function TransferList({
  availableItems,
  assignedItems,
  onAssign,
  onUnassign,
  availableLabel = "Available",
  assignedLabel = "Assigned",
  isLoading = false,
}: TransferListProps) {
  const available = usePane(availableItems);
  const assigned = usePane(assignedItems);

  if (isLoading) {
    return <p className="text-sm text-gray-500 py-4">Loading...</p>;
  }

  return (
    <div className="flex gap-3 items-stretch">
      {/* Left pane: Available */}
      <div className="flex-1 border border-gray-200 rounded-lg overflow-hidden flex flex-col">
        <div className="bg-gray-50 px-3 py-2 border-b border-gray-200">
          <div className="flex items-center justify-between mb-1">
            <span className="text-xs font-semibold text-gray-600 uppercase">{availableLabel}</span>
            <span className="text-xs text-gray-400">{available.listed.length}</span>
          </div>
          <input
            type="text"
            value={available.search}
            onChange={(e) => available.setSearch(e.target.value)}
            placeholder="Search..."
            className="w-full px-2 py-1 text-xs border border-gray-300 rounded focus:ring-1 focus:ring-blue-500 focus:border-blue-500"
          />
          <p role="status" className={DROPPED_CLASS}>
            {droppedText(available.dropped)}
          </p>
        </div>
        <div className="flex-1 overflow-y-auto max-h-64">
          {available.listed.length === 0 ? (
            <p className="text-xs text-gray-400 px-3 py-3">No items</p>
          ) : (
            available.listed.map((item) => (
              <label
                key={item.id}
                className="flex items-center gap-2 px-3 py-1.5 hover:bg-gray-50 cursor-pointer text-sm"
              >
                <input
                  type="checkbox"
                  checked={available.ticked.has(item.id)}
                  onChange={() => available.toggle(item.id)}
                  className="rounded border-gray-300"
                />
                <span className="truncate">
                  <span className="text-gray-900">{item.label}</span>
                  {item.sublabel && (
                    <span className="text-gray-400 ml-1 text-xs">{item.sublabel}</span>
                  )}
                </span>
              </label>
            ))
          )}
        </div>
      </div>

      {/* Center buttons */}
      <div className="flex flex-col justify-center gap-2">
        <button
          onClick={() => available.move(onAssign)}
          disabled={available.ticked.size === 0}
          className={MOVE_BUTTON_CLASS}
          title={`Move ${available.ticked.size} to ${assignedLabel.toLowerCase()}`}
        >
          {moveText(available.ticked.size)} &rarr;
        </button>
        <button
          onClick={() => assigned.move(onUnassign)}
          disabled={assigned.ticked.size === 0}
          className={MOVE_BUTTON_CLASS}
          title={`Move ${assigned.ticked.size} to ${availableLabel.toLowerCase()}`}
        >
          &larr; {moveText(assigned.ticked.size)}
        </button>
      </div>

      {/* Right pane: Assigned */}
      <div className="flex-1 border border-gray-200 rounded-lg overflow-hidden flex flex-col">
        <div className="bg-gray-50 px-3 py-2 border-b border-gray-200">
          <div className="flex items-center justify-between mb-1">
            <span className="text-xs font-semibold text-gray-600 uppercase">{assignedLabel}</span>
            <span className="text-xs text-gray-400">{assigned.listed.length}</span>
          </div>
          <input
            type="text"
            value={assigned.search}
            onChange={(e) => assigned.setSearch(e.target.value)}
            placeholder="Search..."
            className="w-full px-2 py-1 text-xs border border-gray-300 rounded focus:ring-1 focus:ring-blue-500 focus:border-blue-500"
          />
          <p role="status" className={DROPPED_CLASS}>
            {droppedText(assigned.dropped)}
          </p>
        </div>
        <div className="flex-1 overflow-y-auto max-h-64">
          {assigned.listed.length === 0 ? (
            <p className="text-xs text-gray-400 px-3 py-3">No items</p>
          ) : (
            assigned.listed.map((item) => (
              <label
                key={item.id}
                className="flex items-center gap-2 px-3 py-1.5 hover:bg-gray-50 cursor-pointer text-sm"
              >
                <input
                  type="checkbox"
                  checked={assigned.ticked.has(item.id)}
                  onChange={() => assigned.toggle(item.id)}
                  className="rounded border-gray-300"
                />
                <span className="truncate">
                  <span className="text-gray-900">{item.label}</span>
                  {item.sublabel && (
                    <span className="text-gray-400 ml-1 text-xs">{item.sublabel}</span>
                  )}
                </span>
              </label>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
