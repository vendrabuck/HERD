import { EndNotice, ModelTextBox } from "@/components/admin/device-plans/PlanText";
import { Button } from "@/components/ui/Button";
import { Card, CardHeader } from "@/components/ui/Card";
import type { useConfirmPlan } from "@/hooks/useConfirmPlan";
import { acceptedRows, countedDevices, isSendable, missingPasswords, PLAN_REMARK_MAX, restOf } from "@/lib/devicePlans";
import type { DevicePlan } from "@/types/devicePlan.types";

/** The remark that asks for a new plan in place of an open one. */
export function RefineCard({
  remark,
  onChange,
  onRefine,
  refusal,
  aiOffReason,
  isPending,
  isBusy,
}: {
  remark: string;
  onChange: (remark: string) => void;
  onRefine: () => void;
  refusal: string | null;
  aiOffReason: string | null;
  isPending: boolean;
  isBusy: boolean;
}) {
  return (
    <Card>
      <CardHeader title="Refine the plan" />
      <div className="p-4 space-y-4">
        <ModelTextBox
          id="plan-remark"
          label="What should change"
          hint="The assistant makes a new plan, which replaces this one on the page."
          value={remark}
          onChange={onChange}
          max={PLAN_REMARK_MAX}
          rows={3}
          disabled={isBusy}
        />
        {refusal && <EndNotice>{refusal}</EndNotice>}
        {aiOffReason && <p className="text-sm text-gray-600">{aiOffReason}</p>}
        <Button
          variant="outline"
          disabled={isBusy || aiOffReason !== null || !isSendable(remark, PLAN_REMARK_MAX)}
          aria-busy={isPending}
          onClick={onRefine}
        >
          {isPending ? "Refining..." : "Refine plan"}
        </Button>
      </div>
    </Card>
  );
}

/** The one button that has devices created, and beside it why it is held or what it leaves out. */
export function ConfirmBar({
  plan,
  confirming,
  isBusy,
  isRefining,
  isReadingEarlier,
}: {
  plan: DevicePlan;
  confirming: ReturnType<typeof useConfirmPlan>;
  isBusy: boolean;
  isRefining: boolean;
  /** What changed since the plan before is not marked yet, so the list is not whole. */
  isReadingEarlier: boolean;
}) {
  const accepted = acceptedRows(plan).length;
  const missing = missingPasswords(plan, confirming.typed);
  const refused = plan.rows.length - accepted;
  const hint = confirmHint(accepted, refused, missing, isRefining, isReadingEarlier);
  // In a long list the devices left out are far from the button, so what else holds it does not hide their count.
  const isCountOwed = plan.source_table !== undefined && accepted > 0 && refused > 0 && hint !== leftOutText(refused);
  return (
    <div className="flex flex-wrap items-center gap-3">
      {accepted > 0 && (
        <Button
          onClick={() => void confirming.confirm()}
          disabled={isBusy || isReadingEarlier || missing > 0}
          aria-busy={confirming.isPending}
          aria-describedby="plan-confirm-hint"
        >
          {confirming.isPending ? "Creating..." : `Create ${countedDevices(accepted)}`}
        </Button>
      )}
      <p id="plan-confirm-hint" className="text-sm text-gray-600">
        {isCountOwed && `${leftOutText(refused)} `}
        {hint}
      </p>
    </div>
  );
}

function confirmHint(accepted: number, refused: number, missing: number, isRefining: boolean, isReadingEarlier: boolean): string {
  if (accepted === 0) return "Every device of this plan is left out, so there is nothing to create.";
  if (isRefining) return "Wait for the new plan, or for the refinement to end.";
  if (isReadingEarlier) return "Wait until the list shows what changed.";
  if (missing > 0) return missing === 1 ? "Type the missing password first." : "Type the missing passwords first.";
  return refused === 0 ? "" : leftOutText(refused);
}

const leftOutText = (refused: number) => `${countedDevices(refused)} left out. The list says why.`;

/** What is left to do with a plan that was written: its rest, and its rows not known. */
export function EndedPlan({
  plan,
  onAgain,
  refusal,
  isPlanning,
  onLookAgain,
  isReading,
}: {
  plan: DevicePlan;
  onAgain: () => void;
  refusal: string | null;
  isPlanning: boolean;
  onLookAgain: () => void;
  isReading: boolean;
}) {
  return (
    <div className="space-y-4">
      {refusal && <EndNotice>{refusal}</EndNotice>}
      <div className="flex flex-wrap items-center gap-3">
        {plan.mine && restOf(plan).length > 0 && (
          <Button
            disabled={isPlanning}
            aria-busy={isPlanning}
            onClick={onAgain}
          >
            {isPlanning ? "Planning..." : "Plan the rest again"}
          </Button>
        )}
        {(plan.outcomes.not_known ?? 0) > 0 && (
          <>
            <Button variant="outline" disabled={isReading} aria-busy={isReading} onClick={onLookAgain}>
              {isReading ? "Looking..." : "Look again"}
            </Button>
            <p className="text-sm text-gray-600">
              Not known is not a failure: HERD looks in the inventory again for these devices.
            </p>
          </>
        )}
      </div>
    </div>
  );
}
