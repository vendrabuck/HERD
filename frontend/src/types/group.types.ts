export interface GroupMember {
  user_id: string;
  username: string;
  email: string;
  added_at: string;
}

export interface Group {
  id: string;
  name: string;
  description: string | null;
  created_by: string | null;
  created_at: string;
  updated_at: string;
  modified_by: string | null;
}

export interface GroupDetail extends Group {
  members: GroupMember[];
}

// POST /auth/groups/{id}/members/bulk and /members/bulk-remove.
export interface MemberBulkAddResult {
  added: number;
  skipped: number;
}

export interface MemberBulkRemoveResult {
  removed: number;
  not_found: number;
}

export interface GroupCreate {
  name: string;
  description?: string | null;
}

export interface GroupUpdate {
  name?: string;
  description?: string | null;
}
