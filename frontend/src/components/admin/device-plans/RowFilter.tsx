import { cn } from "@/lib/cn";
import { countedDevices } from "@/lib/devicePlans";
import { rowLookLabels, type RowLook } from "@/lib/devicePlanLooks";

/**
 * The counts of what asks for a look in a plan from a table, each a filter of the list, and
 * always how many devices the list shows and hides (AI-TABLE-18).
 */
export function RowFilter({
  looks,
  picked,
  onPick,
  total,
  headerLine,
  hasButton,
}: {
  looks: ReadonlyMap<RowLook, ReadonlySet<number>>;
  picked: RowLook | null;
  onPick: (look: RowLook | null) => void;
  total: number;
  /** The line of the table's headers, 0 for none. */
  headerLine: number;
  /** Whether the page offers the confirm, which writes the rows that are not shown too. */
  hasButton: boolean;
}) {
  const labels = rowLookLabels(headerLine);
  return (
    <div className="px-4 py-3 border-b border-gray-200 space-y-2">
      <div role="group" aria-label="Show" className="flex flex-wrap gap-2">
        <FilterButton isPicked={picked === null} onClick={() => onPick(null)}>{`Every device (${total})`}</FilterButton>
        {[...looks].map(([look, rows]) => (
          <FilterButton key={look} isPicked={picked === look} onClick={() => onPick(look)}>
            {`${labels[look]} (${rows.size})`}
          </FilterButton>
        ))}
      </div>
      <p role="status" className="text-sm text-gray-700">
        {shownText(picked === null ? total : (looks.get(picked)?.size ?? 0), total, hasButton)}
      </p>
    </div>
  );
}

const shownText = (shown: number, total: number, hasButton: boolean) =>
  shown === total
    ? `The list shows every device of the plan: ${total}.`
    : `The list shows ${shown} of ${countedDevices(total)}; ${total - shown} not shown.${hasButton ? " The button below creates devices whether the list shows them or not." : ""}`;

function FilterButton({ isPicked, onClick, children }: { isPicked: boolean; onClick: () => void; children: string }) {
  return (
    <button
      type="button"
      aria-pressed={isPicked}
      onClick={onClick}
      className={cn(
        "px-2.5 py-1 rounded-lg border text-xs font-medium transition-colors focus:outline-none focus:ring-2 focus:ring-blue-500",
        isPicked ? "border-blue-600 bg-blue-600 text-white" : "border-gray-300 bg-white text-gray-700 hover:bg-gray-50",
      )}
    >
      {children}
    </button>
  );
}

/** Under a filtered list, whose start may be far above. */
export function HiddenRows({ hidden, onShowAll }: { hidden: number; onShowAll: () => void }) {
  return (
    <p className="px-4 py-3 border-t border-gray-200 text-sm text-gray-700">
      {countedDevices(hidden)} not shown.{" "}
      <button type="button" onClick={onShowAll} className="text-blue-600 hover:underline focus:outline-none focus:ring-2 focus:ring-blue-500">
        Show every device
      </button>
    </p>
  );
}
