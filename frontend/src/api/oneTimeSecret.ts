import { useCallback, useState } from "react";
import { useQueryClient, type QueryKey } from "@tanstack/react-query";
import { usableAnswer } from "@/lib/removalOutcome";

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
        return usableAnswer(await send(body), isUsable);
      } finally {
        void queryClient.invalidateQueries({ queryKey: listKey });
        setIsPending(false);
      }
    },
    [queryClient, send, listKey, isUsable],
  );
  return { request, isPending };
}
