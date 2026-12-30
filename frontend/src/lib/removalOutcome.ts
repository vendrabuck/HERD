import toast, { type ToastOptions } from "react-hot-toast";
import { errorDetail, hasFields, isString, responseDetail, responseStatus, wroteDetail } from "@/lib/errors";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";

/**
 * Whether a failed write may still have taken effect, by its route's outcome
 * rule. The rules below are the ONE judgment of it in the frontend: no page
 * reads a status to decide it (`src/test/lint/writeEnds.test.ts`). Each removal
 * route's rule is read from the route itself and written down in the removal
 * route table (`src/test/removal/removalRoutes.ts`).
 */
export type WriteOutcomeRule = (err: unknown) => boolean;

/**
 * The rule of a route that may answer 503 after it acted: a proxy that maps
 * the upstream service's 5xx, or a lost upstream answer, to its own 503 (the
 * reservations service's fork version restore and wiring retry, the
 * notifications service's preferences save). Only a 4xx means nothing changed.
 * Every other failure may have taken effect: no answer (a network error, a
 * timeout, a cancelled request), an answer the client could not read, a 2xx of
 * the wrong shape (`UnusableAnswerError`), any 5xx, a 503 included, and any
 * other status that reaches the caller as a failure.
 */
export const REFUSES_WITH_4XX_ONLY: WriteOutcomeRule = (err) => {
  const status = responseStatus(err);
  return !(status !== null && status >= 400 && status <= 499);
};

/**
 * The shared rule, and the default for every helper here: the route answers its
 * 4xx and its 503 before it changes anything, so either means nothing changed.
 * A 503 counts only when it says why (`wroteDetail`): one from the gateway, or
 * from a proxy before it, promises nothing about a request that may have been
 * passed on.
 */
export const REFUSES_WITH_4XX_OR_503: WriteOutcomeRule = (err) =>
  REFUSES_WITH_4XX_ONLY(err) && !(responseStatus(err) === 503 && wroteDetail(err));

/**
 * The rule of a route that writes `{code, message}` as the detail of every refusal of its
 * own, a 502 included, and only when it changed nothing: the plans of devices of
 * ai-orchestrator (AI-PLAN-6, AI-PLAN-8, AI-PLAN-11). A 502 with no such detail is the
 * gateway's, and promises nothing.
 */
export const REFUSES_WITH_A_CODE: WriteOutcomeRule = (err) =>
  REFUSES_WITH_4XX_OR_503(err) && !hasFields(responseDetail(err), { code: isString, message: isString });

/**
 * The error of a 2xx answer its caller cannot use: the write was taken, and what
 * it did is not known. It carries nothing from the answer.
 */
export class UnusableAnswerError extends Error {
  constructor() {
    super("The answer did not hold what this request answers");
    this.name = "UnusableAnswerError";
  }
}

/** `answer` where `isUsable` accepts it; any other is an `UnusableAnswerError`. */
export function usableAnswer<T>(answer: T, isUsable: (answer: unknown) => boolean): T {
  if (!isUsable(answer)) throw new UnusableAnswerError();
  return answer;
}

/**
 * The text of a write that got no usable answer: `may` says what it may have
 * done ("the grant may have been created"), `check` where that shows.
 */
export function answerLostText(may: string, check = "the list"): string {
  return `No usable answer came back, so ${may}. Check ${check} before trying again.`;
}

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
 * The text for a failed write. A refusal
 * (`rule` says nothing changed) shows the service's text (`refusal`, see
 * `RefusalText`); any other failure (no answer, an unreadable one, a 500, a
 * gateway 502 or 504, and a 503 where `rule` is `REFUSES_WITH_4XX_ONLY`) may
 * have taken effect, and `lostText` says so. The notification bell shows it
 * inline (INTEG-UI-10); `toastWriteFailure` shows it in a toast.
 */
export function writeFailureText(
  err: unknown,
  lostText: string,
  refusal: RefusalText,
  rule: WriteOutcomeRule = REFUSES_WITH_4XX_OR_503,
): string {
  return rule(err) ? lostText : refusalText(err, refusal);
}

/**
 * A failed write on a page: a create, an add, a save, a removal, a restore. A
 * refusal shows
 * `writeFailureText`'s refusal text in a toast; a failure that may have
 * taken effect shows `lostText` in a toast that stays until dismissed. The
 * caller's hook reads the list again whatever the outcome, and does not make
 * the failure wait for that read, so the message comes first and the list
 * then shows what is stored. `refusalOptions` go to the refusal's toast, for a
 * refusal that holds operator text (`BREAK_ANYWHERE_CLASS`). `lostToastId` names
 * the toast that stays, for a caller that takes it down itself.
 */
export function toastWriteFailure(
  err: unknown,
  lostText: string,
  refusal: RefusalText,
  rule: WriteOutcomeRule = REFUSES_WITH_4XX_OR_503,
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
