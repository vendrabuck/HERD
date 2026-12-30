import toast from "react-hot-toast";
import { useUpdateUserProfile } from "@/api/admin";
import { Modal } from "@/components/ui/Modal";
import { ProfileForm } from "@/components/profile/ProfileForm";
import { useOneSend } from "@/hooks/useOneSend";
import { PROFILE_ANSWER_LOST_TEXT, profileRefusalText } from "@/lib/profileEdit";
import { toastWriteFailure } from "@/lib/removalOutcome";
import type { ProfileUpdate, User } from "@/types/auth.types";

interface EditProfileDialogProps {
  user: User | null;
  onClose: () => void;
}

/**
 * The Users page Edit profile dialog (issue #1252): an admin or superadmin
 * edits any account's name, contact email, and phone through
 * PATCH /auth/users/{id}/profile. Built on the shared Modal, so it is the same
 * centred native dialog as every other modal (Modal.tsx carries m-auto).
 */
export function EditProfileDialog({ user, onClose }: EditProfileDialogProps) {
  return (
    <Modal open={user !== null} onClose={onClose} title="Edit profile">
      {user && <EditProfileFlow key={user.id} user={user} onClose={onClose} />}
    </Modal>
  );
}

/** Mounted for one opening on one account, so a save's end closes no dialog opened since. */
function EditProfileFlow({ user, onClose }: { user: User; onClose: () => void }) {
  const update = useUpdateUserProfile();
  const oneSend = useOneSend();

  const handleSave = (profile: ProfileUpdate) =>
    oneSend(async (isShown) => {
      try {
        await update.mutateAsync({ userId: user.id, profile });
        toast.success("Profile saved");
        if (isShown()) onClose();
      } catch (err) {
        toastWriteFailure(err, PROFILE_ANSWER_LOST_TEXT, profileRefusalText);
      }
    });

  return (
    <ProfileForm
      user={user}
      idPrefix="edit-profile"
      isPending={update.isPending}
      onSave={handleSave}
      onCancel={onClose}
    />
  );
}
