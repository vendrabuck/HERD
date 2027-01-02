import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import { usePlanDevicesAgain, useRefineDevicePlan } from "@/api/devicePlans";
import { EarlierPlans } from "@/components/admin/device-plans/EarlierPlans";
import { LostConfirm, LostPlans } from "@/components/admin/device-plans/LostAnswers";
import { ConfirmBar, EndedPlan, RefineCard } from "@/components/admin/device-plans/PlanActions";
import { NewTemplate, TemplateSteps, WriteOrder } from "@/components/admin/device-plans/NewTemplate";
import { PlanName } from "@/components/admin/device-plans/PlanName";
import { PlanPasswords } from "@/components/admin/device-plans/PlanPasswords";
import { PlanRows } from "@/components/admin/device-plans/PlanRows";
import { ChangeMapping, PlanSource } from "@/components/admin/device-plans/PlanSource";
import { EndNotice, MaskedLines, PlanNotice } from "@/components/admin/device-plans/PlanText";
import { StoredText } from "@/components/admin/device-plans/StoredText";
import { Card, CardHeader } from "@/components/ui/Card";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { TopoBadge } from "@/components/ui/TopoBadge";
import { useConfirmPlan } from "@/hooks/useConfirmPlan";
import { useEarlierPlans } from "@/hooks/useEarlierPlans";
import type { LostAnswers } from "@/hooks/useLostAnswers";
import { useNewPlan } from "@/hooks/useNewPlan";
import { cn } from "@/lib/cn";
import { endSummary, namesByCaseAlone, STATE_LABELS } from "@/lib/devicePlans";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type { DevicePlan, PlannedTemplate } from "@/types/devicePlan.types";

/** The text or remark a plan was made from, while this page still has it. */
export interface HeldText {
  planId: string;
  text: string;
}

/** What the page still holds of the table a plan was made from (`useTableDraft`). */
export interface HeldTable {
  /** Whether the table it holds, as it was read, is the one of this plan. */
  isOf: boolean;
  /** A draft is out, and nothing of its table changes until it ends. */
  isBusy: boolean;
  onChange: (plan: DevicePlan) => void;
  /** The plan was written, and is not `isOf` the table after that. */
  onWritten: () => void;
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
  lost,
  heldTable,
  onChangeTemplate,
  onLookAgain,
  isReading,
}: {
  plan: DevicePlan;
  heldText: HeldText | null;
  onNewPlan: (plan: DevicePlan, text: string | null) => void;
  aiOffReason: string | null;
  lost: LostAnswers;
  heldTable: HeldTable;
  onChangeTemplate: (template: PlannedTemplate) => void;
  onLookAgain: () => void;
  isReading: boolean;
}) {
  const refineRequest = useRefineDevicePlan();
  const againRequest = usePlanDevicesAgain();
  const [remark, setRemark] = useState("");
  const refinement = useNewPlan({ kind: "refinement", from: plan.id, lost, onPlan: (made) => onNewPlan(made, remark) });
  const rest = useNewPlan({ kind: "rest", from: plan.id, lost, onPlan: (made) => onNewPlan(made, null) });
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), []);
  // The button that had the focus is gone then; the results are under the heading.
  const toHeading = useCallback(() => heading.current?.focus(), []);
  const confirming = useConfirmPlan(plan, toHeading, () => lost.confirmLost(plan.id), heldTable.onWritten);

  // Such a line holds a credential: it is shown while it can still help, and no longer.
  const isHeld = heldText?.planId === plan.id && plan.state === "open";
  const isBusy = confirming.isPending || refinement.isPending || rest.isPending;
  const canChange = plan.mine && plan.state === "open";
  const before = useEarlierPlans(plan, canChange);
  const template = plan.new_template;
  const hasDevices = plan.devices > 0;
  // Other devices go on the plan of the template alone, so that no draft reads as a refinement of another.
  const base = hasDevices ? (before.earlier?.base ?? null) : plan;
  const isWritten = heldTable.isOf && plan.state !== "open";
  const { onWritten } = heldTable;
  useEffect(() => {
    if (isWritten) onWritten();
  }, [isWritten, onWritten]);

  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <h3
          ref={heading}
          tabIndex={-1}
          className={cn("text-base font-semibold text-gray-900 focus:outline-none", BREAK_ANYWHERE_CLASS)}
        >
          Plan of <PlanName plan={plan} from="from the template" />
        </h3>
        {plan.topology_type !== null && <TopoBadge type={plan.topology_type} />}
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
        {plan.state === "confirmed" &&
          `${template === undefined ? "The devices are" : hasDevices ? "The template, and then its devices, are" : "The template is"} being created. This page shows each result when it is known.`}
        {plan.state === "done" && `${endSummary(plan)}.`}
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

      <EarlierPlans {...before} />
      {template !== undefined && <NewTemplate plan={plan} template={template} />}
      {plan.source_table !== undefined && <PlanSource plan={plan} source={plan.source_table} />}
      {(hasDevices || template === undefined) && <PlanRows plan={plan} changes={before.changes} />}
      <LostPlans lost={lost.plans} from={plan.id} reading={null} />

      {canChange && (
        <>
          {plan.source_table !== undefined ? (
            <ChangeMapping
              onChange={heldTable.isOf ? () => heldTable.onChange(plan) : null}
              isBusy={isBusy || heldTable.isBusy}
              where={template === undefined ? undefined : "draft other devices below"}
            />
          ) : (
            hasDevices && (
              <RefineCard
                remark={remark}
                onChange={setRemark}
                onRefine={() => void refinement.ask(() => refineRequest.request({ id: plan.id, body: { remark } }))}
                refusal={refinement.refusal}
                aiOffReason={aiOffReason}
                isPending={refinement.isPending}
                isBusy={isBusy}
              />
            )
          )}
          {template !== undefined && (
            <TemplateSteps
              plan={plan}
              devicesOn={base?.state === "open" ? base.id : null}
              isBusy={isBusy}
              onChange={() => onChangeTemplate(template)}
            />
          )}
          <PlanPasswords
            plan={plan}
            typed={confirming.typed}
            onChange={confirming.setTyped}
            disabled={isBusy}
          />
        </>
      )}
      <LostConfirm plan={plan} at={canChange ? lost.confirms.get(plan.id) : undefined} onEnd={toHeading} />
      {canChange && (
        <>
          {confirming.refusal && <EndNotice>{confirming.refusal}</EndNotice>}
          {template !== undefined && <WriteOrder plan={plan} />}
          <ConfirmBar
            plan={plan}
            confirming={confirming}
            isBusy={isBusy}
            isRefining={refinement.isPending}
            isReadingEarlier={before.isLoading}
          />
        </>
      )}

      {plan.state === "done" && (
        <EndedPlan
          plan={plan}
          onAgain={() => void rest.ask(() => againRequest.request(plan.id))}
          refusal={rest.refusal}
          isPlanning={rest.isPending}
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
      Names that differ only in case are different devices:{" "}
      {groups.flat().map((name, index) => (
        <Fragment key={name}>
          {index > 0 && ", "}
          <StoredText>{name}</StoredText>
        </Fragment>
      ))}
      .
    </PlanNotice>
  );
}
