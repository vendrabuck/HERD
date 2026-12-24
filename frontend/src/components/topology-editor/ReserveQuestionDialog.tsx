import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import {
  CLONE_LABEL,
  CLONE_TO_RESERVE_TEXT,
  CLONE_TO_RESERVE_TITLE,
  RELOAD_TO_RESERVE_TEXT,
  SAVE_AND_RESERVE_LABEL,
  SAVE_TO_RESERVE_TEXT,
  SAVE_TO_RESERVE_TITLE,
} from "@/lib/reserveQuestion";
import { KEEP_EDITING_LABEL } from "@/lib/topologySaveConflict";

/**
 * The question Reserve Topology asks when the canvas on screen would not be the canvas
 * booked (TOPO-UI-9, issue #2343). A person who may not save the topology is offered a
 * clone instead of a save the server would refuse, and told to reload when that lets them
 * reserve the saved topology. Both buttons wait while the answer is carried out
 * (`ConfirmDialog`).
 */
export function ReserveQuestionDialog({
  open,
  maySave,
  reloadHelps,
  saving,
  onSave,
  onClone,
  onKeepEditing,
}: {
  open: boolean;
  maySave: boolean;
  /** The saved topology can be reserved as it is, once the page has read it again. */
  reloadHelps: boolean;
  /** A Save pressed before is still out; its answer may settle the question. */
  saving: boolean;
  onSave: () => Promise<void>;
  onClone: () => Promise<void>;
  onKeepEditing: () => void;
}) {
  const cloneText = reloadHelps ? `${CLONE_TO_RESERVE_TEXT} ${RELOAD_TO_RESERVE_TEXT}` : CLONE_TO_RESERVE_TEXT;
  return (
    <ConfirmDialog
      open={open}
      title={maySave ? SAVE_TO_RESERVE_TITLE : CLONE_TO_RESERVE_TITLE}
      description={maySave ? SAVE_TO_RESERVE_TEXT : cloneText}
      confirmLabel={maySave ? SAVE_AND_RESERVE_LABEL : CLONE_LABEL}
      cancelLabel={KEEP_EDITING_LABEL}
      confirmDisabled={saving}
      onConfirm={maySave ? onSave : onClone}
      onCancel={onKeepEditing}
    />
  );
}
