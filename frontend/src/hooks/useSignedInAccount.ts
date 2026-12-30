import { useEffect } from "react";
import { useCurrentUser } from "@/api/auth";
import { isPlainObject, loadState } from "@/lib/loadState";
import { useAuthStore } from "@/stores/authStore";
import type { User } from "@/types/auth.types";

/** `loadState`'s predicate for the answer of `GET /auth/me`: it names the account and its role. */
export const isAccount = (user: User) =>
  isPlainObject(user) && typeof user.id === "string" && typeof user.role === "string";

/**
 * The signed-in account as `GET /auth/me` reports it, kept in `authStore` for every
 * page that asks for the role. `user` is undefined until the account is read, also
 * after the read failed: `AccountNotice` then says so (IAM-UI-17).
 */
export function useSignedInAccount() {
  const query = useCurrentUser();
  const user = loadState(query, undefined, isAccount) === "loaded" ? query.data : undefined;
  useEffect(() => {
    useAuthStore.getState().setUser(user ?? null);
  }, [user]);
  return { user, query };
}
