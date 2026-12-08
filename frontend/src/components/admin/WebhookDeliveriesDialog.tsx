import { DELIVERIES_LIMIT, useWebhookDeliveries } from "@/api/webhooks";
import { Modal } from "@/components/ui/Modal";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { loadState, noEntries } from "@/lib/loadState";
import { WebhookName } from "@/components/admin/WebhookName";
import { containedText } from "@/lib/operatorText";
import { deliveryCounts } from "@/lib/webhooks";
import type { Webhook } from "@/types/webhook.types";

/**
 * The ledger text for a delivery whose signing key is gone (INTEG-HOOK-27). It
 * does not recover on its own: the row says what to do beside it (issue #1771).
 */
const SIGNING_KEY_NOT_FOUND = "signing key not found";
const SIGNING_KEY_NOT_FOUND_HINT = "Its signing key is gone: delete this webhook and register it again.";

function when(value: string | null, none: string): string {
  return value ? new Date(value).toLocaleString() : none;
}

/**
 * One subscription's delivery ledger, newest first (INTEG-UI-9): what
 * `GET /v1/webhooks/{id}/deliveries` answers and nothing else. The ledger
 * holds one row per event, written once its delivery finished, so a failing
 * receiver shows as `dead` or `failed` rows here; the list route says nothing
 * about deliveries. `last_error` is the server's fixed text (INTEG-HOOK-14),
 * shown as text; beside `signing key not found` the row says what to do. The target URL is text, never a link, inside a `<bdi>`
 * (as `containedText`) in the sentence that names it, as the webhook's name is in the title.
 */
export function WebhookDeliveriesDialog({
  webhook,
  onClose,
}: {
  /** The subscription whose ledger is open, or null when the dialog is closed. */
  webhook: Webhook | null;
  onClose: () => void;
}) {
  const query = useWebhookDeliveries(webhook?.id ?? null);
  const state = loadState(query, noEntries);
  const rows = query.data ?? [];
  const what = "deliveries";

  return (
    <Modal
      open={webhook !== null}
      onClose={onClose}
      title={
        webhook ? (
          <>
            Deliveries of <WebhookName webhook={webhook} />
          </>
        ) : (
          "Deliveries"
        )
      }
      className="max-w-5xl"
    >
      {webhook && (
        <div className="space-y-3">
          <div className="flex items-start justify-between gap-4">
            <p className="text-sm text-gray-600">
              One row per event sent to{" "}
              <bdi className="font-mono text-xs break-all">{containedText(webhook.target_url)}</bdi>, newest first.{" "}
              <b>dead</b>: every attempt failed. <b>failed</b>: nothing was sent, because the destination
              was not allowed or the signing key could not be read.
            </p>
            <button
              type="button"
              onClick={() => void query.refetch()}
              disabled={query.isFetching}
              className="shrink-0 px-3 py-1.5 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 disabled:opacity-50 transition-colors"
            >
              {query.isFetching && state !== "loading" ? "Refreshing..." : "Refresh"}
            </button>
          </div>
          <LoadErrorNotice what={what} query={query} isEmpty={noEntries} />
          {state === "loading" ? (
            <p className="text-sm text-gray-500 py-2">Loading deliveries...</p>
          ) : state === "error" ? (
            <LoadError
              what={what}
              error={query.error}
              onRetry={() => void query.refetch()}
              retrying={query.isFetching}
            />
          ) : state === "empty" ? (
            <p className="text-sm text-gray-500 py-2">No deliveries yet</p>
          ) : (
            <>
              <p className="text-sm text-gray-700">
                {rows.length === DELIVERIES_LIMIT
                  ? `The newest ${DELIVERIES_LIMIT} deliveries; older ones, if any, are not listed. `
                  : ""}
                {deliveryCounts(rows)
                  .map(([status, count]) => `${count} ${status}`)
                  .join(", ")}
              </p>
              <div className="overflow-x-auto border border-gray-200 rounded-lg">
                <table className="w-full min-w-[800px] text-sm text-left">
                  <thead className="bg-gray-50 text-gray-600 uppercase text-xs">
                    <tr>
                      <th scope="col" className="px-3 py-2">Event</th>
                      <th scope="col" className="px-3 py-2">Status</th>
                      <th scope="col" className="px-3 py-2">Attempts</th>
                      <th scope="col" className="px-3 py-2">Response</th>
                      <th scope="col" className="px-3 py-2">Last Error</th>
                      <th scope="col" className="px-3 py-2">Created</th>
                      <th scope="col" className="px-3 py-2">Delivered</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-gray-100">
                    {rows.map((row) => (
                      <tr key={row.id}>
                        <td className="px-3 py-2">
                          <div className="font-mono text-xs text-gray-900">{row.event_type}</div>
                          <div className="font-mono text-xs text-gray-500 break-all">{row.event_id}</div>
                        </td>
                        <td className="px-3 py-2">
                          <StatusBadge status={row.status} />
                        </td>
                        <td className="px-3 py-2 text-gray-600 tabular-nums">{row.attempts}</td>
                        <td className="px-3 py-2 text-gray-600 tabular-nums">
                          {row.response_status ?? "None"}
                        </td>
                        <td className="px-3 py-2 text-gray-600 break-all">
                          {row.last_error ?? ""}
                          {row.last_error === SIGNING_KEY_NOT_FOUND && (
                            <span className="block mt-1 text-xs text-gray-500 break-normal">
                              {SIGNING_KEY_NOT_FOUND_HINT}
                            </span>
                          )}
                        </td>
                        <td className="px-3 py-2 text-gray-500">{when(row.created_at, "")}</td>
                        <td className="px-3 py-2 text-gray-500">{when(row.delivered_at, "Not delivered")}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </div>
      )}
    </Modal>
  );
}
