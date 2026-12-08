import { useState } from "react";
import toast from "react-hot-toast";
import { mayHaveBeenCreated } from "@/api/oneTimeSecret";
import { SECRETS_KEY, useDeleteSecret, useRotateSecretKeys, useSecrets } from "@/api/secrets";
import { CreateSecretDialog } from "@/components/admin/CreateSecretDialog";
import { EditSecretDialog } from "@/components/admin/EditSecretDialog";
import { SecretName } from "@/components/admin/SecretName";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { errorDetail } from "@/lib/errors";
import { loadState } from "@/lib/loadState";
import { HELD_CONTROL_CLASS, useReadAfterAction } from "@/hooks/useReadAfterAction";
import { toastRemovalFailure } from "@/lib/removalOutcome";
import { BREAK_ANYWHERE_CLASS, containedText, isolated } from "@/lib/operatorText";
import { adminSecrets, secretInUseHypervisors, secretTypeLabel } from "@/lib/secrets";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import type { SecretSummary } from "@/types/secret.types";

const ACTION_CLASS = `text-xs disabled:opacity-50 ${HELD_CONTROL_CLASS}`;

/**
 * The rotation failed without a refusal from the server: it may have
 * committed, or may still be running behind a gateway timeout. A second
 * rotation waits for the first (an advisory lock) and changes no value.
 */
const ROTATE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the encryption key may have been rotated, and the rotation may still be in progress. Reload the page in a moment; rotating again is safe.";

/** The delete failed without a refusal from the server: the secret may be gone. */
const DELETE_ANSWER_LOST_TEXT = "No usable answer came back, so the secret may have been deleted. Check the list before trying again.";

// Empty when no secret is left once the managed ones are taken out; throws
// (read as a load error) when the answer is not a list.
const noAdminSecrets = (secrets: SecretSummary[]) => adminSecrets(secrets).length === 0;

/** The in-use refusal's text: the secret's name and every hypervisor's, each isolated. */
function inUseText(secret: SecretSummary, hypervisors: string[]): string {
  const names = hypervisors.map((name) => `"${isolated(name)}"`).join(", ");
  const one = hypervisors.length === 1;
  const subject = one ? `the hypervisor ${names} uses it` : `the hypervisors ${names} use it`;
  const step = one ? "Point it at another secret, or delete it" : "Point each at another secret, or delete it";
  return `Secret "${isolated(secret.name)}" was not deleted: ${subject}. ${step}, then try again.`;
}

/**
 * Administration, Secrets (issue #1330; OPS-SECRET-25 to OPS-SECRET-29).
 * Reached only through the AdminGuard route group, so it carries no role
 * check of its own: every write route is admin or superadmin only, and both
 * roles may do everything here. It lists, by name, every secret no service
 * manages (a managed secret, a webhook's signing key, is left out by owner
 * decision: the admin routes refuse to change it, and its webhook removes
 * it). No value is ever read: the page never calls the reveal route, and the
 * routes it calls answer metadata only. A secret's name is operator text:
 * `SecretName` isolates it wherever it appears, and each per-row action's
 * `aria-label` ends with it.
 */
export function SecretsPage() {
  const secretsQuery = useSecrets();
  // An edit or a delete reads the list again without waiting for that read
  // (issue #1799), so the rows' Edit and Delete are held until it lands or
  // fails, also across leaving the page and coming back (useReadAfterAction):
  // a row the server already changed is never acted on again from the old
  // list.
  const listRead = useReadAfterAction(secretsQuery, SECRETS_KEY);
  const state = loadState(secretsQuery, noAdminSecrets);
  const secrets = state === "loaded" ? adminSecrets(secretsQuery.data ?? []) : [];

  const remove = useDeleteSecret();
  const rotate = useRotateSecretKeys();
  const [showCreate, setShowCreate] = useState(false);
  const [editTarget, setEditTarget] = useState<SecretSummary | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<SecretSummary | null>(null);
  const [confirmRotate, setConfirmRotate] = useState(false);

  const handleDelete = async () => {
    if (!deleteTarget) return;
    try {
      await remove.mutateAsync(deleteTarget.id);
      listRead.succeeded();
      toast.success("Secret deleted");
    } catch (err: unknown) {
      const hypervisors = secretInUseHypervisors(err);
      if (hypervisors) {
        toastErrorUntilDismissed(inUseText(deleteTarget, hypervisors), { className: BREAK_ANYWHERE_CLASS });
      } else {
        toastRemovalFailure(err, DELETE_ANSWER_LOST_TEXT, "Failed to delete secret");
      }
    }
    setDeleteTarget(null);
  };

  const handleRotate = async () => {
    try {
      const result = await rotate.mutateAsync();
      toast.success(
        typeof result?.new_version === "number" && typeof result?.reencrypted === "number"
          ? `Encryption key rotated to version ${result.new_version}; ${result.reencrypted} ${result.reencrypted === 1 ? "secret" : "secrets"} re-encrypted`
          : "Encryption key rotated",
      );
    } catch (err: unknown) {
      if (mayHaveBeenCreated(err)) toastErrorUntilDismissed(ROTATE_ANSWER_LOST_TEXT);
      else toast.error(errorDetail(err, "Failed to rotate the encryption key"));
    }
    setConfirmRotate(false);
  };

  return (
    <div className="h-full overflow-y-auto">
      <div className="px-6 xl:px-12 2xl:px-16 py-8">
        <div className="flex items-center justify-between mb-4 gap-2">
          <h2 className="text-lg font-semibold text-gray-900">Secrets</h2>
          <div className="flex gap-2">
            <button
              type="button"
              onClick={() => setConfirmRotate(true)}
              className="px-4 py-2 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 transition-colors"
            >
              Rotate Encryption Key
            </button>
            <button
              type="button"
              onClick={() => setShowCreate(true)}
              className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 transition-colors"
            >
              Create Secret
            </button>
          </div>
        </div>

        <p className="text-sm text-gray-600 mb-4">
          A secret is a credential stored encrypted, by name, for HERD to use, such as a hypervisor&apos;s login. Its
          value is never shown after it is stored: replace it to change it. A secret a hypervisor uses cannot be
          deleted. Webhook signing keys are not listed here; each is removed with its webhook.
        </p>

        <div className="bg-white rounded-lg border border-gray-200 overflow-hidden">
          <LoadErrorNotice what="secrets" query={secretsQuery} isEmpty={noAdminSecrets} className="m-4" />
          {state === "loading" ? (
            <p className="text-sm text-gray-500 px-4 py-4">Loading secrets...</p>
          ) : state === "error" ? (
            <LoadError
              what="secrets"
              error={secretsQuery.error}
              onRetry={() => void secretsQuery.refetch()}
              retrying={secretsQuery.isFetching}
              className="m-4"
            />
          ) : state === "empty" ? (
            <p className="text-sm text-gray-500 px-4 py-4">No secrets yet</p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[800px] text-sm text-left">
                <thead className="bg-gray-50 text-gray-600 uppercase text-xs">
                  <tr>
                    <th scope="col" className="px-4 py-3">Name</th>
                    <th scope="col" className="px-4 py-3">Type</th>
                    <th scope="col" className="px-4 py-3">Description</th>
                    <th scope="col" className="px-4 py-3">Key version</th>
                    <th scope="col" className="px-4 py-3">Updated</th>
                    <th scope="col" className="px-4 py-3">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-100">
                  {secrets.map((secret) => {
                    const deleting = remove.isPending && remove.variables === secret.id;
                    return (
                      <tr key={secret.id} className="hover:bg-gray-50">
                        <td className="px-4 py-3 font-mono text-xs text-gray-900">
                          <SecretName name={secret.name} />
                        </td>
                        <td className="px-4 py-3 text-gray-600">{secretTypeLabel(secret.type)}</td>
                        <td className={`px-4 py-3 text-gray-600 ${BREAK_ANYWHERE_CLASS}`}>
                          <bdi>{containedText(secret.description ?? "")}</bdi>
                        </td>
                        <td className="px-4 py-3 text-gray-600">{secret.key_version}</td>
                        <td className="px-4 py-3 text-gray-500">{new Date(secret.updated_at).toLocaleString()}</td>
                        <td className="px-4 py-3">
                          <div className="flex flex-wrap gap-3">
                            <button
                              type="button"
                              {...listRead.hold(() => setEditTarget(secret))}
                              disabled={deleting}
                              aria-label={`Edit secret ${secret.name}`}
                              className={`${ACTION_CLASS} text-blue-600 hover:text-blue-800`}
                            >
                              Edit
                            </button>
                            <button
                              type="button"
                              {...listRead.hold(() => setDeleteTarget(secret))}
                              disabled={deleting}
                              aria-label={`Delete secret ${secret.name}`}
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

      <CreateSecretDialog open={showCreate} onClose={() => setShowCreate(false)} />

      <EditSecretDialog secret={editTarget} onClose={() => setEditTarget(null)} onSaved={listRead.succeeded} />

      <ConfirmDialog
        open={deleteTarget !== null}
        title="Delete secret"
        description={
          <>
            Delete &quot;{deleteTarget && <SecretName name={deleteTarget.name} />}&quot;? Its value is erased and
            cannot be recovered. A secret a hypervisor uses is not deleted.
          </>
        }
        confirmLabel="Delete"
        destructive
        onConfirm={handleDelete}
        onCancel={() => setDeleteTarget(null)}
      />

      <ConfirmDialog
        open={confirmRotate}
        title="Rotate encryption key"
        description={
          <>
            Re-encrypt every stored secret, webhook signing keys included, under a new data key. No value changes, and{" "}
            <code>SECRETS_KEK</code> stays as it is. This is not the answer to a leaked credential (replace that
            secret&apos;s value) or to a leaked <code>SECRETS_KEK</code> (follow the <code>SECRETS_KEK_PREVIOUS</code>{" "}
            steps in docs/OPERATIONS.md, Secrets-service key rotation). With more than one secrets replica, do not run it
            while the replicas run different <code>SECRETS_KEK</code> values.
          </>
        }
        confirmLabel="Rotate"
        onConfirm={handleRotate}
        onCancel={() => setConfirmRotate(false)}
      />
    </div>
  );
}
