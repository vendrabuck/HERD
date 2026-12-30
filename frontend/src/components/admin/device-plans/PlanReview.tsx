import { Fragment, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import toast from "react-hot-toast";
import {
  devicePlanKey,
  useConfirmDevicePlan,
  useEarlierDevicePlan,
  usePlanDevicesAgain,
  useRefineDevicePlan,
} from "@/api/devicePlans";
import { PlanPasswords } from "@/components/admin/device-plans/PlanPasswords";
import { PlanRows } from "@/components/admin/device-plans/PlanRows";
import { ModelTextBox, PlanNotice } from "@/components/admin/device-plans/PlanText";
import { Button } from "@/components/ui/Button";
import { Card, CardHeader } from "@/components/ui/Card";
import { ReadFailure } from "@/components/ui/ReadFailure";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { TopoBadge } from "@/components/ui/TopoBadge";
import { useNewPlan } from "@/hooks/useNewPlan";
import { useOneSend } from "@/hooks/useOneSend";
import { loadState } from "@/lib/loadState";
import { cn } from "@/lib/cn";
import {
  acceptedRows,
  CONFIRM_LOST_ELSEWHERE_TEXT,
  CONFIRM_LOST_TEXT,
  confirmBody,
  countedDevices,
  isDevicePlan,
  isSendable,
  missingPasswords,
  namesByCaseAlone,
  NO_PASSWORDS,
  outcomeSummary,
  planChanges,
  PLAN_REMARK_MAX,
  type PlanChanges,
  planFailureText,
  STATE_LABELS,
} from "@/lib/devicePlans";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import { REFUSES_WITH_A_CODE } from "@/lib/removalOutcome";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import type { DevicePlan } from "@/types/devicePlan.types";

/** The text or remark a plan was made from, while this page still has it. */
export interface HeldText {
  planId: string;
  text: string;
}

/**
 * One stored plan: every row and value, what the person does with an open plan of their
 * own (refine it, type its passwords, confirm it once), and after the confirm what became
 * of each row. It is mounted anew for each plan, so what was typed for one plan never
 * reaches another.
 */
export function PlanReview({
  plan,
  heldText,
  onNewPlan,
  aiOffReason,
  confirmLost,
  onConfirmLost,
  onLookAgain,
  isReading,
}: {
  plan: DevicePlan;
  heldText: HeldText | null;
  onNewPlan: (plan: DevicePlan, text: string | null) => void;
  aiOffReason: string | null;
  confirmLost: boolean;
  onConfirmLost: (lost: boolean) => void;
  onLookAgain: () => void;
  isReading: boolean;
}) {
  const queryClient = useQueryClient();
  const confirmRequest = useConfirmDevicePlan();
  const refineRequest = useRefineDevicePlan();
  const againRequest = usePlanDevicesAgain();
  const [remark, setRemark] = useState("");
  const [typed, setTyped] = useState(NO_PASSWORDS);
  const [refusal, setRefusal] = useState<string | null>(null);
  const oneConfirm = useOneSend();
  const refinement = useNewPlan((made) => onNewPlan(made, remark));
  const rest = useNewPlan((made) => onNewPlan(made, null));
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), []);

  // Confirmed elsewhere meanwhile: what was typed here has nowhere to go.
  if (plan.state !== "open" && typed !== NO_PASSWORDS && !confirmRequest.isPending) setTyped(NO_PASSWORDS);

  const accepted = acceptedRows(plan).length;
  const missing = missingPasswords(plan, typed);
  // Such a line holds a credential: it is shown while it can still help, and no longer.
  const isHeld = heldText?.planId === plan.id && plan.state === "open";
  const isBusy = confirmRequest.isPending || refineRequest.isPending || againRequest.isPending;
  const canChange = plan.mine && plan.state === "open";
  const earlierQuery = useEarlierDevicePlan(canChange ? plan.from_plan_id : null);
  const isEarlierRead = loadState(earlierQuery, undefined, isDevicePlan) === "loaded";
  const earlier = isEarlierRead ? (earlierQuery.data ?? null) : null;
  const changes = canChange && earlier !== null ? planChanges(earlier, plan) : null;
  const notCreated = (plan.outcomes.refused ?? 0) + (plan.outcomes.not_tried ?? 0);

  // The only place that has devices written: the plan on screen, by its id and
  // fingerprint, with what was typed, which is forgotten however the request ends.
  const confirm = () =>
    oneConfirm(async (isShown) => {
      setRefusal(null);
      onConfirmLost(false);
      try {
        const done = await confirmRequest.request({ id: plan.id, body: confirmBody(plan, typed) });
        queryClient.setQueryData(devicePlanKey(plan.id), done);
        // The button that had the focus is gone; the results are under the heading.
        if (isShown()) heading.current?.focus();
        else if (done.problem !== null) {
          toastErrorUntilDismissed(`Create with AI: ${done.problem}`, { className: BREAK_ANYWHERE_CLASS });
        } else toast.success(`Create with AI: ${outcomeSummary(done) || "the devices are being created"}.`);
      } catch (err: unknown) {
        const lost = REFUSES_WITH_A_CODE(err);
        if (!isShown()) {
          toastErrorUntilDismissed(`Create with AI: ${planFailureText(err, CONFIRM_LOST_ELSEWHERE_TEXT)}`, {
            className: BREAK_ANYWHERE_CLASS,
          });
        } else if (lost) onConfirmLost(true);
        else setRefusal(planFailureText(err, CONFIRM_LOST_TEXT));
      } finally {
        setTyped(NO_PASSWORDS);
      }
    });

  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <h3
          ref={heading}
          tabIndex={-1}
          className={cn("text-base font-semibold text-gray-900 focus:outline-none", BREAK_ANYWHERE_CLASS)}
        >
          Plan of {countedDevices(plan.devices)} from the template <bdi>{containedText(plan.template_name)}</bdi>
        </h3>
        <TopoBadge type={plan.topology_type} />
        <StatusBadge status={`PLAN_${plan.state}`} label={STATE_LABELS[plan.state]} />
      </div>
      <p className={cn("text-sm text-gray-600", BREAK_ANYWHERE_CLASS)}>
        Made by <bdi>{containedText(plan.person)}</bdi> on {new Date(plan.created_at).toLocaleString()}.
        {plan.confirmed_by !== null && plan.confirmed_at !== null && (
          <>
            {" "}
            Confirmed by <bdi>{containedText(plan.confirmed_by)}</bdi> on{" "}
            {new Date(plan.confirmed_at).toLocaleString()}.
          </>
        )}
      </p>

      {plan.problem !== null && <PlanNotice tone="error">{plan.problem}</PlanNotice>}
      <p role="status" className="text-sm text-gray-900">
        {plan.state === "confirmed" && "The devices are being created. This page shows each result when it is known."}
        {plan.state === "done" && `${outcomeSummary(plan)}.`}
      </p>
      <MaskedLines lines={plan.masked_lines} text={isHeld ? heldText.text : null} />
      {canChange && <CaseNames groups={namesByCaseAlone(plan)} />}
      {/* It can repeat what was pasted, so it is for the review of the person who pasted it. */}
      {canChange && plan.explanation !== "" && (
        <Card>
          <CardHeader title="What the assistant wrote" />
          <p className={cn("p-4 text-sm text-gray-700 whitespace-pre-wrap", BREAK_ANYWHERE_CLASS)}>
            <bdi>{plan.explanation}</bdi>
          </p>
        </Card>
      )}

      <ReadFailure
        what="the plan this one was made from"
        query={earlierQuery}
        isValid={isDevicePlan}
        note="What this plan changed in it is not marked."
      />
      {earlier !== null && changes !== null && <MadeFrom earlier={earlier} changes={changes} />}
      <PlanRows plan={plan} changes={changes} />

      {canChange && (
        <>
          <Card>
            <CardHeader title="Refine the plan" />
            <div className="p-4 space-y-4">
              <ModelTextBox
                id="plan-remark"
                label="What should change"
                hint="The assistant makes a new plan, which replaces this one on the page."
                value={remark}
                onChange={setRemark}
                max={PLAN_REMARK_MAX}
                rows={3}
                disabled={isBusy}
              />
              {refinement.failure && <PlanNotice tone="error">{refinement.failure}</PlanNotice>}
              {aiOffReason && <p className="text-sm text-gray-600">{aiOffReason}</p>}
              <Button
                variant="outline"
                disabled={isBusy || aiOffReason !== null || !isSendable(remark, PLAN_REMARK_MAX)}
                aria-busy={refineRequest.isPending}
                onClick={() =>
                  void refinement.ask(() => refineRequest.request({ id: plan.id, body: { remark } }))
                }
              >
                {refineRequest.isPending ? "Refining..." : "Refine plan"}
              </Button>
            </div>
          </Card>

          <PlanPasswords plan={plan} typed={typed} onChange={setTyped} disabled={isBusy} />

          {confirmLost && <PlanNotice tone="error">{CONFIRM_LOST_TEXT}</PlanNotice>}
          {refusal && <PlanNotice tone="error">{refusal}</PlanNotice>}
          <div className="flex flex-wrap items-center gap-3">
            {accepted > 0 && (
              <Button
                onClick={() => void confirm()}
                disabled={isBusy || missing > 0}
                aria-busy={confirmRequest.isPending}
                aria-describedby="plan-confirm-hint"
              >
                {confirmRequest.isPending ? "Creating..." : `Create ${countedDevices(accepted)}`}
              </Button>
            )}
            <p id="plan-confirm-hint" className="text-sm text-gray-600">
              {confirmHint(accepted, plan.refused, missing, refineRequest.isPending)}
            </p>
          </div>
        </>
      )}

      {plan.state === "done" && (
        <div className="space-y-4">
          {rest.failure && <PlanNotice tone="error">{rest.failure}</PlanNotice>}
          <div className="flex flex-wrap items-center gap-3">
            {plan.mine && notCreated > 0 && (
              <Button
                disabled={isBusy}
                aria-busy={againRequest.isPending}
                onClick={() => void rest.ask(() => againRequest.request(plan.id))}
              >
                {againRequest.isPending ? "Planning..." : "Plan the rest again"}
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
      )}
    </>
  );
}

function confirmHint(accepted: number, refused: number, missing: number, isRefining: boolean): string {
  if (accepted === 0) return "Every device of this plan is left out, so there is nothing to create.";
  if (isRefining) return "Wait for the new plan, or for the refinement to end.";
  if (missing > 0) return missing === 1 ? "Type the missing password first." : "Type the missing passwords first.";
  return refused === 0 ? "" : `${countedDevices(refused)} left out. The list says why.`;
}

function CaseNames({ groups }: { groups: string[][] }) {
  if (groups.length === 0) return null;
  return (
    <PlanNotice tone="warning">
      Names that differ only in case are different devices: <bdi>{containedText(groups.flat().join(", "))}</bdi>.
    </PlanNotice>
  );
}

/** Which plan this one was made from, by its time, and which rows are not in it any more. */
function MadeFrom({ earlier, changes }: { earlier: DevicePlan; changes: PlanChanges }) {
  return (
    <p className={cn("text-sm text-gray-700", BREAK_ANYWHERE_CLASS)}>
      Made from the plan of {new Date(earlier.created_at).toLocaleString()}. What is new or changed since is marked in the list.
      {changes.removed.length > 0 && (
        <>
          {" "}
          No longer in the plan:{" "}
          {changes.removed.map((name, index) => (
            <Fragment key={index}>
              {index > 0 && ", "}
              <bdi className="font-medium">{name === "" ? "a row with no name" : containedText(name)}</bdi>
            </Fragment>
          ))}
          .
        </>
      )}
    </p>
  );
}

/** The lines the credential mask cut, with their text while the page still has it. */
function MaskedLines({ lines, text }: { lines: readonly number[]; text: string | null }) {
  if (lines.length === 0) return null;
  const held = text?.split("\n");
  return (
    <PlanNotice tone="warning">
      <p>
        HERD hid a credential from the AI model, and with it the rest of {lines.length === 1 ? "its line" : "each line"}:{" "}
        {lines.length === 1 ? "line" : "lines"} {lines.join(", ")} of the text. Check what the plan says of{" "}
        {lines.length === 1 ? "it" : "them"}. Next time leave a password out, or put it last on its line.
      </p>
      {held && (
        <ul className="mt-2 font-mono text-xs">
          {lines.map((line) => (
            <li key={line} className="whitespace-pre-wrap">
              {line}: <bdi>{held[line - 1] ?? ""}</bdi>
            </li>
          ))}
        </ul>
      )}
    </PlanNotice>
  );
}
