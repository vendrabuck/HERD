import { Fragment, useEffect, useRef, useState } from "react";
import { useEarlierDevicePlan, usePlanDevicesAgain, useRefineDevicePlan } from "@/api/devicePlans";
import { ConfirmBar, EndedPlan, RefineCard } from "@/components/admin/device-plans/PlanActions";
import { PlanPasswords } from "@/components/admin/device-plans/PlanPasswords";
import { PlanRows } from "@/components/admin/device-plans/PlanRows";
import { PlanNotice } from "@/components/admin/device-plans/PlanText";
import { Card, CardHeader } from "@/components/ui/Card";
import { ReadFailure } from "@/components/ui/ReadFailure";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { TopoBadge } from "@/components/ui/TopoBadge";
import { useConfirmPlan } from "@/hooks/useConfirmPlan";
import { useNewPlan } from "@/hooks/useNewPlan";
import { cn } from "@/lib/cn";
import {
  CONFIRM_LOST_TEXT,
  countedDevices,
  isDevicePlan,
  namesByCaseAlone,
  outcomeSummary,
  planChanges,
  STATE_LABELS,
  type PlanChanges,
} from "@/lib/devicePlans";
import { loadState } from "@/lib/loadState";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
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
  const refineRequest = useRefineDevicePlan();
  const againRequest = usePlanDevicesAgain();
  const [remark, setRemark] = useState("");
  const refinement = useNewPlan((made) => onNewPlan(made, remark));
  const rest = useNewPlan((made) => onNewPlan(made, null));
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), []);
  // The button that had the focus is gone then; the results are under the heading.
  const confirming = useConfirmPlan(plan, () => heading.current?.focus(), onConfirmLost);

  // Such a line holds a credential: it is shown while it can still help, and no longer.
  const isHeld = heldText?.planId === plan.id && plan.state === "open";
  const isBusy = confirming.isPending || refineRequest.isPending || againRequest.isPending;
  const canChange = plan.mine && plan.state === "open";
  const earlierQuery = useEarlierDevicePlan(canChange ? plan.from_plan_id : null);
  const isEarlierRead = loadState(earlierQuery, undefined, isDevicePlan) === "loaded";
  const earlier = isEarlierRead ? (earlierQuery.data ?? null) : null;
  const changes = canChange && earlier !== null ? planChanges(earlier, plan) : null;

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
          <RefineCard
            remark={remark}
            onChange={setRemark}
            onRefine={() => void refinement.ask(() => refineRequest.request({ id: plan.id, body: { remark } }))}
            failure={refinement.failure}
            aiOffReason={aiOffReason}
            isPending={refineRequest.isPending}
            isBusy={isBusy}
          />
          <PlanPasswords
            plan={plan}
            typed={confirming.typed}
            onChange={confirming.setTyped}
            disabled={isBusy}
          />
          {confirmLost && <PlanNotice tone="error">{CONFIRM_LOST_TEXT}</PlanNotice>}
          {confirming.refusal && <PlanNotice tone="error">{confirming.refusal}</PlanNotice>}
          <ConfirmBar plan={plan} confirming={confirming} isBusy={isBusy} isRefining={refineRequest.isPending} />
        </>
      )}

      {plan.state === "done" && (
        <EndedPlan
          plan={plan}
          onAgain={() => void rest.ask(() => againRequest.request(plan.id))}
          failure={rest.failure}
          isPlanning={againRequest.isPending}
          onLookAgain={onLookAgain}
          isReading={isReading}
        />
      )}
    </>
  );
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
