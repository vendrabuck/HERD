import { ReadFailure, type FailableQuery } from "@/components/ui/ReadFailure";
import { isList, loadState, noEntries, type LoadState } from "@/lib/loadState";
import type { CommandLogEntry } from "@/types/ai.types";

/**
 * The commands a dry-run recorded, in the review of an AI-proposed change
 * (CFG-UI-6). `jobState` is what the read of the job said: without the job, whether
 * there is a run at all is not known.
 */
export function CapturedCommands({
  jobState,
  runId,
  transcriptQuery,
}: {
  jobState: LoadState;
  runId: string | null | undefined;
  transcriptQuery: FailableQuery<CommandLogEntry[]>;
}) {
  const transcriptState = loadState(transcriptQuery, noEntries);
  return (
    <section>
      <h3 className="text-xs uppercase tracking-wide text-gray-500 mb-1">
        Captured commands
      </h3>
      {runId && (
        <ReadFailure
          what="the captured commands"
          query={transcriptQuery}
          isValid={isList}
          note="The run may have recorded commands that are not shown here."
          of={runId}
          compact
          className="mb-1"
        />
      )}
      {jobState === "error" ? (
        <div className="text-gray-400 italic">
          The transcript appears here once the job can be read.
        </div>
      ) : jobState === "loading" || (runId && transcriptState === "loading") ? (
        <div className="text-gray-400 italic">Loading transcript...</div>
      ) : !runId ? (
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
  );
}
