import { shortId } from './format'
import { formatDateLogTimestamp } from '../lib/formatDate'
import type { BadgeVariant } from '../components/ui/Badge.vue'

/**
 * `Badge` variant for an error group's peak severity level.
 *
 * Every branch is a semantic state, so all of them map onto a variant. The
 * non-critical/non-warning branch used to return `badge-context-blue`, which
 * `style.css` defines with the exact same background and text colour as
 * `badge-status-primary` (the `info` variant), so this is a pixel-identical
 * swap rather than a collapse of an identity colour into a status one.
 */
export function levelBadgeVariant(level: string): BadgeVariant {
  if (level === 'critical') return 'danger'
  if (level === 'warning') return 'warning'
  return 'info'
}

/**
 * `Badge` variant for an error group's triage status, or `undefined` when the
 * value is outside the four-value vocabulary the database CHECK constraint
 * enforces.
 *
 * `undefined` is deliberate: the old fallback returned the bare `badge` class
 * with no colour, and every `Badge` variant renders a colour token, so the
 * caller keeps its untinted chip for that defensive branch rather than gaining
 * a tint it never had.
 */
export function statusBadgeVariant(status: string): BadgeVariant | undefined {
  if (status === 'new') return 'danger'
  if (status === 'acknowledged') return 'warning'
  if (status === 'resolved') return 'success'
  if (status === 'archived') return 'neutral'
  return undefined
}

/** Short timestamp shared by the error list and detail surfaces. */
export function formatErrorDate(dateStr: string | null | undefined): string {
  return formatDateLogTimestamp(dateStr)
}

/** Stable string id for an error-group table row, tolerant of a malformed payload. */
export function errorGroupRowId(row: Record<string, unknown>): string {
  const id = row.id
  if (typeof id === 'string') return id
  if (typeof id === 'number') return String(id)
  return ''
}

/** Assignee column: shortened user id, or an em dash when unassigned. */
export function formatErrorAssignee(row: Record<string, unknown>): string {
  const assignedTo = row.assigned_to
  return typeof assignedTo === 'string' && assignedTo ? shortId(assignedTo) : '—'
}
