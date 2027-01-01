import { api } from './client'
import type { components } from './client'
import { throwOnError } from './formatError'

export type ErrorGroupSummary = components['schemas']['ErrorGroupSummary']
export type ErrorGroupDetail = components['schemas']['ErrorGroupDetail']
export type ErrorEventDetail = components['schemas']['ErrorEventDetail']
export type ErrorListResponse = components['schemas']['ErrorListResponse']
export type UnattributedErrorEvent = components['schemas']['UnattributedErrorEvent']
export type UnattributedErrorListResponse = components['schemas']['UnattributedErrorListResponse']
export type ErrorEventListResponse = components['schemas']['ErrorEventListResponse']
export type SchedulerStarvationItem = components['schemas']['SchedulerStarvationItem']
export type SchedulerStarvationResponse = components['schemas']['SchedulerStarvationResponse']

export interface FetchErrorGroupsParams {
  scope?: 'organisation' | 'unattributed'
  status?: string
  level?: string
  source?: string
  environment?: string
  search?: string
  limit?: number
  offset?: number
}

export async function fetchErrorGroups(params: FetchErrorGroupsParams = {}): Promise<ErrorListResponse> {
  return throwOnError(await api.GET('/api/v1/errors', {
    params: { query: params as unknown as Record<string, unknown> },
  })) as ErrorListResponse
}

export async function fetchErrorGroup(id: string): Promise<ErrorGroupDetail> {
  return throwOnError(await api.GET('/api/v1/errors/{error_id}', {
    params: { path: { error_id: id } },
  })) as ErrorGroupDetail
}

export async function updateErrorGroup(id: string, body: { status?: string; assigned_to?: string }): Promise<ErrorGroupDetail> {
  return throwOnError(await api.PATCH('/api/v1/errors/{error_id}', {
    params: { path: { error_id: id } },
    body: body as unknown as Record<string, unknown>,
  })) as ErrorGroupDetail
}

export async function fetchErrorGroupEvents(id: string, params: { limit?: number; offset?: number } = {}): Promise<ErrorEventListResponse> {
  return throwOnError(await api.GET('/api/v1/errors/{error_id}/events', {
    params: { path: { error_id: id }, query: params as unknown as Record<string, unknown> },
  })) as ErrorEventListResponse
}

// FAR-1547 instance-scope reads: the SYSTEM_ORG_ID sentinel partition, gated
// server-side by require_system_permission("errors.resolve_instance"). The
// client mirrors the gate by only calling these when the is_system_admin
// claim is present; a forged ?scope=instance without the claim resolves to
// the tenant helpers above and the backend refuses any instance read 403.
function throwErrorResult(result: { data?: unknown; error?: unknown; response?: Response }): unknown {
  if (result.error) {
    if (result.response?.status === 503) {
      const detail = typeof result.error === 'object' && result.error !== null && 'detail' in result.error
        ? (result.error as { detail?: unknown }).detail
        : undefined
      const message = typeof detail === 'string' ? detail : 'Service unavailable'
      const failure = new Error(message) as Error & { status: number; detail: string }
      failure.status = 503
      failure.detail = message
      throw failure
    }
    return throwOnError(result)
  }
  return result.data
}

/**
 * The system-admin error reads answer 503 both when the system database role is
 * not configured (a normal install state, named in the backend detail) and on a
 * transient database failure. Only the unconfigured-role case should render the
 * actionable "set FARNA_CONTROL_SYSTEM_DATABASE_URL" empty state; a transient
 * failure keeps the retryable error alert.
 */
export function isUnconfiguredSystemDatabaseError(error: unknown): boolean {
  if (typeof error !== 'object' || error === null) return false
  const candidate = error as { status?: unknown; detail?: unknown }
  return candidate.status === 503
    && typeof candidate.detail === 'string'
    && candidate.detail.includes('System database role is not configured')
}

export async function fetchInstanceErrorGroups(params: FetchErrorGroupsParams = {}): Promise<ErrorListResponse | UnattributedErrorListResponse> {
  return throwErrorResult(await api.GET('/api/v1/errors/instance', {
    params: { query: params as unknown as Record<string, unknown> },
  })) as ErrorListResponse | UnattributedErrorListResponse
}

export async function fetchInstanceErrorGroup(id: string, scope?: 'organisation' | 'unattributed'): Promise<ErrorGroupDetail | UnattributedErrorEvent> {
  if (scope === 'unattributed') {
    return throwErrorResult(await api.GET('/api/v1/errors/instance/{error_id}', {
      params: { path: { error_id: id }, query: { scope } },
    })) as ErrorGroupDetail | UnattributedErrorEvent
  }
  return throwErrorResult(await api.GET('/api/v1/errors/instance/{error_id}', {
    params: { path: { error_id: id } },
  })) as ErrorGroupDetail | UnattributedErrorEvent
}

export async function fetchInstanceErrorGroupEvents(id: string, params: { limit?: number; offset?: number } = {}): Promise<ErrorEventListResponse> {
  return throwOnError(await api.GET('/api/v1/errors/instance/{error_id}/events', {
    params: { path: { error_id: id }, query: params as unknown as Record<string, unknown> },
  })) as ErrorEventListResponse
}

export async function fetchSchedulerStarvation(): Promise<SchedulerStarvationResponse> {
  return throwOnError(await api.GET('/api/v1/errors/scheduler-starvation')) as SchedulerStarvationResponse
}
