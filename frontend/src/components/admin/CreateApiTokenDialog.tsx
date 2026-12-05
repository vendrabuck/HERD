import { useMemo, useRef, useState } from "react";
import toast from "react-hot-toast";
import { useAllUsers } from "@/api/admin";
import { useCreateApiToken } from "@/api/apiTokens";
import { Modal } from "@/components/ui/Modal";
import { LoadError } from "@/components/ui/LoadError";
import { OneTimeSecretPanel } from "@/components/admin/OneTimeSecretPanel";
import { canMintForPrincipal, expiryChoice, mintableRoles } from "@/lib/apiTokens";
import { errorDetail } from "@/lib/errors";
import { loadState } from "@/lib/loadState";
import type { ApiTokenCreate, ApiTokenCreated, ApiTokenRole } from "@/types/apiToken.types";
import type { User } from "@/types/auth.types";

const FIELD_CLASS =
  "w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100 disabled:text-gray-400";

/**
 * The Create API token dialog (IAM-APITOK-13, IAM-APITOK-14): a form, then,
 * once the server answers, the one-time display of the raw token.
 *
 * The token lives ONLY in the state of `CreateApiTokenFlow`, which is mounted
 * while the dialog is open and unmounted when it closes, so closing the dialog
 * (Done, the close button, or Escape) drops the token; reopening starts an
 * empty form. The Modal itself stays mounted, so the browser's native dialog
 * returns focus to the control that opened it. While the create request is in
 * flight the dialog does not close, so an answer cannot land in a flow that
 * is gone, minting a token nobody saw.
 */
export function CreateApiTokenDialog({
  open,
  onClose,
  callerRole,
}: {
  open: boolean;
  onClose: () => void;
  /** The signed-in viewer's role; the form offers only what it may mint. */
  callerRole: string | null | undefined;
}) {
  const { create, isPending } = useCreateApiToken();
  const [revealed, setRevealed] = useState(false);

  const close = () => {
    if (isPending) return;
    setRevealed(false);
    onClose();
  };

  return (
    <Modal
      open={open}
      onClose={close}
      title={revealed ? "API token created" : "Create API token"}
      className="max-w-lg"
    >
      {open && (
        <CreateApiTokenFlow
          callerRole={callerRole}
          create={create}
          isPending={isPending}
          onRevealed={() => setRevealed(true)}
          onClose={close}
        />
      )}
    </Modal>
  );
}

function principalLabel(user: User): string {
  return `${user.username} (${user.role}${user.is_active ? "" : ", inactive"})`;
}

function CreateApiTokenFlow({
  callerRole,
  create,
  isPending,
  onRevealed,
  onClose,
}: {
  callerRole: string | null | undefined;
  create: (body: ApiTokenCreate) => Promise<ApiTokenCreated>;
  isPending: boolean;
  onRevealed: () => void;
  onClose: () => void;
}) {
  const usersQuery = useAllUsers();
  const usersState = loadState(usersQuery);

  // Principals the caller may mint for (IAM-APITOK-2), active or not
  // (IAM-APITOK-1), by username.
  const principals = useMemo(
    () =>
      (usersQuery.data ?? [])
        .filter((u) => canMintForPrincipal(callerRole, u.role))
        .sort((a, b) => a.username.localeCompare(b.username)),
    [usersQuery.data, callerRole],
  );

  const [name, setName] = useState("");
  const [principalId, setPrincipalId] = useState("");
  const [role, setRole] = useState<ApiTokenRole>("user");
  const [expiry, setExpiry] = useState("");
  const expiryRef = useRef<HTMLInputElement>(null);
  const [created, setCreated] = useState<ApiTokenCreated | null>(null);

  const principal = principals.find((u) => u.id === principalId) ?? null;
  const roles = mintableRoles(callerRole, principal?.role);

  const choosePrincipal = (id: string) => {
    setPrincipalId(id);
    const next = principals.find((u) => u.id === id);
    // Keep the chosen role while the new principal still allows it; otherwise
    // fall back to the least privileged one.
    if (!mintableRoles(callerRole, next?.role).includes(role)) setRole("user");
  };

  const submit = async () => {
    if (name === "") {
      toast.error("Name is required");
      return;
    }
    if (!principal) {
      toast.error("Principal is required");
      return;
    }
    const choice = expiryChoice(expiry, expiryRef.current?.validity.badInput ?? false);
    if (choice.kind === "invalid") {
      toast.error("Enter a complete expiry date and time, or clear the field");
      return;
    }
    const body: ApiTokenCreate = { name, principal_id: principal.id, role };
    if (choice.kind === "at") body.expires_at = choice.iso;
    try {
      const answer = await create(body);
      setCreated(answer);
      onRevealed();
      toast.success("API token created");
    } catch (err: unknown) {
      toast.error(errorDetail(err, "Failed to create API token"));
    }
  };

  if (created) {
    const owner = principals.find((u) => u.id === created.principal_id);
    return (
      <OneTimeSecretPanel label="API token" noun="API token" value={created.token} onDone={onClose}>
        <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
          <dt className="text-gray-500">Name</dt>
          <dd className="text-gray-900 break-all">{created.name}</dd>
          <dt className="text-gray-500">Principal</dt>
          <dd className="text-gray-900">{owner ? owner.username : created.principal_id}</dd>
          <dt className="text-gray-500">Role</dt>
          <dd className="text-gray-900">{created.role}</dd>
          <dt className="text-gray-500">Expires</dt>
          <dd className="text-gray-900">
            {created.expires_at ? new Date(created.expires_at).toLocaleString() : "Never"}
          </dd>
        </dl>
      </OneTimeSecretPanel>
    );
  }

  return (
    <div className="space-y-4">
      <div>
        <label htmlFor="api-token-name" className="block text-sm font-medium text-gray-700 mb-1">
          Name
        </label>
        <input
          id="api-token-name"
          type="text"
          value={name}
          onChange={(e) => setName(e.target.value)}
          aria-describedby="api-token-name-hint"
          autoComplete="off"
          className={FIELD_CLASS}
        />
        <p id="api-token-name-hint" className="mt-1 text-xs text-gray-500">
          1 to 100 characters, for example the pipeline that will use it.
        </p>
      </div>

      <div>
        <label
          htmlFor="api-token-principal"
          className="block text-sm font-medium text-gray-700 mb-1"
        >
          Principal
        </label>
        <select
          id="api-token-principal"
          value={principalId}
          onChange={(e) => choosePrincipal(e.target.value)}
          aria-describedby="api-token-principal-hint"
          className={FIELD_CLASS}
        >
          <option value="">
            {usersState === "loading" ? "Loading accounts..." : "Select an account"}
          </option>
          {principals.map((u) => (
            <option key={u.id} value={u.id}>
              {principalLabel(u)}
            </option>
          ))}
        </select>
        <p id="api-token-principal-hint" className="mt-1 text-xs text-gray-500">
          The account the token acts as. Only accounts whose role is not above yours are listed.
        </p>
        {usersState === "error" && (
          <LoadError
            what="accounts"
            error={usersQuery.error}
            onRetry={() => void usersQuery.refetch()}
            retrying={usersQuery.isFetching}
            className="mt-2"
          />
        )}
      </div>

      <div>
        <label htmlFor="api-token-role" className="block text-sm font-medium text-gray-700 mb-1">
          Role
        </label>
        <select
          id="api-token-role"
          value={principal ? role : ""}
          onChange={(e) => setRole(e.target.value as ApiTokenRole)}
          disabled={!principal}
          aria-describedby="api-token-role-hint"
          className={FIELD_CLASS}
        >
          {principal ? (
            roles.map((r) => (
              <option key={r} value={r}>
                {r}
              </option>
            ))
          ) : (
            <option value="">Select a principal first</option>
          )}
        </select>
        <p id="api-token-role-hint" className="mt-1 text-xs text-gray-500">
          Never above the principal&apos;s role or yours.
        </p>
      </div>

      <div>
        <label htmlFor="api-token-expiry" className="block text-sm font-medium text-gray-700 mb-1">
          Expires (optional)
        </label>
        <input
          id="api-token-expiry"
          ref={expiryRef}
          type="datetime-local"
          value={expiry}
          onChange={(e) => setExpiry(e.target.value)}
          aria-describedby="api-token-expiry-hint"
          className={FIELD_CLASS}
        />
        <p id="api-token-expiry-hint" className="mt-1 text-xs text-gray-500">
          Your local time. Leave empty for a token that never expires.
        </p>
      </div>

      <div className="flex justify-end gap-2 pt-2">
        <button
          type="button"
          onClick={onClose}
          disabled={isPending}
          className="px-4 py-2 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 disabled:opacity-50 transition-colors"
        >
          Cancel
        </button>
        <button
          type="button"
          onClick={() => void submit()}
          disabled={isPending}
          className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 disabled:opacity-50 transition-colors"
        >
          {isPending ? "Creating..." : "Create"}
        </button>
      </div>
    </div>
  );
}
