import { useCallback, useState } from "react";
import { useQueryClient, type QueryKey } from "@tanstack/react-query";

/**
 * A request whose answer carries a value the server returns exactly once (the
 * raw API token at creation, a webhook's signing key at registration), then a
 * refetch of the list it changed. Deliberately NOT a `useMutation`: TanStack
 * Query keeps a mutation's result in its mutation cache (`state.data`) until
 * the mutation is garbage collected, minutes after the dialog closed, and the
 * result here holds the secret. This hook hands the answer straight back to
 * its caller and keeps nothing; the refetch reads the list route, which never
 * carries the secret. `isPending` is true while a request is out.
 *
 * `send` and `listKey` must be stable (a module function and a module
 * constant), as `useCreateApiToken` and `useRegisterWebhook` pass them.
 */
export function useOneTimeSecretRequest<TBody, TAnswer>(
  send: (body: TBody) => Promise<TAnswer>,
  listKey: QueryKey,
) {
  const queryClient = useQueryClient();
  const [isPending, setIsPending] = useState(false);
  const request = useCallback(
    async (body: TBody): Promise<TAnswer> => {
      setIsPending(true);
      try {
        const answer = await send(body);
        void queryClient.invalidateQueries({ queryKey: listKey });
        return answer;
      } finally {
        setIsPending(false);
      }
    },
    [queryClient, send, listKey],
  );
  return { request, isPending };
}
