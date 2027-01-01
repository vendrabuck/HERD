import { useCallback, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { devicePlanKey } from "@/api/devicePlans";
import type { LostAnswers } from "@/hooks/useLostAnswers";
import { useOneSend } from "@/hooks/useOneSend";
import { countedDevices, NEW_PLAN_LOST_TEXT, planFailureText } from "@/lib/devicePlans";
import type { NewPlanKind } from "@/lib/lostPlans";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { REFUSES_WITH_A_CODE } from "@/lib/removalOutcome";
import { toastErrorUntilDismissed, toastSuccessUntilDismissed } from "@/lib/toastUntilDismissed";
import type { DevicePlan } from "@/types/devicePlan.types";

/**
 * A request that makes a new plan: a draft, a refinement, or a plan of the rest of `from`.
 * One at a time (`useOneSend`). `isPending` is true from the click on, since `lost` first
 * reads the list, which it needs to tell the new plan from an older one. The new plan is
 * handed to `onPlan` only while the screen the request was sent from is still there; a person
 * who went elsewhere meanwhile, which `isHere` can say too, is told in a toast and stays where
 * they are. `refusal` is what the service said to the last one that it refused. One that got
 * no usable answer goes to `lost`, which finds out what became of it.
 */
export function useNewPlan({
  kind,
  from,
  lost,
  onPlan,
  isHere = () => true,
  failureText = planFailureText,
}: {
  kind: NewPlanKind;
  from: string | null;
  lost: LostAnswers;
  onPlan: (plan: DevicePlan) => void;
  isHere?: () => boolean;
  /** The words of a failed request, where a kind of draft has more to say than `planFailureText`. */
  failureText?: typeof planFailureText;
}) {
  const queryClient = useQueryClient();
  const oneSend = useOneSend();
  const [refusal, setRefusal] = useState<string | null>(null);
  const [isPending, setIsPending] = useState(false);
  const { planAsked, planLost, planEnded } = lost;
  const ask = useCallback(
    (send: () => Promise<DevicePlan>) =>
      oneSend(async (isShown) => {
        setRefusal(null);
        setIsPending(true);
        const request = await planAsked(kind, from);
        try {
          const plan = await send();
          queryClient.setQueryData(devicePlanKey(plan.id), plan);
          planEnded(request, plan.id);
          if (isShown() && isHere()) onPlan(plan);
          else {
            toastSuccessUntilDismissed(
              `The plan of ${countedDevices(plan.devices)} is ready. It is in the list under Create with AI.`,
            );
          }
        } catch (err: unknown) {
          const isLost = REFUSES_WITH_A_CODE(err);
          const text = failureText(err, NEW_PLAN_LOST_TEXT);
          if (isLost) planLost(request);
          else planEnded(request, null);
          if (!(isShown() && isHere())) toastErrorUntilDismissed(`Create with AI: ${text}`, { className: BREAK_ANYWHERE_CLASS });
          else if (!isLost) setRefusal(text);
        } finally {
          setIsPending(false);
        }
      }),
    [oneSend, queryClient, planAsked, planLost, planEnded, kind, from, onPlan, isHere, failureText],
  );
  return { ask, refusal, isPending };
}
