import { useEffect, useRef, useState } from "react";
import toast from "react-hot-toast";
import { mayHaveBeenCreated } from "@/api/oneTimeSecret";
import { useUpdateSecret } from "@/api/secrets";
import { Modal } from "@/components/ui/Modal";
import { OneTimeSecretLeaveGuard } from "@/components/admin/OneTimeSecretLeaveGuard";
import { SecretTypeField } from "@/components/admin/CreateSecretDialog";
import { PasteNotice, SecretEntriesFields } from "@/components/admin/SecretEntriesFields";
import { PASSWORD_MANAGER_OPT_OUT, describedBy, useOneLinePasteGuard } from "@/components/admin/secretFieldGuards";
import { SecretName } from "@/components/admin/SecretName";
import { errorDetail } from "@/lib/errors";
import { BREAK_ANYWHERE_CLASS, isolated } from "@/lib/operatorText";
import {
  SECRET_DESCRIPTION_MAX,
  emptyEntry,
  holdsLineBreak,
  isSecretType,
  secretEditProblem,
  secretUpdateBody,
  type SecretEntryDraft,
} from "@/lib/secrets";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import { UNSAVED_SECRET_SAVING_TEXT } from "@/lib/unsavedChanges";
import type { SecretSummary, SecretUpdate } from "@/types/secret.types";

/** The edit request failed without a refusal from the server: the change may have been saved. */
const EDIT_ANSWER_LOST_TEXT =
  "No usable answer came back, so the change may have been saved. Check the list before trying again.";

const FIELD_CLASS =
  "w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100 disabled:text-gray-400";

/** Save with no field changed: the page sends nothing (OPS-SECRET-26). */
const NOTHING_CHANGED_TEXT = "No changes to save";

/**
 * The Edit secret dialog (OPS-SECRET-26, OPS-SECRET-27): the type and the
 * description, and, only when Replace the stored value is on, a new value in
 * entries, which replaces the whole stored value. The name cannot change, and
 * the stored value is never shown: the route that reveals it is not called.
 *
 * It holds what the admin types exactly as `CreateSecretDialog` does: only in
 * the state of `EditSecretFlow`, through a request that keeps nothing, with
 * the same close, leave, late-answer, and lost-answer rules. The list is
 * refetched whatever the outcome, so a 404 (another admin deleted the
 * secret) takes the stale row away.
 *
 * Every field starts as the secret's own, a type the page does not know
 * included, and the request carries only the fields the admin changed; with
 * none changed, Save sends no request and closes the dialog. A stored
 * description holding a line break is shown read-only: the one-line field
 * cannot hold it, so an edit there would drop the line break. Replace
 * description unlocks the field and empties it, so nothing of the old text is
 * altered: what is typed then is a new description, and an empty field clears
 * it (the request carries `description: ""`; the route keeps the stored one
 * when it is given null or nothing). Left alone, the stored description is
 * kept byte for byte and not sent.
 */
export function EditSecretDialog({
  secret,
  onClose,
  onSaved,
}: {
  secret: SecretSummary | null;
  onClose: () => void;
  /** Called when the server stored a change (not for an edit that changed nothing), before `onClose`. */
  onSaved?: () => void;
}) {
  const { update, isPending } = useUpdateSecret();
  const open = secret !== null;

  const close = () => {
    if (isPending) return;
    onClose();
  };

  return (
    <>
      <Modal
        open={open}
        onClose={close}
        title={
          <>
            Edit secret &quot;{secret && <SecretName name={secret.name} />}&quot;
          </>
        }
        className="max-w-lg"
      >
        {secret && (
          <EditSecretFlow
            key={secret.id}
            secret={secret}
            update={update}
            isPending={isPending}
            onCancel={close}
            onStored={() => onSaved?.()}
            onSaved={onClose}
          />
        )}
      </Modal>
      {open && (
        <OneTimeSecretLeaveGuard
          stage={isPending ? "creating" : "form"}
          creatingText={UNSAVED_SECRET_SAVING_TEXT}
          shownText={UNSAVED_SECRET_SAVING_TEXT}
        />
      )}
    </>
  );
}

function EditSecretFlow({
  secret,
  update,
  isPending,
  onCancel,
  onStored,
  onSaved,
}: {
  secret: SecretSummary;
  update: (request: { id: string; body: SecretUpdate }) => Promise<SecretSummary>;
  isPending: boolean;
  onCancel: () => void;
  onStored: () => void;
  onSaved: () => void;
}) {
  const [type, setType] = useState(secret.type);
  const [description, setDescription] = useState(secret.description ?? "");
  const [replaceValue, setReplaceValue] = useState(false);
  const [entries, setEntries] = useState<SecretEntryDraft[]>(() => [emptyEntry()]);
  const descriptionGuard = useOneLinePasteGuard();
  const [descriptionReplaced, setDescriptionReplaced] = useState(false);
  const descriptionLocked = holdsLineBreak(secret.description ?? "") && !descriptionReplaced;
  const descriptionField = useRef<HTMLInputElement>(null);

  const replaceDescription = () => {
    setDescriptionReplaced(true);
    setDescription("");
    descriptionField.current?.focus();
  };

  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const submit = async () => {
    const form = { type, description, replaceValue, entries };
    const problem = secretEditProblem(form, secret);
    if (problem) {
      toast.error(problem);
      return;
    }
    const body = secretUpdateBody(form, secret);
    if (Object.keys(body).length === 0) {
      toast.success(NOTHING_CHANGED_TEXT);
      onSaved();
      return;
    }
    try {
      const answer = await update({ id: secret.id, body });
      if (!mounted.current) {
        toastErrorUntilDismissed(
          `The change to secret "${isolated(answer.name)}" was saved after the page was left, so this page never confirmed it. Check the list.`,
          { className: BREAK_ANYWHERE_CLASS },
        );
        return;
      }
      onStored();
      toast.success(replaceValue ? "Secret value replaced" : "Secret updated");
      onSaved();
    } catch (err: unknown) {
      if (mayHaveBeenCreated(err)) toastErrorUntilDismissed(EDIT_ANSWER_LOST_TEXT);
      else toast.error(errorDetail(err, "Failed to update secret"));
    }
  };

  return (
    <div className="space-y-4">
      <SecretTypeField
        id="secret-edit-type"
        value={type}
        onChange={setType}
        disabled={isPending}
        storedType={isSecretType(secret.type) ? undefined : secret.type}
      />

      <div>
        <label htmlFor="secret-edit-description" className="block text-sm font-medium text-gray-700 mb-1">
          Description (optional)
        </label>
        <input
          ref={descriptionField}
          id="secret-edit-description"
          type="text"
          value={description}
          onChange={(e) => {
            descriptionGuard.clear();
            setDescription(e.target.value);
          }}
          onPaste={descriptionGuard.guard}
          onDrop={descriptionGuard.guard}
          disabled={isPending}
          readOnly={descriptionLocked}
          aria-describedby={describedBy(
            "secret-edit-description-hint",
            "secret-edit-description-notice",
            descriptionGuard.notice,
          )}
          {...PASSWORD_MANAGER_OPT_OUT}
          className={`${FIELD_CLASS} read-only:bg-gray-100`}
        />
        <PasteNotice id="secret-edit-description-notice" notice={descriptionGuard.notice} />
        <p id="secret-edit-description-hint" className="mt-1 text-xs text-gray-500">
          {descriptionLocked
            ? "This description has a line break, which this one-line field cannot hold, so it is kept as it is. Replace description empties the field for a new description, or none; a description with a line break is set through the API."
            : descriptionReplaced
              ? `A new description replaces the stored one; left empty, the description is cleared. At most ${SECRET_DESCRIPTION_MAX} characters. Shown in the list; never put a credential here.`
              : `At most ${SECRET_DESCRIPTION_MAX} characters. Shown in the list; never put a credential here.`}
        </p>
        {descriptionLocked && (
          <button
            type="button"
            onClick={replaceDescription}
            disabled={isPending}
            aria-describedby="secret-edit-description-hint"
            className="mt-1 text-sm text-blue-600 hover:text-blue-800 disabled:opacity-50"
          >
            Replace description
          </button>
        )}
      </div>

      <label className="flex items-center gap-2 text-sm text-gray-700">
        <input
          type="checkbox"
          checked={replaceValue}
          onChange={(e) => {
            // Turning it off drops what was typed, so no value is held that will not be sent.
            if (!e.target.checked) setEntries([emptyEntry()]);
            setReplaceValue(e.target.checked);
          }}
          disabled={isPending}
          className="rounded border-gray-300"
        />
        Replace the stored value
      </label>
      {replaceValue ? (
        <SecretEntriesFields entries={entries} onChange={setEntries} disabled={isPending} />
      ) : (
        <p className="text-xs text-gray-500">The stored value is kept. It is never shown here.</p>
      )}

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
          {isPending ? "Saving..." : "Save"}
        </button>
      </div>
    </div>
  );
}
