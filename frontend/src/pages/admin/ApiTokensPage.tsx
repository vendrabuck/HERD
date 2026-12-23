import { useState } from "react";
import toast from "react-hot-toast";
import { useAllUsers } from "@/api/admin";
import { API_TOKENS_KEY, useApiTokens, useRevokeApiToken } from "@/api/apiTokens";
import { CreateApiTokenDialog } from "@/components/admin/CreateApiTokenDialog";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { apiTokenStatus, type ApiTokenStatus } from "@/lib/apiTokens";
import { loadState, noEntries } from "@/lib/loadState";
import { NameOrWords } from "@/components/ui/NameOrWords";
import { accountLabel } from "@/lib/nameLabels";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import { toastRemovalFailure } from "@/lib/removalOutcome";
import { useAuthStore } from "@/stores/authStore";
import type { ApiToken } from "@/types/apiToken.types";
import { HELD_CONTROL_CLASS, useReadAfterAction } from "@/hooks/useReadAfterAction";

// The badge for each derived status: the status key picks the color in
// StatusBadge, the label is the text.
/** The revoke failed without a refusal from the server: the token may be revoked. */
const REVOKE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the API token may have been revoked. Check the list before trying again.";

const STATUS_BADGE: Record<ApiTokenStatus, { status: string; label: string }> = {
  active: { status: "TOKEN_ACTIVE", label: "Active" },
  expired: { status: "TOKEN_EXPIRED", label: "Expired" },
  revoked: { status: "TOKEN_REVOKED", label: "Revoked" },
};

function when(value: string | null, none: string): string {
  return value ? new Date(value).toLocaleString() : none;
}

/**
 * Administration, API Tokens (issue #1330; IAM-APITOK-12 to IAM-APITOK-14).
 * Reached only through the AdminGuard route group, so it carries no role
 * check of its own; every admin and superadmin sees every token, as the list
 * route answers them (IAM-APITOK-6), and may revoke any (IAM-APITOK-7).
 */
export function ApiTokensPage() {
  const callerRole = useAuthStore((s) => s.user?.role);
  const tokensQuery = useApiTokens();
  // A removal reads the list again without waiting for that read (issue
  // #1799), so the rows' actions are held until it lands or fails, also
  // across leaving the page and coming back (useReadAfterAction): a row the
  // server already took is never acted on again from the old list.
  const listRead = useReadAfterAction(tokensQuery, API_TOKENS_KEY);
  const state = loadState(tokensQuery, noEntries);
  const tokens = tokensQuery.data ?? [];

  const usersQuery = useAllUsers();
  const principalOf = (id: string) => usersQuery.data?.find((u) => u.id === id);

  const revoke = useRevokeApiToken();
  const [showCreate, setShowCreate] = useState(false);
  const [revokeTarget, setRevokeTarget] = useState<ApiToken | null>(null);

  const handleRevoke = async () => {
    if (!revokeTarget) return;
    try {
      await revoke.mutateAsync(revokeTarget.id);
      listRead.succeeded();
      toast.success("API token revoked");
    } catch (err: unknown) {
      toastRemovalFailure(err, REVOKE_ANSWER_LOST_TEXT, "Failed to revoke API token");
    }
    setRevokeTarget(null);
  };

  // One clock read per render: every row is judged against the same instant.
  const now = new Date();

  return (
    <div className="h-full overflow-y-auto">
      <div className="px-6 xl:px-12 2xl:px-16 py-8">
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-lg font-semibold text-gray-900">API Tokens</h2>
          <button
            type="button"
            onClick={() => setShowCreate(true)}
            className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 transition-colors"
          >
            Create Token
          </button>
        </div>

        <p className="text-sm text-gray-600 mb-4">
          An API token lets automation act as one account. A machine exchanges it at{" "}
          <code className="font-mono text-xs">POST /api/auth/tokens/exchange</code> for a
          short-lived access token carrying the token&apos;s role, which is never above the
          account&apos;s. The token itself is shown once, when it is created.
        </p>

        <div className="bg-white rounded-lg border border-gray-200 overflow-hidden">
          <LoadErrorNotice what="API tokens" query={tokensQuery} isEmpty={noEntries} className="m-4" />
          {state === "loading" ? (
            <p className="text-sm text-gray-500 px-4 py-4">Loading API tokens...</p>
          ) : state === "error" ? (
            <LoadError
              what="API tokens"
              error={tokensQuery.error}
              onRetry={() => void tokensQuery.refetch()}
              retrying={tokensQuery.isFetching}
              className="m-4"
            />
          ) : state === "empty" ? (
            <p className="text-sm text-gray-500 px-4 py-4">No API tokens yet</p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[900px] text-sm text-left">
                <thead className="bg-gray-50 text-gray-600 uppercase text-xs">
                  <tr>
                    <th scope="col" className="px-4 py-3">Name</th>
                    <th scope="col" className="px-4 py-3">Principal</th>
                    <th scope="col" className="px-4 py-3">Role</th>
                    <th scope="col" className="px-4 py-3">Status</th>
                    <th scope="col" className="px-4 py-3">Expires</th>
                    <th scope="col" className="px-4 py-3">Last Used</th>
                    <th scope="col" className="px-4 py-3">Created</th>
                    <th scope="col" className="px-4 py-3">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-100">
                  {tokens.map((token) => {
                    const status = apiTokenStatus(token, now);
                    const badge = STATUS_BADGE[status];
                    const principal = principalOf(token.principal_id);
                    return (
                      <tr key={token.id} className="hover:bg-gray-50">
                        <td className="px-4 py-3 font-medium text-gray-900 break-all">{token.name}</td>
                        <td className="px-4 py-3 text-gray-600" title={token.principal_id}>
                          <NameOrWords
                            label={accountLabel(token.principal_id, usersQuery)}
                            kind="Account"
                            id={token.principal_id}
                          />
                          {/* The exchange refuses a token whose account is
                              inactive (IAM-APITOK-8), whatever its own status. */}
                          {principal && !principal.is_active && (
                            <span className="ml-1 text-xs text-amber-700">(account inactive)</span>
                          )}
                        </td>
                        <td className="px-4 py-3 text-gray-600">{token.role}</td>
                        <td className="px-4 py-3">
                          <StatusBadge status={badge.status} label={badge.label} />
                        </td>
                        <td className="px-4 py-3 text-gray-500">{when(token.expires_at, "Never")}</td>
                        <td className="px-4 py-3 text-gray-500">{when(token.last_used_at, "Never")}</td>
                        <td className="px-4 py-3 text-gray-500">
                          {new Date(token.created_at).toLocaleDateString()}
                        </td>
                        <td className="px-4 py-3">
                          {status !== "revoked" && (
                            <button
                              type="button"
                              {...listRead.hold(() => setRevokeTarget(token))}
                              aria-label={`Revoke API token ${token.name}`}
                              className={`text-xs text-red-600 hover:text-red-800 ${HELD_CONTROL_CLASS}`}
                            >
                              Revoke
                            </button>
                          )}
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

      <CreateApiTokenDialog
        open={showCreate}
        onClose={() => setShowCreate(false)}
        callerRole={callerRole}
      />

      <ConfirmDialog
        open={revokeTarget !== null}
        title="Revoke API token"
        description={
          <>
            Revoke &quot;
            {revokeTarget && <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(revokeTarget.name)}</bdi>}
            &quot;? It can no longer be exchanged for an access token; an access token it already got stays valid until
            it expires. A revoked token cannot be restored.
          </>
        }
        confirmLabel="Revoke"
        destructive
        onConfirm={handleRevoke}
        onCancel={() => setRevokeTarget(null)}
      />
    </div>
  );
}
