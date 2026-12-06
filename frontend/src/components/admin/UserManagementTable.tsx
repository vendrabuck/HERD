import { useState } from "react";
import { usePaginatedUsers, useSetUserRole } from "@/api/admin";
import { Pagination } from "@/components/ui/Pagination";
import { EditProfileDialog } from "@/components/admin/EditProfileDialog";
import { displayName } from "@/lib/profileEdit";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { loadState, noItems } from "@/lib/loadState";
import { HELD_CONTROL_CLASS, useReadAfterAction } from "@/hooks/useReadAfterAction";
import type { User } from "@/types/auth.types";

interface UserManagementTableProps {
  currentUserId: string;
  showRoleControls?: boolean;
}

export function UserManagementTable({ currentUserId, showRoleControls = true }: UserManagementTableProps) {
  const [skip, setSkip] = useState(0);
  const limit = 50;
  const usersQuery = usePaginatedUsers(skip, limit);
  const { data } = usersQuery;
  const state = loadState(usersQuery, noItems);
  const setRole = useSetUserRole();
  // A role change reads the list again without waiting for that read (issue
  // #1799), so after one the role buttons are held until that read lands or
  // fails, also across leaving the page and coming back (useReadAfterAction):
  // a role is never sent from the old row.
  const listRead = useReadAfterAction(usersQuery, ["adminUsers"]);
  // The account whose Edit profile dialog is open (issue #1252), or null.
  const [editing, setEditing] = useState<User | null>(null);

  const users = data?.items ?? [];
  const total = data?.total ?? 0;

  if (state === "loading") {
    return <p className="text-sm text-gray-500 py-4">Loading users...</p>;
  }

  if (state === "error") {
    return (
      <LoadError
        what="users"
        error={usersQuery.error}
        onRetry={() => void usersQuery.refetch()}
        retrying={usersQuery.isFetching}
        className="m-4"
      />
    );
  }

  const notice = (
    <LoadErrorNotice what="users" query={usersQuery} isEmpty={noItems} className="m-4" />
  );

  if (state === "empty") {
    return (
      <>
        {notice}
        <p className="text-sm text-gray-500 py-4">No users found</p>
      </>
    );
  }

  return (
    <div className="overflow-x-auto">
      {notice}
      <table className="w-full min-w-[760px] text-sm text-left">
        <thead className="bg-gray-50 text-gray-600 uppercase text-xs">
          <tr>
            <th className="px-4 py-3">Name</th>
            <th className="px-4 py-3">Username</th>
            <th className="px-4 py-3">Email</th>
            <th className="px-4 py-3">Role</th>
            <th className="px-4 py-3">Created</th>
            <th className="px-4 py-3">Profile</th>
            {showRoleControls && <th className="px-4 py-3">Action</th>}
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {users.map((user) => {
            const isSuperadmin = user.role === "superadmin";
            const isSelf = user.id === currentUserId;
            const disabled = isSuperadmin || isSelf || setRole.isPending;

            return (
              <tr key={user.id} className="hover:bg-gray-50">
                <td className="px-4 py-3 font-medium text-gray-900">{displayName(user)}</td>
                <td className="px-4 py-3 text-gray-700">{user.username}</td>
                <td className="px-4 py-3 text-gray-600">{user.email}</td>
                <td className="px-4 py-3">
                  <span
                    className={`text-xs px-2 py-0.5 rounded font-medium ${
                      user.role === "superadmin"
                        ? "bg-purple-100 text-purple-800"
                        : user.role === "admin"
                        ? "bg-blue-100 text-blue-800"
                        : "bg-gray-100 text-gray-700"
                    }`}
                  >
                    {user.role}
                  </span>
                </td>
                <td className="px-4 py-3 text-gray-500">
                  {new Date(user.created_at).toLocaleDateString()}
                </td>
                <td className="px-4 py-3">
                  <button
                    type="button"
                    onClick={() => setEditing(user)}
                    aria-label={`Edit profile of ${user.username}`}
                    className="text-xs text-blue-600 hover:text-blue-800 transition-colors"
                  >
                    Edit profile
                  </button>
                </td>
                {showRoleControls && (
                  <td className="px-4 py-3">
                    {!isSuperadmin && !isSelf && (
                      <button
                        {...listRead.hold(() =>
                          setRole.mutate(
                            {
                              userId: user.id,
                              role: user.role === "admin" ? "user" : "admin",
                            },
                            { onSuccess: listRead.succeeded },
                          ),
                        )}
                        disabled={disabled}
                        className={`text-xs text-blue-600 hover:text-blue-800 disabled:opacity-50 ${HELD_CONTROL_CLASS}`}
                      >
                        {user.role === "admin" ? "Demote to user" : "Promote to admin"}
                      </button>
                    )}
                  </td>
                )}
              </tr>
            );
          })}
        </tbody>
      </table>
      <Pagination total={total} skip={skip} limit={limit} onPageChange={setSkip} />
      <EditProfileDialog user={editing} onClose={() => setEditing(null)} />
    </div>
  );
}
