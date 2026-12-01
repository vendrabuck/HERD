import type { Blocker } from "react-router-dom";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import {
  LEAVE_LABEL,
  STAY_LABEL,
  UNSAVED_CHANGES_TITLE,
} from "@/lib/unsavedChanges";

/**
 * The question an in-app navigation away from unsaved edits waits on (issue
 * #1342): open exactly while `blocker` is `blocked`. Leave proceeds with the
 * held navigation once; Keep editing, Escape, or the dialog's own cancel
 * resets the blocker and keeps the page as it was.
 */
export function UnsavedChangesDialog({
  blocker,
  description,
}: {
  blocker: Blocker;
  description: string;
}) {
  return (
    <ConfirmDialog
      open={blocker.state === "blocked"}
      title={UNSAVED_CHANGES_TITLE}
      description={description}
      confirmLabel={LEAVE_LABEL}
      cancelLabel={STAY_LABEL}
      destructive
      onConfirm={() => {
        if (blocker.state === "blocked") blocker.proceed();
      }}
      onCancel={() => {
        if (blocker.state === "blocked") blocker.reset();
      }}
    />
  );
}
