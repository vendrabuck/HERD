import { countedDevices } from "@/lib/devicePlans";
import { containedText } from "@/lib/operatorText";
import type { DevicePlanSummary } from "@/types/devicePlan.types";

/** What a plan creates, in the words of its heading, of the list, and of a link to it. */
export function PlanName({
  plan,
  from = "from",
  isFirst = false,
}: {
  plan: Pick<DevicePlanSummary, "creates_template" | "devices" | "template_name">;
  /** What stands between the devices and the name of a stored template. */
  from?: string;
  /** Whether it begins the sentence. */
  isFirst?: boolean;
}) {
  const name = <bdi>{containedText(plan.template_name)}</bdi>;
  if (plan.creates_template !== true) {
    return (
      <>
        {countedDevices(plan.devices)} {from} {name}
      </>
    );
  }
  return (
    <>
      {isFirst ? "New" : "the new"} template {name}
      {plan.devices > 0 && ` and ${countedDevices(plan.devices)}`}
    </>
  );
}
