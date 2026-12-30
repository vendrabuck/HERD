import { useCallback, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { devicePlanKey } from "@/api/devicePlans";
import { useOneSend } from "@/hooks/useOneSend";
import { countedDevices, NEW_PLAN_LOST_TEXT, planFailureText } from "@/lib/devicePlans";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { toastErrorUntilDismissed, toastSuccessUntilDismissed } from "@/lib/toastUntilDismissed";
import type { DevicePlan } from "@/types/devicePlan.types";

/**
 * A request that makes a new plan: a draft, a refinement, or a plan of the rest. One at a
 * time (`useOneSend`). The new plan is handed to `onPlan` only while the screen the request
 * was sent from is still there; a person who went elsewhere meanwhile, which `isHere` can
 * say too, is told in a toast and stays where they are. `failure` is what the last one that
 * made no plan said.
 */
export function useNewPlan(onPlan: (plan: DevicePlan) => void, isHere: () => boolean = () => true) {
  const queryClient = useQueryClient();
  const oneSend = useOneSend();
  const [failure, setFailure] = useState<string | null>(null);
  const ask = useCallback(
    (send: () => Promise<DevicePlan>) =>
      oneSend(async (isShown) => {
        setFailure(null);
        try {
          const plan = await send();
          queryClient.setQueryData(devicePlanKey(plan.id), plan);
          if (isShown() && isHere()) onPlan(plan);
          else {
            toastSuccessUntilDismissed(
              `The plan of ${countedDevices(plan.devices)} is ready. It is in the list under Create with AI.`,
            );
          }
        } catch (err: unknown) {
          const text = planFailureText(err, NEW_PLAN_LOST_TEXT);
          if (isShown() && isHere()) setFailure(text);
          else toastErrorUntilDismissed(`Create with AI: ${text}`, { className: BREAK_ANYWHERE_CLASS });
        }
      }),
    [oneSend, queryClient, onPlan, isHere],
  );
  return { ask, failure };
}
