import { useCallback, useState } from "react";
import { useQueryClient, type QueryKey } from "@tanstack/react-query";
import { responseStatus } from "@/lib/errors";

/**
 * The error `useOneTimeSecretRequest` throws for a 2xx answer its caller
 * cannot use (no one-time value, or a field the dialog renders of the wrong
 * type). It carries nothing from the answer.
 */
export class UnusableAnswerError extends Error {
  constructor() {
    super("The answer did not hold a usable one-time value");
    this.name = "UnusableAnswerError";
  }
}

/**
 * Whether a failed create request may still have created what it asked for,
 * so the page must not read the failure as "nothing was created". Both routes
 * that answer a one-time value (auth's `POST /tokens`, integration's
 * `POST /webhooks`) refuse with a 4xx before they write anything, and
 * integration's only 503 (the signing key could not be stored) also stores
 * nothing; a 503 from the gateway means the request was not passed on. The
 * secrets service's writes the Secrets page sends (`POST /secrets`,
 * `PUT /secrets/{id}`, `DELETE /secrets/{id}`, `POST /keys/rotate`) hold to the
 * same rule: each answers its 4xx (the name taken, a managed or referenced
 * secret, a rotation conflict) and its 503 (key material unavailable,
 * inventory unreachable) with nothing written (the name check and the
 * rotation conflict are a commit that failed and was rolled back; the rest
 * are raised before the commit), so a failure after a write is a 500 or one
 * from the gateway. Every
 * other failure leaves the outcome unknown: no answer at all (a network error,
 * a timeout, a cancelled request), an answer the client could not read, a 2xx
 * without a usable value (`UnusableAnswerError`), a 500 (both routes can fail
 * after their commit), a 502, 504, or any other 5xx from the gateway, and any
 * other status that reaches the caller as a failure (a 1xx or a 3xx, which
 * neither route answers, or a status outside 100 to 599).
 */
export function mayHaveBeenCreated(err: unknown): boolean {
  const status = responseStatus(err);
  if (status === null) return true;
  const refused = (status >= 400 && status <= 499) || status === 503;
  return !refused;
}

/**
 * A request whose answer carries a value the server returns exactly once (the
 * raw API token at creation, a webhook's signing key at registration), or
 * whose body carries a value the admin typed (a secret's value, created or
 * replaced on the Secrets page), then a refetch of the list it changed.
 * Deliberately NOT a `useMutation`: TanStack Query keeps a mutation's result
 * (`state.data`) and its variables (`state.variables`, the body) in its
 * mutation cache until the mutation is garbage collected, minutes after the
 * dialog closed, and either may hold the secret. This hook hands the answer
 * straight back to its caller and keeps neither; the refetch reads the list
 * route, which never carries the secret. `isPending` is true while a request
 * is out.
 *
 * The list is refetched whatever the outcome, a failure included, so a row
 * the server created behind a lost answer shows before the admin tries
 * again. An answer `isUsable` refuses is thrown as `UnusableAnswerError`,
 * never handed back, so the dialog never renders a body of the wrong shape.
 *
 * `send`, `listKey`, and `isUsable` must be stable (module functions and a
 * module constant), as `useCreateApiToken`, `useRegisterWebhook`, `useCreateSecret`, and
 * `useUpdateSecret` pass them.
 */
export function useOneTimeSecretRequest<TBody, TAnswer>(
  send: (body: TBody) => Promise<TAnswer>,
  listKey: QueryKey,
  isUsable: (answer: unknown) => boolean,
) {
  const queryClient = useQueryClient();
  const [isPending, setIsPending] = useState(false);
  const request = useCallback(
    async (body: TBody): Promise<TAnswer> => {
      setIsPending(true);
      try {
        const answer = await send(body);
        if (!isUsable(answer)) throw new UnusableAnswerError();
        return answer;
      } finally {
        void queryClient.invalidateQueries({ queryKey: listKey });
        setIsPending(false);
      }
    },
    [queryClient, send, listKey, isUsable],
  );
  return { request, isPending };
}
