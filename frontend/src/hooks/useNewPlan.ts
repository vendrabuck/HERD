import { useCallback, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { devicePlanKey } from "@/api/devicePlans";
import type { LostAnswers } from "@/hooks/useLostAnswers";
import { useOneSend } from "@/hooks/useOneSend";
import { countedDevices, NEW_PLAN_LOST_TEXT, planFailureText, type NewPlanKind } from "@/lib/devicePlans";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { REFUSES_WITH_A_CODE } from "@/lib/removalOutcome";
import { toastErrorUntilDismissed, toastSuccessUntilDismissed } from "@/lib/toastUntilDismissed";
import type { DevicePlan } from "@/types/devicePlan.types";

/**
 * A request that makes a new plan: a draft, a refinement, or a plan of the rest of `from`.
 * One at a time (`useOneSend`). The new plan is handed to `onPlan` only while the screen the
 * request was sent from is still there; a person who went elsewhere meanwhile, which `isHere`
 * can say too, is told in a toast and stays where they are. `refusal` is what the service said
 * to the last one that it refused. One that got no usable answer goes to `lost`, which finds
 * out what became of it.
 */
export function useNewPlan({
  kind,
  from,
  lost,
  onPlan,
  isHere = () => true,
}: {
  kind: NewPlanKind;
  from: string | null;
  lost: LostAnswers;
  onPlan: (plan: DevicePlan) => void;
  isHere?: () => boolean;
}) {
  const queryClient = useQueryClient();
  const oneSend = useOneSend();
  const [refusal, setRefusal] = useState<string | null>(null);
  const { knownPlans, planLost, planAnswered } = lost;
  const ask = useCallback(
    (send: () => Promise<DevicePlan>) =>
      oneSend(async (isShown) => {
        setRefusal(null);
        const known = knownPlans();
        try {
          const plan = await send();
          queryClient.setQueryData(devicePlanKey(plan.id), plan);
          planAnswered(plan.id);
          if (isShown() && isHere()) onPlan(plan);
          else {
            toastSuccessUntilDismissed(
              `The plan of ${countedDevices(plan.devices)} is ready. It is in the list under Create with AI.`,
            );
          }
        } catch (err: unknown) {
          const isLost = REFUSES_WITH_A_CODE(err);
          const text = planFailureText(err, NEW_PLAN_LOST_TEXT);
          if (isLost) planLost(kind, from, known);
          if (!(isShown() && isHere())) toastErrorUntilDismissed(`Create with AI: ${text}`, { className: BREAK_ANYWHERE_CLASS });
          else if (!isLost) setRefusal(text);
        }
      }),
    [oneSend, queryClient, knownPlans, planLost, planAnswered, kind, from, onPlan, isHere],
  );
  return { ask, refusal };
}
