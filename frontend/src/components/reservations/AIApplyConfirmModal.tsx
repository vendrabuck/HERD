import toast from "react-hot-toast";
import { useQueryClient } from "@tanstack/react-query";
import { Modal } from "@/components/ui/Modal";
import {
  isCancelOut,
  useApplyJob,
  useCancelApplyJobById,
  useCancelsOut,
  useConfirmDryRunApply,
  type ApplyJob,
} from "@/api/deviceConfigJobs";
import { useCommandLog } from "@/api/executions";
import type { PendingApply } from "@/types/ai.types";
import { ReadFailure } from "@/components/ui/ReadFailure";
import { useHeldFailure } from "@/hooks/useHeldFailure";
import { errorDetail } from "@/lib/errors";
import { isList, isPlainObject, loadState, noEntries } from "@/lib/loadState";
import { toastRemovalFailure } from "@/lib/removalOutcome";
import { HELD_CONTROL_CLASS, holdControl } from "@/hooks/useReadAfterAction";

/** `loadState`'s predicate for the job: an answer without a status says nothing of it. */
const isJob = (job: ApplyJob) => isPlainObject(job) && typeof job.status === "string";

/** A cancel with no usable answer (CFG-UI-6): the route may have committed it. */
const CANCEL_ANSWER_LOST_TEXT =
  "No usable answer came back, so the dry-run may have been cancelled. Check its status here before trying again.";

interface Props {
  pendingApply: PendingApply;
  planText: string;
  onClose: () => void;
}

export function AIApplyConfirmModal({ pendingApply, planText, onClose }: Props) {
  const jobQuery = useApplyJob(pendingApply.job_id);
  const jobRead = useHeldFailure(jobQuery, isJob, pendingApply.job_id);
  const jobState = loadState(jobRead, undefined, isJob);
  const job = jobState === "loaded" ? jobQuery.data : undefined;
  const transcriptQuery = useCommandLog(job?.run_id, !!job?.run_id);
  const transcriptState = loadState(transcriptQuery, noEntries);
  const queryClient = useQueryClient();
  const confirm = useConfirmDryRunApply();
  const cancel = useCancelApplyJobById();
  // Out from this review or from anywhere else under the QueryClient, so a
  // review closed and opened again while its cancel is out still sees it.
  const cancelOut = useCancelsOut().has(pendingApply.job_id);

  // Undefined until a read of the job has answered: the review then says that it is
  // loading or could not be read, never that the dry-run is under way.
  const status = job?.status;
  const terminalSuccess = status === "success";
  const terminalFailure = status === "failed" || status === "skipped" || status === "cancelled";
  const canConfirm = terminalSuccess && !confirm.isPending && !cancelOut;
  // The route cancels only a pending job (CFG-JOB-10); every other status,
  // running included, answers 409, so Cancel dry-run is natively disabled on
  // one. With no status read it stays usable, since the route judges the job
  // itself and this is the only way here to stop it. A cancel that took (or found the job already cancelled) shows the job
  // cancelled at once. While a cancel of the job is out the button is held
  // instead (aria-disabled, its click ignored, focus kept), as the panel's is.
  // The review only opens on the job its own assistant turn scheduled with the
  // user's token, so the user is the job's creator and the route's creator or
  // admin rule always holds here.
  const cancellable = (status === undefined || status === "pending") && !confirm.isPending;

  const handleConfirm = async () => {
    try {
      await confirm.mutateAsync(pendingApply.job_id);
      toast.success("Real apply scheduled. Watch the device's apply jobs for the result.");
      onClose();
    } catch (err) {
      toast.error(errorDetail(err, "Failed to confirm apply"));
    }
  };

  // The route's outcome rule is the shared one (see ApplyJobsPanel): a
  // refusal shows the server's detail, any other failure says the cancel may
  // have happened; the hook reads the job again either way (issue #1812). The
  // click checks the mutation cache itself (isCancelOut), since the disabled
  // state is drawn a task after a cancel is sent.
  const handleCancel = async () => {
    if (isCancelOut(queryClient, pendingApply.job_id)) return;
    try {
      await cancel.mutateAsync(pendingApply.job_id);
      toast.success("Dry-run cancelled.");
      onClose();
    } catch (err) {
      toastRemovalFailure(err, CANCEL_ANSWER_LOST_TEXT, "Failed to cancel dry-run");
    }
  };

  return (
    <Modal
      open={true}
      onClose={onClose}
      title="Review AI-proposed change"
      className="max-w-3xl"
    >
      <div className="space-y-4 text-sm">
        <section>
          <h3 className="text-xs uppercase tracking-wide text-gray-500 mb-1">Plan</h3>
          <div className="whitespace-pre-wrap text-gray-800 bg-gray-50 border border-gray-200 rounded p-2">
            {planText || "(no plan text)"}
          </div>
        </section>

        <section>
          <h3 className="text-xs uppercase tracking-wide text-gray-500 mb-1">
            Dry-run status
          </h3>
          <div className="text-gray-700">
            Job <span className="font-mono text-xs">{pendingApply.job_id.slice(0, 8)}</span>{" "}
            scheduled for {new Date(pendingApply.scheduled_for).toLocaleString()}.{" "}
            {jobState === "loading" ? (
              <span className="text-gray-400 italic">Loading...</span>
            ) : jobState === "error" ? (
              <span className="text-gray-700">Its status is not known.</span>
            ) : terminalSuccess ? (
              <span className="text-green-700 font-medium">Dry-run succeeded.</span>
            ) : terminalFailure ? (
              <span className="text-red-700 font-medium">Dry-run {status}.</span>
            ) : (
              <span className="text-gray-500 italic">Waiting for dry-run to complete...</span>
            )}
          </div>
          <ReadFailure
            what="the dry-run job"
            query={jobQuery}
            isValid={isJob}
            of={pendingApply.job_id}
            compact
            className="mt-1"
          />
          {job?.error && (
            <div className="mt-1 text-red-700 text-xs whitespace-pre-wrap">{job.error}</div>
          )}
        </section>

        <section>
          <h3 className="text-xs uppercase tracking-wide text-gray-500 mb-1">
            Captured commands
          </h3>
          {job?.run_id && (
            <ReadFailure
              what="the captured commands"
              query={transcriptQuery}
              isValid={isList}
              note="The run may have recorded commands that are not shown here."
              of={job.run_id}
              compact
              className="mb-1"
            />
          )}
          {jobState === "error" ? (
            <div className="text-gray-400 italic">
              The transcript appears here once the job can be read.
            </div>
          ) : jobState === "loading" || (job?.run_id && transcriptState === "loading") ? (
            <div className="text-gray-400 italic">Loading transcript...</div>
          ) : !job?.run_id ? (
            <div className="text-gray-400 italic">
              No run yet. The transcript appears here once the dry-run completes.
            </div>
          ) : transcriptState === "error" ? null : transcriptState === "empty" ? (
            <div className="text-gray-400 italic">
              No commands recorded. The driver may not support per-command logging.
            </div>
          ) : (
            <div className="border border-gray-200 rounded overflow-hidden">
              <table className="w-full text-xs font-mono">
                <thead className="bg-gray-50 text-gray-500">
                  <tr>
                    <th className="text-left px-2 py-1 w-8">#</th>
                    <th className="text-left px-2 py-1">Command</th>
                    <th className="text-left px-2 py-1">Response</th>
                    <th className="text-left px-2 py-1 w-24">Status</th>
                  </tr>
                </thead>
                <tbody>
                  {transcriptQuery.data?.map((row) => (
                    <tr key={row.id} className="border-t border-gray-100">
                      <td className="px-2 py-1 text-gray-400">{row.seq}</td>
                      <td className="px-2 py-1 whitespace-pre-wrap">{row.command}</td>
                      <td className="px-2 py-1 text-gray-600 whitespace-pre-wrap">
                        {row.response ?? ""}
                      </td>
                      <td className="px-2 py-1">
                        {row.exit_status === "simulated" ? (
                          <span className="text-amber-700 font-sans">simulated</span>
                        ) : row.exit_status === "ok" ? (
                          <span className="text-green-700 font-sans">ok</span>
                        ) : (
                          <span className="text-red-700 font-sans">{row.exit_status}</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>

        <div className="flex justify-end gap-2 pt-2 border-t border-gray-100">
          <button
            type="button"
            {...holdControl(cancelOut, () => void handleCancel())}
            disabled={!cancellable}
            className={`text-sm px-3 py-1.5 rounded border border-gray-300 text-gray-700 hover:bg-gray-50 disabled:opacity-50 ${HELD_CONTROL_CLASS}`}
          >
            {cancelOut ? "Cancelling..." : "Cancel dry-run"}
          </button>
          <button
            onClick={onClose}
            className="text-sm px-3 py-1.5 rounded border border-gray-300 text-gray-700 hover:bg-gray-50"
          >
            Close
          </button>
          <button
            onClick={handleConfirm}
            disabled={!canConfirm}
            className="text-sm px-3 py-1.5 rounded bg-gray-900 text-white hover:bg-gray-800 disabled:opacity-50"
            title={
              terminalSuccess
                ? "Schedule a real apply with the same config"
                : "Available once the dry-run has succeeded"
            }
          >
            {confirm.isPending ? "Confirming..." : "Confirm and apply"}
          </button>
        </div>
      </div>
    </Modal>
  );
}
