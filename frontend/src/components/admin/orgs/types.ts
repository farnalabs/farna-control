export interface OrgListItem {
  id: string
  name: string
  slug: string
  plan_id: string | null
  status: string
  created_at: string
  member_count: number
}

export interface OrgMemberItem {
  account_id: string
  email: string | null
  display_name: string
  role: string
  is_active: boolean
}

export interface OrgMemberListResponse {
  items: OrgMemberItem[]
  total: number
  page: number
  page_size: number
}

/** The memberships an org admin can assign (mirrors the backend role CHECK). */
export const ORG_ROLES: readonly string[] = ['admin', 'operator', 'runner', 'viewer']

/** Extract a user-presentable message from a thrown API error, else the caller's fallback. */
export function orgErrorMessage(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback
}
