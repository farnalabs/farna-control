import type { FetchRunsParams } from '../lib/api/runs'

/**
 * FAR-3683: the runs-list filter + view preference model.
 *
 * Kept in one pure module so the URL/localStorage precedence, the time-window
 * cutoff and the request-parameter mapping can be unit-tested without mounting
 * the view. The view is the only caller; this module must not import Vue.
 */

export const RUNS_FILTER_STORAGE_KEY = 'runs-list-filters'

export type RunsTimeFilter = '' | '1h' | '24h' | '7d' | '30d'

export const RUNS_TIME_FILTER_HOURS: Readonly<Record<Exclude<RunsTimeFilter, ''>, number>> = {
  '1h': 1,
  '24h': 24,
  '7d': 24 * 7,
  '30d': 24 * 30,
}

export const RUNS_TIME_FILTER_VALUES: ReadonlyArray<Exclude<RunsTimeFilter, ''>> = [
  '1h',
  '24h',
  '7d',
  '30d',
]

export type RunsGroupBy = 'pipeline' | 'status' | 'none'

export const RUNS_GROUP_BY_VALUES: ReadonlyArray<RunsGroupBy> = ['pipeline', 'status', 'none']

export interface RunsFilterState {
  status: string
  triggerType: string
  search: string
  pipelineId: string
  time: RunsTimeFilter
  groupBy: RunsGroupBy
}

export const DEFAULT_RUNS_FILTERS: RunsFilterState = {
  status: '',
  triggerType: '',
  search: '',
  pipelineId: '',
  time: '',
  groupBy: 'pipeline',
}

/** Query-param names the runs list owns and rewrites on every sync. */
export const RUNS_LIST_QUERY_KEYS = [
  'cursor',
  'status',
  'trigger_type',
  'search',
  'pipeline_id',
  'time',
  'group_by',
] as const

/** Query-param names that select the filter set (cursor is pagination only). */
const FILTER_PARAM_KEYS = ['status', 'trigger_type', 'search', 'pipeline_id', 'time', 'group_by'] as const

type StorageLike = Pick<Storage, 'getItem' | 'setItem'>

/** First string value of a router query param, else the empty string. */
export function queryString(raw: unknown): string {
  if (typeof raw === 'string') return raw
  if (Array.isArray(raw) && typeof raw[0] === 'string') return raw[0]
  return ''
}

export function normalizeTimeFilter(raw: unknown): RunsTimeFilter {
  const value = queryString(raw)
  return (RUNS_TIME_FILTER_VALUES as readonly string[]).includes(value) ? (value as RunsTimeFilter) : ''
}

export function normalizeGroupBy(raw: unknown): RunsGroupBy {
  const value = queryString(raw)
  return (RUNS_GROUP_BY_VALUES as readonly string[]).includes(value) ? (value as RunsGroupBy) : 'pipeline'
}

function storageKey(field: string): string {
  return `${RUNS_FILTER_STORAGE_KEY}.${field}`
}

export function loadPersistedRunsFilters(storage: StorageLike): RunsFilterState {
  return {
    status: storage.getItem(storageKey('status')) ?? '',
    triggerType: storage.getItem(storageKey('trigger_type')) ?? '',
    search: storage.getItem(storageKey('search')) ?? '',
    pipelineId: storage.getItem(storageKey('pipeline_id')) ?? '',
    time: normalizeTimeFilter(storage.getItem(storageKey('time'))),
    groupBy: normalizeGroupBy(storage.getItem(storageKey('group_by'))),
  }
}

export function persistRunsFilters(storage: StorageLike, state: RunsFilterState): void {
  storage.setItem(storageKey('status'), state.status)
  storage.setItem(storageKey('trigger_type'), state.triggerType)
  storage.setItem(storageKey('search'), state.search)
  storage.setItem(storageKey('pipeline_id'), state.pipelineId)
  storage.setItem(storageKey('time'), state.time)
  storage.setItem(storageKey('group_by'), state.groupBy)
}

/**
 * Resolve the effective filter state on mount.
 *
 * A URL carrying ANY recognised filter param is authoritative for the whole
 * filter set (missing params are empty), so a shared or bookmarked link
 * reproduces exactly what the sender saw and never inherits the recipient's
 * saved filters. A URL with no filter params restores the caller's last-used
 * filter set from storage.
 */
export function parseRunsFilters(query: Record<string, unknown>, storage: StorageLike): RunsFilterState {
  const urlOwnsFilters = FILTER_PARAM_KEYS.some((key) => key in query)
  if (!urlOwnsFilters) return loadPersistedRunsFilters(storage)
  return {
    status: queryString(query.status),
    triggerType: queryString(query.trigger_type),
    search: queryString(query.search),
    pipelineId: queryString(query.pipeline_id),
    time: normalizeTimeFilter(query.time),
    groupBy: normalizeGroupBy(query.group_by),
  }
}

/** True when any filter narrows the list (group-by is a view option, not a filter). */
export function hasActiveRunsFilters(state: RunsFilterState): boolean {
  return Boolean(
    state.status || state.triggerType || state.search || state.pipelineId || state.time,
  )
}

/** ISO lower bound for the selected time window, or null for all time. */
export function timeFilterCutoffIso(time: RunsTimeFilter, nowMs: number = Date.now()): string | null {
  if (!time) return null
  const hours = RUNS_TIME_FILTER_HOURS[time]
  return new Date(nowMs - hours * 60 * 60 * 1000).toISOString() // nosemgrep: new-date-without-guard
}

/** The URL query object for the current filter state + cursor. */
export function buildRunsQuery(state: RunsFilterState, cursor: string | null): Record<string, string> {
  const query: Record<string, string> = {}
  if (cursor) query.cursor = cursor
  if (state.status) query.status = state.status
  if (state.triggerType) query.trigger_type = state.triggerType
  if (state.search) query.search = state.search
  if (state.pipelineId) query.pipeline_id = state.pipelineId
  if (state.time) query.time = state.time
  if (state.groupBy !== 'pipeline') query.group_by = state.groupBy
  return query
}

/** Translate the filter state into the /api/v1/runs request params. */
export function buildRunsParams(
  state: RunsFilterState,
  options: { pageSize: number; cursor?: string | null; nowMs?: number },
): FetchRunsParams {
  const params: FetchRunsParams = { page_size: options.pageSize }
  if (options.cursor) params.cursor = options.cursor
  if (state.status) params.status = state.status
  if (state.triggerType) params.trigger_type = state.triggerType
  if (state.search) params.search = state.search
  if (state.pipelineId) params.pipeline_id = state.pipelineId
  const cutoff = timeFilterCutoffIso(state.time, options.nowMs ?? Date.now())
  if (cutoff) params.created_after = cutoff
  return params
}
