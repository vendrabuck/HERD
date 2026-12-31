import { Link } from "react-router-dom";
import { EndNotice, PlanNotice } from "@/components/admin/device-plans/PlanText";
import {
  CONFIRM_LOST_TEXT,
  countedDevices,
  CREATE_WITH_AI_PATH,
  LOST_PLAN_KINDS,
  LOST_PLAN_LATE_TEXT,
  LOST_PLAN_READING_TEXT,
  NEW_PLAN_LOST_TEXT,
  READ_AGAIN_TEXT,
  type LostPlan,
} from "@/lib/devicePlans";
import { containedText } from "@/lib/operatorText";
import { lastReadFailed, STATUS_POLL_STALE_THRESHOLD_MS, type ReadTimes } from "@/lib/statusPolling";

/**
 * What is known of each request for a new plan whose answer was lost: that it may still be
 * made, that a plan was made meanwhile, with a link to it, or that none has shown for long.
 * `reading` is the read that looks for them while the list is on screen, or null on a plan,
 * where only the requests made from that plan (`from`) are told and nothing is looked for.
 */
export function LostPlans({ lost, from, reading }: { lost: readonly LostPlan[]; from?: string; reading: ReadTimes | null }) {
  return lost
    .filter((each) => from === undefined || each.from === from)
    .map((each) => <LostPlanNotice key={each.at} lost={each} reading={reading} />);
}

function LostPlanNotice({ lost, reading }: { lost: LostPlan; reading: ReadTimes | null }) {
  const which = `${LOST_PLAN_KINDS[lost.kind]} of ${new Date(lost.at).toLocaleTimeString()}: `;
  if (lost.found !== null) {
    return (
      <PlanNotice tone="warning">
        {which}No usable answer came back, but a plan was made meanwhile.{" "}
        <Link
          to={`${CREATE_WITH_AI_PATH}?plan=${encodeURIComponent(lost.found.id)}`}
          className="font-medium underline hover:no-underline"
        >
          Open the plan of {countedDevices(lost.found.devices)} from <bdi>{containedText(lost.found.template_name)}</bdi>
        </Link>
        , made on {new Date(lost.found.created_at).toLocaleString()}.
      </PlanNotice>
    );
  }
  const isLate = reading !== null && reading.dataUpdatedAt - lost.at > STATUS_POLL_STALE_THRESHOLD_MS;
  return (
    <EndNotice>
      {which}
      {isLate ? LOST_PLAN_LATE_TEXT : NEW_PLAN_LOST_TEXT}
      {reading !== null && !isLate && ` ${LOST_PLAN_READING_TEXT}`}
      {reading !== null && lastReadFailed(reading) && ` The list could not be read just now. ${READ_AGAIN_TEXT}`}
    </EndNotice>
  );
}

/** A confirm of the plan on screen whose answer was lost, while the plan still reads as open. */
export function LostConfirm({ at }: { at: number | undefined }) {
  return at === undefined ? null : <EndNotice key={at}>{CONFIRM_LOST_TEXT}</EndNotice>;
}

/** Said beside a plan that is read again by itself and whose last read failed. */
export function ReadAgainNote({ reading }: { reading: ReadTimes }) {
  return lastReadFailed(reading) ? <p className="text-sm text-gray-600">{READ_AGAIN_TEXT}</p> : null;
}

