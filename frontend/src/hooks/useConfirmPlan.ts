import { useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import toast from "react-hot-toast";
import { devicePlanKey, useConfirmDevicePlan } from "@/api/devicePlans";
import { useOneSend } from "@/hooks/useOneSend";
import {
  beingCreatedText,
  confirmBody,
  confirmLostElsewhereText,
  confirmLostText,
  endSummary,
  NO_PASSWORDS,
  planFailureText,
} from "@/lib/devicePlans";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { REFUSES_WITH_A_CODE } from "@/lib/removalOutcome";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import type { DevicePlan, DevicePlanWrites } from "@/types/devicePlan.types";

/**
 * The one confirm of the plan on screen, and the passwords typed for it, which live here
 * and nowhere else (AI-PLAN-21, AI-PLAN-22). `onDone` runs when it was answered and the plan
 * is still on screen, `onWritten` when it was answered and the person has gone on; `onLost`
 * when it got no usable answer, on screen or not.
 */
export function useConfirmPlan(plan: DevicePlan, onDone: () => void, onLost: () => void, onWritten: () => void) {
  const queryClient = useQueryClient();
  const { request, isPending } = useConfirmDevicePlan();
  const oneSend = useOneSend();
  const [typed, setTyped] = useState(NO_PASSWORDS);
  const [refusal, setRefusal] = useState<string | null>(null);
  // The page draws the written plan a moment after the answer; a press in between sends nothing.
  const isWritten = useRef(false);

  // Confirmed elsewhere meanwhile: what was typed here has nowhere to go.
  if (plan.state !== "open" && typed !== NO_PASSWORDS && !isPending) setTyped(NO_PASSWORDS);

  // The only place that has devices written: the plan on screen, by its id and
  // fingerprint, with what was typed, which is forgotten however the request ends.
  // `writes` are the counts the pressed button showed.
  const confirm = (writes: DevicePlanWrites) =>
    oneSend(async (isShown) => {
      if (isWritten.current) return;
      setRefusal(null);
      try {
        const done = await request({ id: plan.id, body: confirmBody(plan, typed, writes) });
        isWritten.current = true;
        queryClient.setQueryData(devicePlanKey(plan.id), done);
        if (isShown()) return onDone();
        onWritten();
        if (done.problem !== null) {
          toastErrorUntilDismissed(`Create with AI: ${done.problem}`, { className: BREAK_ANYWHERE_CLASS });
        } else toast.success(`Create with AI: ${endSummary(done) || beingCreatedText(done)}.`);
      } catch (err: unknown) {
        const isLost = REFUSES_WITH_A_CODE(err);
        if (isLost) onLost();
        if (!isShown()) {
          toastErrorUntilDismissed(`Create with AI: ${planFailureText(err, confirmLostElsewhereText(plan))}`, {
            className: BREAK_ANYWHERE_CLASS,
          });
        } else if (!isLost) setRefusal(planFailureText(err, confirmLostText(plan)));
      } finally {
        setTyped(NO_PASSWORDS);
      }
    });

  return { confirm, isPending, typed, setTyped, refusal };
}
