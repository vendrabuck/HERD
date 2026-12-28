import toast, { type ToastOptions } from "react-hot-toast";
import { mayHaveBeenCreated } from "@/api/oneTimeSecret";
import { errorDetail, responseStatus } from "@/lib/errors";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";

/**
 * Whether a failed removal, restore, or bell action may still have taken
 * effect, by its route's outcome rule. Each route's rule is read from the
 * route itself and written down in the removal route table
 * (`src/test/removal/removalRoutes.ts`).
 */
export type RemovalOutcomeRule = (err: unknown) => boolean;

/**
 * The shared outcome rule (`mayHaveBeenCreated`): the route answers its 4xx
 * and its 503 with nothing changed (it refuses before it acts, and its only
 * 503 is raised before it acts or comes from the gateway), so only another
 * failure (no answer, an unreadable one, a 500, a gateway 502 or 504) may
 * have taken effect. The default for every helper here.
 */
export const REFUSES_WITH_4XX_OR_503: RemovalOutcomeRule = mayHaveBeenCreated;

/**
 * The rule of a route that may answer 503 after it acted: a proxy that maps
 * the upstream service's 5xx, or a lost upstream answer, to its own 503 (the
 * reservations service's fork version restore, the notifications service's
 * preferences save). Only a 4xx means nothing changed; every other failure, a
 * 503 included, may have taken effect.
 */
export const REFUSES_WITH_4XX_ONLY: RemovalOutcomeRule = (err) => {
  const status = responseStatus(err);
  return !(status !== null && status >= 400 && status <= 499);
};

/**
 * What a refusal says: a fixed fallback shown when the service sent no text
 * of its own (`errorDetail`), or the caller's own formatter for a route whose
 * refusal carries a structured detail (a device or port still cabled, a
 * topology in use).
 */
export type RefusalText = string | ((err: unknown) => string);

function refusalText(err: unknown, refusal: RefusalText): string {
  return typeof refusal === "function" ? refusal(err) : errorDetail(err, refusal);
}

/**
 * The text for a failed delete, revoke, restore, or bell action. A refusal
 * (`rule` says nothing changed) shows the service's text (`refusal`, see
 * `RefusalText`); any other failure (no answer, an unreadable one, a 500, a
 * gateway 502 or 504, and a 503 where `rule` is `REFUSES_WITH_4XX_ONLY`) may
 * have taken effect, and `lostText` says so. The notification bell shows it
 * inline (INTEG-UI-10); `toastRemovalFailure` shows it in a toast.
 */
export function removalFailureText(
  err: unknown,
  lostText: string,
  refusal: RefusalText,
  rule: RemovalOutcomeRule = REFUSES_WITH_4XX_OR_503,
): string {
  return rule(err) ? lostText : refusalText(err, refusal);
}

/**
 * A failed removal or restore on a page (every page in the removal route
 * table that shows its outcome in a toast: the list pages' deletes, the API
 * Tokens page's revoke, the fork version restore), and a failed save of the
 * notification settings (INTEG-UI-5). A refusal shows
 * `removalFailureText`'s refusal text in a toast; a failure that may have
 * taken effect shows `lostText` in a toast that stays until dismissed. The
 * caller's hook reads the list again whatever the outcome, and does not make
 * the failure wait for that read, so the message comes first and the list
 * then shows what is stored. `refusalOptions` go to the refusal's toast, for a
 * refusal that holds operator text (`BREAK_ANYWHERE_CLASS`). `lostToastId` names
 * the toast that stays, for a caller that takes it down itself.
 */
export function toastRemovalFailure(
  err: unknown,
  lostText: string,
  refusal: RefusalText,
  rule: RemovalOutcomeRule = REFUSES_WITH_4XX_OR_503,
  refusalOptions?: ToastOptions,
  lostToastId?: string,
): void {
  if (rule(err)) toastErrorUntilDismissed(lostText, { id: lostToastId });
  else if (refusalOptions) toast.error(refusalText(err, refusal), refusalOptions);
  else toast.error(refusalText(err, refusal));
}

/**
 * The sentence a bulk removal adds for its rows that got no usable answer
 * (each row's own request, judged by the shared rule): "No usable answer came
 * back for 1 device, so it may have been deleted. Check the list before
 * trying again." `counted` is the counted noun ("1 device", "2 devices").
 */
export function bulkAnswerLostSentence(counted: string, many: boolean, done: string): string {
  return `No usable answer came back for ${counted}, so ${many ? "they" : "it"} may have been ${done}. Check the list before trying again.`;
}

/**
 * Show a bulk removal's summary: in a toast that stays until dismissed when
 * a row got no usable answer (the summary then says it may have been acted
 * on), in an error toast when a row was refused, else in a success toast.
 */
export function toastBulkOutcome(
  message: string,
  outcome: { failures: readonly unknown[]; unanswered: readonly unknown[] },
): void {
  if (outcome.unanswered.length > 0) toastErrorUntilDismissed(message);
  else if (outcome.failures.length > 0) toast.error(message);
  else toast.success(message);
}
