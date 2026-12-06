import toast from "react-hot-toast";
import { mayHaveBeenCreated } from "@/api/oneTimeSecret";
import { errorDetail } from "@/lib/errors";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";

/**
 * A failed delete or revoke on a list page (the Secrets page's delete, the API
 * Tokens page's revoke, the Webhooks page's delete, the Topology Templates
 * page's delete). The shared outcome rule (`mayHaveBeenCreated`) holds for
 * each of those routes: each answers its 4xx and its 503 with nothing
 * removed (a webhook whose key the secrets service did not confirm removed
 * then shows Delete unfinished until a delete finishes, INTEG-HOOK-25), so a
 * refusal shows the service's text (`fallback` when it has none); any other
 * failure (no answer, an unreadable one, a 500, a gateway 502 or 504) may
 * have removed it, and `lostText` says so in a toast that stays until
 * dismissed. The caller's hook refetches the list whatever the outcome, so
 * the list shows what happened.
 */
export function toastRemovalFailure(err: unknown, lostText: string, fallback: string): void {
  if (mayHaveBeenCreated(err)) toastErrorUntilDismissed(lostText);
  else toast.error(errorDetail(err, fallback));
}
