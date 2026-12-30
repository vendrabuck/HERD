import { ReadFailure, type FailableQuery } from "@/components/ui/ReadFailure";
import { isAccount } from "@/hooks/useSignedInAccount";
import type { User } from "@/types/auth.types";

/**
 * The ONE place that says the signed-in account could not be read (issue #2400),
 * under the header on every page: without it an admin has the interface of a
 * regular user and no word about it.
 */
export function AccountNotice({ query }: { query: FailableQuery<User> }) {
  return (
    <ReadFailure
      what="your account"
      query={query}
      isValid={isAccount}
      note="Your name and any administration pages and buttons stay hidden until it loads."
      className="shrink-0 rounded-none border-x-0 border-t-0 py-2"
    />
  );
}
