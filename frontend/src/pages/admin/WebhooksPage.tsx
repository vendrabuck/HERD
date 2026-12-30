import { useState } from "react";
import toast from "react-hot-toast";
import { WEBHOOKS_KEY, useDeleteWebhook, useSetWebhookActive, useWebhooks } from "@/api/webhooks";
import { RegisterWebhookDialog } from "@/components/admin/RegisterWebhookDialog";
import { WebhookDeliveriesDialog } from "@/components/admin/WebhookDeliveriesDialog";
import { WebhookName } from "@/components/admin/WebhookName";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { loadState, noEntries } from "@/lib/loadState";
import { HELD_CONTROL_CLASS, useReadAfterAction } from "@/hooks/useReadAfterAction";
import { answerLostText, toastWriteFailure } from "@/lib/removalOutcome";
import { webhookName } from "@/lib/webhooks";
import type { Webhook } from "@/types/webhook.types";

const ACTION_CLASS = `text-xs disabled:opacity-50 ${HELD_CONTROL_CLASS}`;

/** The delete failed without a refusal from the server: the webhook may be gone. */
const DELETE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the webhook may have been deleted. Check the list before trying again.";

const toastActiveFailure = (err: unknown, isActive: boolean) =>
  toastWriteFailure(
    err,
    answerLostText(`the webhook may have been ${isActive ? "resumed" : "paused"}`),
    isActive ? "Failed to resume webhook" : "Failed to pause webhook",
  );

/**
 * Administration, Webhooks (issue #1330; INTEG-UI-6 to INTEG-UI-9). Reached
 * only through the AdminGuard route group, so it carries no role check of its
 * own: every subscription route is admin or superadmin only (INTEG-HOOK-1),
 * and both roles may do everything here. A target URL is operator text: it is
 * rendered as text, never as a link, and the browser never requests it. Where
 * a sentence or a title names a webhook, `WebhookName` isolates the name and
 * breaks it when long; each per-row action's `aria-label` is plain text and
 * ends with the name, so no text of the label follows it. A pause, resume, or
 * delete answered 404 (another admin deleted the webhook) refetches the list,
 * so the stale row goes. A webhook whose delete did not finish
 * (`delete_pending`, issue #1771) shows Delete unfinished and what to do, and
 * offers Delete but neither Pause nor Resume: the server refuses its resume.
 */
export function WebhooksPage() {
  const webhooksQuery = useWebhooks();
  // A pause, a resume, or a delete reads the list again without waiting for
  // that read (issue #1799), so the rows' Pause, Resume, and Delete are held
  // until it lands or fails, also across leaving the page and coming back
  // (useReadAfterAction): a row the server already changed is never acted on
  // again from the old list.
  const listRead = useReadAfterAction(webhooksQuery, WEBHOOKS_KEY);
  const state = loadState(webhooksQuery, noEntries);
  const webhooks = webhooksQuery.data ?? [];

  const setActive = useSetWebhookActive();
  const remove = useDeleteWebhook();
  const [showRegister, setShowRegister] = useState(false);
  const [pauseTarget, setPauseTarget] = useState<Webhook | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<Webhook | null>(null);
  const [deliveriesTarget, setDeliveriesTarget] = useState<Webhook | null>(null);

  // The rows whose pause or resume is out: their Pause and Resume are
  // disabled until the answer, so a second click on Resume sends nothing.
  // Held per row because one mutation serves every row. A confirmed Pause or
  // Delete waits in `ConfirmDialog`, whose Confirm is disabled while the
  // promise its handler returned is out.
  const [changing, setChanging] = useState<ReadonlySet<string>>(() => new Set());

  const changeActive = async (webhook: Webhook, isActive: boolean) => {
    setChanging((current) => new Set(current).add(webhook.id));
    try {
      await setActive.mutateAsync({ id: webhook.id, isActive });
      listRead.succeeded();
      toast.success(isActive ? "Webhook resumed" : "Webhook paused");
    } catch (err: unknown) {
      toastActiveFailure(err, isActive);
    } finally {
      setChanging((current) => {
        const next = new Set(current);
        next.delete(webhook.id);
        return next;
      });
    }
  };

  const handlePause = async () => {
    if (!pauseTarget) return;
    await changeActive(pauseTarget, false);
    setPauseTarget(null);
  };

  const handleDelete = async () => {
    if (!deleteTarget) return;
    try {
      await remove.mutateAsync(deleteTarget.id);
      listRead.succeeded();
      toast.success("Webhook deleted");
    } catch (err: unknown) {
      toastWriteFailure(err, DELETE_ANSWER_LOST_TEXT, "Failed to delete webhook");
    }
    setDeleteTarget(null);
  };

  return (
    <div className="h-full overflow-y-auto">
      <div className="px-6 xl:px-12 2xl:px-16 py-8">
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-lg font-semibold text-gray-900">Webhooks</h2>
          <button
            type="button"
            onClick={() => setShowRegister(true)}
            className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 transition-colors"
          >
            Register Webhook
          </button>
        </div>

        <p className="text-sm text-gray-600 mb-4">
          A webhook sends every event it lists to its target URL as a signed POST. Its signing key is
          shown once, when it is registered. A webhook&apos;s URL and events cannot be changed: delete it
          and register it again, which also issues a new key.
        </p>

        <div className="bg-white rounded-lg border border-gray-200 overflow-hidden">
          <LoadErrorNotice what="webhooks" query={webhooksQuery} isEmpty={noEntries} className="m-4" />
          {state === "loading" ? (
            <p className="text-sm text-gray-500 px-4 py-4">Loading webhooks...</p>
          ) : state === "error" ? (
            <LoadError
              what="webhooks"
              error={webhooksQuery.error}
              onRetry={() => void webhooksQuery.refetch()}
              retrying={webhooksQuery.isFetching}
              className="m-4"
            />
          ) : state === "empty" ? (
            <p className="text-sm text-gray-500 px-4 py-4">No webhooks yet</p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[900px] text-sm text-left">
                <thead className="bg-gray-50 text-gray-600 uppercase text-xs">
                  <tr>
                    <th scope="col" className="px-4 py-3">Target URL</th>
                    <th scope="col" className="px-4 py-3">Description</th>
                    <th scope="col" className="px-4 py-3">Events</th>
                    <th scope="col" className="px-4 py-3">Status</th>
                    <th scope="col" className="px-4 py-3">Created</th>
                    <th scope="col" className="px-4 py-3">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-100">
                  {webhooks.map((webhook) => {
                    const name = webhookName(webhook);
                    const busy = changing.has(webhook.id);
                    return (
                      <tr key={webhook.id} className="hover:bg-gray-50">
                        <td className="px-4 py-3 font-mono text-xs text-gray-900 break-all">{webhook.target_url}</td>
                        <td className="px-4 py-3 text-gray-600 break-all">{webhook.description ?? ""}</td>
                        <td className="px-4 py-3">
                          <ul className="font-mono text-xs text-gray-600">
                            {webhook.event_types.map((event) => (
                              <li key={event}>{event}</li>
                            ))}
                          </ul>
                        </td>
                        <td className="px-4 py-3">
                          {webhook.delete_pending ? (
                            <>
                              <StatusBadge status="WEBHOOK_DELETE_PENDING" label="Delete unfinished" />
                              <p className="mt-1 text-xs text-gray-600">
                                It receives no events. Delete it again to finish.
                              </p>
                            </>
                          ) : webhook.is_active ? (
                            <StatusBadge status="WEBHOOK_ACTIVE" label="Active" />
                          ) : (
                            <StatusBadge status="WEBHOOK_PAUSED" label="Paused" />
                          )}
                        </td>
                        <td className="px-4 py-3 text-gray-500">
                          {new Date(webhook.created_at).toLocaleDateString()}
                        </td>
                        <td className="px-4 py-3">
                          <div className="flex flex-wrap gap-3">
                            <button
                              type="button"
                              onClick={() => setDeliveriesTarget(webhook)}
                              aria-label={`Show deliveries of webhook ${name}`}
                              className={`${ACTION_CLASS} text-blue-600 hover:text-blue-800`}
                            >
                              Deliveries
                            </button>
                            {webhook.delete_pending ? null : webhook.is_active ? (
                              <button
                                type="button"
                                {...listRead.hold(() => setPauseTarget(webhook))}
                                disabled={busy}
                                aria-label={`Pause webhook ${name}`}
                                className={`${ACTION_CLASS} text-gray-700 hover:text-gray-900`}
                              >
                                Pause
                              </button>
                            ) : (
                              <button
                                type="button"
                                {...listRead.hold(() => void changeActive(webhook, true))}
                                disabled={busy}
                                aria-label={`Resume webhook ${name}`}
                                className={`${ACTION_CLASS} text-gray-700 hover:text-gray-900`}
                              >
                                Resume
                              </button>
                            )}
                            <button
                              type="button"
                              {...listRead.hold(() => setDeleteTarget(webhook))}
                              aria-label={`Delete webhook ${name}`}
                              className={`${ACTION_CLASS} text-red-600 hover:text-red-800`}
                            >
                              Delete
                            </button>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>

      <RegisterWebhookDialog open={showRegister} onClose={() => setShowRegister(false)} />

      <WebhookDeliveriesDialog webhook={deliveriesTarget} onClose={() => setDeliveriesTarget(null)} />

      <ConfirmDialog
        open={pauseTarget !== null}
        title="Pause webhook"
        description={
          <>
            Pause &quot;{pauseTarget && <WebhookName webhook={pauseTarget} />}&quot;? It gets no event from now on, and
            nothing is queued: resuming does not send the events it missed. A delivery already under way finishes.
          </>
        }
        confirmLabel="Pause"
        onConfirm={handlePause}
        onCancel={() => setPauseTarget(null)}
      />

      <ConfirmDialog
        open={deleteTarget !== null}
        title="Delete webhook"
        description={
          <>
            Delete &quot;{deleteTarget && <WebhookName webhook={deleteTarget} />}&quot;? Its delivery history and its
            signing key are deleted with it, and its receiver gets no further events. This cannot be undone.
          </>
        }
        confirmLabel="Delete"
        destructive
        onConfirm={handleDelete}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  );
}
