import type { components } from '../../../lib/api/client'

export type OrgListItem = components['schemas']['ListOrgItem']
export type OrgMemberItem = components['schemas']['OrgMemberItem']
export type OrgMemberListResponse = components['schemas']['OrgMemberListResponse']

export const ORG_ROLES: readonly string[] = ['admin', 'operator', 'runner', 'viewer']

export function orgErrorMessage(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback
}
