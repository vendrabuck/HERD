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
import { CapturedCommands } from "./CapturedCommands";
import type { PendingApply } from "@/types/ai.types";
import { ReadFailure } from "@/components/ui/ReadFailure";
import { useHeldFailure } from "@/hooks/useHeldFailure";
import { isList, isPlainObject, loadState } from "@/lib/loadState";
import { answerLostText, toastWriteFailure } from "@/lib/removalOutcome";
import { HELD_CONTROL_CLASS, holdControl } from "@/hooks/useReadAfterAction";

const CONFIRM_ANSWER_LOST_TEXT = answerLostText("the real apply may have been scheduled", "the device's apply jobs");

/** `loadState`'s predicate for the job: an answer without a status says nothing of it. */
const isJob = (job: ApplyJob) => isPlainObject(job) && typeof job.status === "string";

/** A cancel with no usable answer (CFG-UI-6): the route may have committed it. */
const CANCEL_ANSWER_LOST_TEXT =
  "No usable answer came back, so the dry-run may have been cancelled. Check its status here before trying again.";

/** Why Confirm and apply is disabled, or what it does. */
function confirmTitle(succeeded: boolean, commandsRead: boolean): string {
  if (!succeeded) return "Available once the dry-run has succeeded";
  if (!commandsRead) return "Available once the captured commands have been read";
  return "Schedule a real apply with the same config";
}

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
  // An answer that the driver recorded none is a read too.
  const transcriptQuery = useCommandLog(job?.run_id);
  const commandsRead = loadState(transcriptQuery, undefined, isList) === "loaded";
  const canConfirm = terminalSuccess && commandsRead && !confirm.isPending && !cancelOut;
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
      toastWriteFailure(err, CONFIRM_ANSWER_LOST_TEXT, "Failed to confirm apply");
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
      toastWriteFailure(err, CANCEL_ANSWER_LOST_TEXT, "Failed to cancel dry-run");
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

        <CapturedCommands jobState={jobState} runId={job?.run_id} transcriptQuery={transcriptQuery} />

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
            title={confirmTitle(terminalSuccess, commandsRead)}
          >
            {confirm.isPending ? "Confirming..." : "Confirm and apply"}
          </button>
        </div>
      </div>
    </Modal>
  );
}
