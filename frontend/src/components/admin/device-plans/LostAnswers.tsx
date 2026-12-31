import { useEffect, useRef } from "react";
import { Link } from "react-router-dom";
import { EndNotice } from "@/components/admin/device-plans/PlanText";
import { CONFIRM_LOST_TEXT, countedDevices, CREATE_WITH_AI_PATH, NEW_PLAN_LOST_TEXT, READ_AGAIN_TEXT } from "@/lib/devicePlans";
import {
  LOST_PLAN_FOUND_TEXT,
  LOST_PLAN_KINDS,
  LOST_PLAN_LATE_TEXT,
  LOST_PLAN_READING_TEXT,
  LOST_PLAN_STILL_READING_TEXT,
  lostPlanUnsureText,
  type LostPlan,
} from "@/lib/lostPlans";
import { containedText } from "@/lib/operatorText";
import { lastReadFailed, STATUS_POLL_STALE_THRESHOLD_MS, type ReadTimes } from "@/lib/statusPolling";
import type { DevicePlanSummary } from "@/types/devicePlan.types";

/**
 * What is known of each request for a new plan whose answer was lost: that it may still be
 * made, that a plan was made meanwhile, with a link to it, which plans may be it where that is
 * not certain, or that none has shown for long. `reading` is the read that looks for them
 * while the list is on screen, or null on a plan, where only the requests made from that plan
 * (`from`) are told and nothing is looked for.
 */
export function LostPlans({ lost, from, reading }: { lost: readonly LostPlan[]; from?: string; reading: ReadTimes | null }) {
  return lost
    .filter((each) => from === undefined || each.from === from)
    .map((each) => <LostPlanNotice key={each.id} lost={each} reading={reading} />);
}

/** One notice for as long as the request is told of, whatever it says, so a focus on it or on a link in it stays (AI-PLAN-24). */
function LostPlanNotice({ lost, reading }: { lost: LostPlan; reading: ReadTimes | null }) {
  const shown = lost.found === null ? lost.candidates : [lost.found];
  const isReading = lost.found === null && reading !== null;
  return (
    <EndNotice tone={shown.length > 0 ? "warning" : "error"}>
      <p>
        {LOST_PLAN_KINDS[lost.kind]} of {new Date(lost.lostAt).toLocaleTimeString()}: {knownText(lost, reading)}
        {isReading && lastReadFailed(reading) && ` The list could not be read just now. ${READ_AGAIN_TEXT}`}
      </p>
      <ul role="list" className="empty:hidden">
        {shown.map((plan) => (
          <li key={plan.id}>
            <PlanLink plan={plan} />
          </li>
        ))}
      </ul>
    </EndNotice>
  );
}

function knownText({ found, candidates, lostAt }: LostPlan, reading: ReadTimes | null): string {
  if (found !== null) return LOST_PLAN_FOUND_TEXT;
  if (candidates.length > 0) {
    return [lostPlanUnsureText(candidates.length), ...(reading === null ? [] : [LOST_PLAN_STILL_READING_TEXT])].join(" ");
  }
  if (reading === null) return NEW_PLAN_LOST_TEXT;
  if (reading.dataUpdatedAt - lostAt > STATUS_POLL_STALE_THRESHOLD_MS) return LOST_PLAN_LATE_TEXT;
  return `${NEW_PLAN_LOST_TEXT} ${LOST_PLAN_READING_TEXT}`;
}

function PlanLink({ plan }: { plan: DevicePlanSummary }) {
  return (
    <>
      <Link to={`${CREATE_WITH_AI_PATH}?plan=${encodeURIComponent(plan.id)}`} className="font-medium underline hover:no-underline">
        Open the plan of {countedDevices(plan.devices)} from <bdi>{containedText(plan.template_name)}</bdi>
      </Link>
      , made on {new Date(plan.created_at).toLocaleString()}.
    </>
  );
}

/**
 * A confirm of the plan on screen whose answer was lost at `at`, while the plan still reads as
 * open. When that has changed the notice is gone, and `onEnd` runs if the focus was in it, to
 * take it to where the end is told.
 */
export function LostConfirm({ at, onEnd }: { at: number | undefined; onEnd: () => void }) {
  const isFocused = useRef(false);
  const isTold = at !== undefined;
  useEffect(() => {
    if (isTold || !isFocused.current) return;
    isFocused.current = false;
    onEnd();
  }, [isTold, onEnd]);
  // A browser sends no blur for an element that is taken away.
  return (
    <div onFocus={() => (isFocused.current = true)} onBlur={() => (isFocused.current = false)} className="empty:hidden">
      {isTold && <EndNotice key={at}>{CONFIRM_LOST_TEXT}</EndNotice>}
    </div>
  );
}

/** Said beside a plan that is read again by itself and whose last read failed. */
export function ReadAgainNote({ reading }: { reading: ReadTimes }) {
  return lastReadFailed(reading) ? <p className="text-sm text-gray-600">{READ_AGAIN_TEXT}</p> : null;
}

