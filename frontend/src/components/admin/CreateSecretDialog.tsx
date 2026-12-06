import { useEffect, useRef, useState } from "react";
import toast from "react-hot-toast";
import { mayHaveBeenCreated } from "@/api/oneTimeSecret";
import { useCreateSecret } from "@/api/secrets";
import { Modal } from "@/components/ui/Modal";
import { OneTimeSecretLeaveGuard } from "@/components/admin/OneTimeSecretLeaveGuard";
import { PasteNotice, SecretEntriesFields } from "@/components/admin/SecretEntriesFields";
import {
  NO_TEXT_ASSIST,
  PASSWORD_MANAGER_OPT_OUT,
  describedBy,
  useOneLinePasteGuard,
} from "@/components/admin/secretFieldGuards";
import { errorDetail } from "@/lib/errors";
import { BREAK_ANYWHERE_CLASS, isolated } from "@/lib/operatorText";
import {
  DEFAULT_SECRET_TYPE,
  SECRET_DESCRIPTION_MAX,
  SECRET_NAME_MAX,
  SECRET_TYPES,
  emptyEntry,
  secretCreateBody,
  secretFormProblem,
  type SecretEntryDraft,
  type SecretForm,
} from "@/lib/secrets";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import { UNSAVED_SECRET_SAVING_TEXT } from "@/lib/unsavedChanges";
import type { SecretCreate, SecretSummary, SecretType } from "@/types/secret.types";

/** The create request failed without a refusal from the server: the secret may exist. */
const CREATE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the secret may have been created. Check the list before creating it again.";

const FIELD_CLASS =
  "w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100 disabled:text-gray-400";

/**
 * The Create secret dialog (OPS-SECRET-26, OPS-SECRET-27): the name, the
 * type, the description, and the value's entries, sent once; the server never
 * returns the value, so there is nothing to show afterwards and the dialog
 * closes on success.
 *
 * What the admin types lives ONLY in the state of `CreateSecretFlow`, mounted
 * while the dialog is open and unmounted when it closes, so closing the
 * dialog (Cancel, the close button, Escape, or a success) drops it. The
 * request goes through `useCreateSecret`, which keeps neither the body nor the
 * answer, and the list is refetched whatever the outcome.
 *
 * While the request is out the dialog's own close paths do nothing, the page
 * asks before an in-app navigation leaves it, and the browser asks before a
 * reload or a tab close (`OneTimeSecretLeaveGuard`). An answer that lands
 * after the flow unmounted is never reported as a success: a toast that stays
 * until dismissed says the secret was created but this page never confirmed
 * it. A failure that is not a refusal the server wrote (`mayHaveBeenCreated`)
 * says the secret may have been created; a refusal shows the server's text
 * and the form stays as typed.
 */
export function CreateSecretDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { create, isPending } = useCreateSecret();

  const close = () => {
    if (isPending) return;
    onClose();
  };

  return (
    <>
      <Modal open={open} onClose={close} title="Create secret" className="max-w-lg">
        {open && <CreateSecretFlow create={create} isPending={isPending} onCancel={close} onCreated={onClose} />}
      </Modal>
      {open && (
        // No value is ever shown, so the guard only ever asks while the request is out.
        <OneTimeSecretLeaveGuard
          stage={isPending ? "creating" : "form"}
          creatingText={UNSAVED_SECRET_SAVING_TEXT}
          shownText={UNSAVED_SECRET_SAVING_TEXT}
        />
      )}
    </>
  );
}

function CreateSecretFlow({
  create,
  isPending,
  onCancel,
  onCreated,
}: {
  create: (body: SecretCreate) => Promise<SecretSummary>;
  isPending: boolean;
  onCancel: () => void;
  onCreated: () => void;
}) {
  const [name, setName] = useState("");
  const [type, setType] = useState<SecretType>(DEFAULT_SECRET_TYPE);
  const [description, setDescription] = useState("");
  const [entries, setEntries] = useState<SecretEntryDraft[]>(() => [emptyEntry()]);
  const nameGuard = useOneLinePasteGuard();
  const descriptionGuard = useOneLinePasteGuard();

  // False once this flow has unmounted: an answer that lands after that has
  // nowhere to be shown.
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const submit = async () => {
    const form: SecretForm = { name, type, description, entries };
    const problem = secretFormProblem(form);
    if (problem) {
      toast.error(problem);
      return;
    }
    try {
      const answer = await create(secretCreateBody(form));
      if (!mounted.current) {
        // The name is operator text: isolated, and broken anywhere when long.
        toastErrorUntilDismissed(
          `Secret "${isolated(answer.name)}" was created after the page was left, so this page never confirmed it. Check the list.`,
          { className: BREAK_ANYWHERE_CLASS },
        );
        return;
      }
      toast.success("Secret created");
      onCreated();
    } catch (err: unknown) {
      if (mayHaveBeenCreated(err)) toastErrorUntilDismissed(CREATE_ANSWER_LOST_TEXT);
      else toast.error(errorDetail(err, "Failed to create secret"));
    }
  };

  return (
    <div className="space-y-4">
      <div>
        <label htmlFor="secret-name" className="block text-sm font-medium text-gray-700 mb-1">
          Name
        </label>
        <input
          id="secret-name"
          type="text"
          value={name}
          onChange={(e) => {
            nameGuard.clear();
            setName(e.target.value);
          }}
          onPaste={nameGuard.guard}
          onDrop={nameGuard.guard}
          disabled={isPending}
          aria-describedby={describedBy("secret-name-hint", "secret-name-notice", nameGuard.notice)}
          {...PASSWORD_MANAGER_OPT_OUT}
          {...NO_TEXT_ASSIST}
          className={`${FIELD_CLASS} font-mono`}
        />
        <PasteNotice id="secret-name-notice" notice={nameGuard.notice} />
        <p id="secret-name-hint" className="mt-1 text-xs text-gray-500">
          1 to {SECRET_NAME_MAX} characters, no control characters or line breaks, unique. It cannot be changed
          later. A name starting with webhook-signing-key- is kept for webhook signing keys.
        </p>
      </div>

      <SecretTypeField id="secret-type" value={type} onChange={setType} disabled={isPending} />

      <div>
        <label htmlFor="secret-description" className="block text-sm font-medium text-gray-700 mb-1">
          Description (optional)
        </label>
        <input
          id="secret-description"
          type="text"
          value={description}
          onChange={(e) => {
            descriptionGuard.clear();
            setDescription(e.target.value);
          }}
          onPaste={descriptionGuard.guard}
          onDrop={descriptionGuard.guard}
          disabled={isPending}
          aria-describedby={describedBy("secret-description-hint", "secret-description-notice", descriptionGuard.notice)}
          {...PASSWORD_MANAGER_OPT_OUT}
          className={FIELD_CLASS}
        />
        <PasteNotice id="secret-description-notice" notice={descriptionGuard.notice} />
        <p id="secret-description-hint" className="mt-1 text-xs text-gray-500">
          At most {SECRET_DESCRIPTION_MAX} characters. Shown in the list; never put a credential here.
        </p>
      </div>

      <SecretEntriesFields entries={entries} onChange={setEntries} disabled={isPending} />

      <div className="flex justify-end gap-2 pt-2">
        <button
          type="button"
          onClick={onCancel}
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

/**
 * The type select, offering the five types the server accepts. The edit form
 * passes `storedType` when the secret's own type is not one of them: it is
 * offered first, as the server answered it and isolated, so an untouched
 * select keeps it.
 */
export function SecretTypeField<T extends string>({
  id,
  value,
  onChange,
  disabled,
  storedType,
}: {
  id: string;
  value: T;
  onChange: (type: T) => void;
  disabled: boolean;
  storedType?: string;
}) {
  return (
    <div>
      <label htmlFor={id} className="block text-sm font-medium text-gray-700 mb-1">
        Type
      </label>
      <select
        id={id}
        value={value}
        onChange={(e) => onChange(e.target.value as T)}
        disabled={disabled}
        className={FIELD_CLASS}
      >
        {storedType !== undefined && <option value={storedType}>{isolated(storedType)}</option>}
        {SECRET_TYPES.map((t) => (
          <option key={t.value} value={t.value}>
            {t.label}
          </option>
        ))}
      </select>
    </div>
  );
}
