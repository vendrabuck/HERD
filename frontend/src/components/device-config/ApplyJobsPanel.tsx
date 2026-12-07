import toast from "react-hot-toast";
import { useQueryClient } from "@tanstack/react-query";
import {
  APPLY_JOBS_PAGE_SIZE,
  useApplyJobs,
  isCancelOut,
  useCancelApplyJob,
  useCancelsOut,
} from "@/api/deviceConfigJobs";
import type { ApplyJob } from "@/api/deviceConfigJobs";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { PageCapNotice } from "@/components/ui/PageCapNotice";
import { HELD_CONTROL_CLASS, holdControl } from "@/hooks/useReadAfterAction";
import { isAdminRole } from "@/lib/roles";
import { useAuthStore } from "@/stores/authStore";
import { loadState, noItems } from "@/lib/loadState";
import { ownValue } from "@/lib/ownValue";
import { toastRemovalFailure } from "@/lib/removalOutcome";

/** A cancel with no usable answer (CFG-UI-5): the route may have committed it. */
const CANCEL_ANSWER_LOST_TEXT =
  "No usable answer came back, so the scheduled apply may have been cancelled. Check the list before trying again.";

const STATUS_COLORS: Record<string, string> = {
  pending: "text-yellow-700",
  running: "text-blue-700",
  success: "text-green-700",
  failed: "text-red-700",
  skipped: "text-gray-500",
  cancelled: "text-gray-500",
};

export function ApplyJobsPanel({ deviceId }: { deviceId: string }) {
  // One page on each 10-second poll, never a walk of every page (issue #1590);
  // PageCapNotice says when more jobs exist than the page holds.
  const query = useApplyJobs(deviceId, 0, APPLY_JOBS_PAGE_SIZE);
  const queryClient = useQueryClient();
  const cancelJob = useCancelApplyJob();
  const cancelsOut = useCancelsOut();
  const user = useAuthStore((s) => s.user);
  // The route's own rule (CFG-JOB-10): only the job's creator, or an admin or
  // superadmin, may cancel; it checks no device grant and no visibility, so
  // this is exactly the set it accepts and the Cancel of any other job, which
  // would always answer 403, is not offered.
  const mayCancel = (job: ApplyJob) => isAdminRole(user?.role) || job.created_by === user?.id;
  const state = loadState(query, noItems);

  // Hidden only on an answered empty list: a failed read shows LoadError, and a
  // failed poll over an empty list shows the heading and the refresh notice.
  if (state === "empty" && !query.isError) {
    return null;
  }

  const page = state === "loaded" ? query.data : undefined;
  const jobs = page?.items ?? [];

  // A job's Cancel is held while a cancel of that job is out, from this panel
  // or from anywhere else under the QueryClient (useCancelsOut), and its click
  // checks the mutation cache itself (isCancelOut), so a repeat sends nothing
  // even before the held state is drawn. A 204, or the route's 409 for a job
  // already cancelled (isAlreadyCancelled, which the hook reads as done), shows
  // the job cancelled before the mutation settles, so its Cancel is gone, not
  // held, from then on (issue #1812). The route refuses (403, 404, 409, 422)
  // before its compare-and-swap changes anything, a 409 after it only when the
  // swap changed nothing, and it has no 503 of its own, so the shared outcome
  // rule holds: a refusal shows the server's detail, any other failure says
  // the cancel may have happened.
  const handleCancel = async (job: ApplyJob) => {
    if (isCancelOut(queryClient, job.id)) return;
    try {
      await cancelJob.mutateAsync(job.id);
      toast.success("Cancelled");
    } catch (err: unknown) {
      toastRemovalFailure(err, CANCEL_ANSWER_LOST_TEXT, "Cancel failed");
    }
  };

  // The table stays an unwrapped later sibling of the heading paragraph: the
  // e2e suite finds the rows as the heading's following-sibling table.
  return (
    <div className="mt-4 border-t border-gray-200 pt-3">
      <p className="text-xs font-medium text-gray-700 mb-2">Scheduled applies</p>
      {state === "error" ? (
        <LoadError
          what="scheduled applies"
          error={query.error}
          onRetry={() => void query.refetch()}
          retrying={query.isFetching}
        />
      ) : (
        <>
          <LoadErrorNotice
            what="scheduled applies"
            query={query}
            isEmpty={noItems}
            className="mb-2"
          />
          {(state === "loading" || state === "loaded") && (
            <table className="w-full text-xs">
              <thead>
                <tr className="text-left text-gray-500 uppercase border-b border-gray-100">
                  <th className="py-1">When</th>
                  <th className="py-1">Status</th>
                  <th className="py-1">Author</th>
                  <th className="py-1">Run</th>
                  <th className="py-1 text-right"></th>
                </tr>
              </thead>
              <tbody>
                {jobs.map((j) => (
                  <tr key={j.id} className="border-b border-gray-50">
                    <td className="py-1 text-gray-700">
                      {new Date(j.scheduled_for).toLocaleString()}
                    </td>
                    <td className={`py-1 ${ownValue(STATUS_COLORS, j.status) ?? "text-gray-700"}`}>
                      {j.status}
                      {j.error && <span className="ml-1 text-gray-500">({j.error})</span>}
                    </td>
                    <td className="py-1 text-gray-600">{j.author_name || j.created_by.slice(0, 8)}</td>
                    <td className="py-1 text-gray-500">
                      {j.run_id ? j.run_id.slice(0, 8) : "-"}
                    </td>
                    <td className="py-1 text-right">
                      {j.status === "pending" && mayCancel(j) && (
                        <button
                          type="button"
                          {...holdControl(cancelsOut.has(j.id), () => void handleCancel(j))}
                          className={`text-xs text-red-600 hover:text-red-800 px-2 py-0.5 rounded hover:bg-red-50 ${HELD_CONTROL_CLASS}`}
                        >
                          Cancel
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {page && (
            <PageCapNotice
              shown={page.items.length}
              total={page.total}
              noun="scheduled applies"
              order="latest scheduled first"
              className="mt-2"
            />
          )}
        </>
      )}
    </div>
  );
}
