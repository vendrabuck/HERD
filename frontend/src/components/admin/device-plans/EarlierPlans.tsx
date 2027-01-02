import { Fragment } from "react";
import { PlanNotice } from "@/components/admin/device-plans/PlanText";
import { UnreadLines } from "@/components/admin/device-plans/PlanSource";
import { StoredText } from "@/components/admin/device-plans/StoredText";
import { ReadFailure } from "@/components/ui/ReadFailure";
import type { useEarlierPlans } from "@/hooks/useEarlierPlans";
import { cn } from "@/lib/cn";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";

/** Which plan this one was made from, what of it is told, and what cannot be. */
export function EarlierPlans({ query, earlier, isLoading, changes }: ReturnType<typeof useEarlierPlans>) {
  if (isLoading) {
    return (
      <p role="status" className="text-sm text-gray-900">
        Reading the plans this one was made from. Until then the list does not show what changed.
      </p>
    );
  }
  return (
    <>
      <ReadFailure
        what="the plan this one was made from"
        query={query}
        note="What this plan changed in it is not marked, nor is a value that a remark of yours has."
      />
      {earlier !== null && earlier.plans.length > 0 && changes !== null && (
        <>
          <p className={cn("text-sm text-gray-700", BREAK_ANYWHERE_CLASS)}>
            Made from the plan of {new Date(earlier.plans[0].created_at).toLocaleString()}. What is new or changed since is marked in the list.
            {changes.removed.length > 0 && (
              <>
                {" "}
                No longer in the plan:{" "}
                {changes.removed.map((name, index) => (
                  <Fragment key={index}>
                    {index > 0 && ", "}
                    {name === "" ? "a row with no name" : <StoredText>{name}</StoredText>}
                  </Fragment>
                ))}
                .
              </>
            )}
          </p>
          <UnreadLines lines={changes.unreadLines} />
          {!earlier.isWhole && (
            <PlanNotice tone="warning">
              The plans before the one of {new Date(earlier.plans[earlier.plans.length - 1].created_at).toLocaleString()} are gone or
              too far back to be read. If a value came in with a remark before then, the list does not say so.
            </PlanNotice>
          )}
        </>
      )}
    </>
  );
}
