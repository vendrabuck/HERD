import { UnsavedChangesDialog } from "@/components/ui/UnsavedChangesDialog";
import { useUnsavedChangesGuard } from "@/hooks/useUnsavedChangesGuard";

/**
 * What a navigation away from a one-time secret flow would lose: nothing on
 * the form, a secret the server may be issuing while the request is out, or
 * the secret on screen.
 */
export type OneTimeSecretStage = "form" | "creating" | "shown";

/**
 * The leave question while a one-time secret is at stake (issue #1330; the
 * API token create dialog and the webhook register dialog): while the request
 * is out or the secret is shown, the page asks before an in-app navigation
 * leaves it and the browser asks before a reload or a tab close
 * (`useUnsavedChangesGuard`), with the text for that stage. The dialog mounts
 * it only while it is open, so the page holds no blocker otherwise.
 */
export function OneTimeSecretLeaveGuard({
  stage,
  creatingText,
  shownText,
}: {
  stage: OneTimeSecretStage;
  creatingText: string;
  shownText: string;
}) {
  const guard = useUnsavedChangesGuard(stage !== "form");
  return (
    <UnsavedChangesDialog
      blocker={guard.blocker}
      description={stage === "creating" ? creatingText : shownText}
    />
  );
}
