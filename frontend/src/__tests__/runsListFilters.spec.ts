import { describe, it, expect, beforeEach } from 'vitest'
import {
  DEFAULT_RUNS_FILTERS,
  RUNS_FILTER_STORAGE_KEY,
  buildRunsParams,
  buildRunsQuery,
  hasActiveRunsFilters,
  loadPersistedRunsFilters,
  normalizeGroupBy,
  normalizeTimeFilter,
  parseRunsFilters,
  persistRunsFilters,
  timeFilterCutoffIso,
  type RunsFilterState,
} from '../utils/runsListFilters'

const NOW = Date.parse('2026-01-02T12:00:00.000Z')

function state(overrides: Partial<RunsFilterState> = {}): RunsFilterState {
  return { ...DEFAULT_RUNS_FILTERS, ...overrides }
}

beforeEach(() => {
  localStorage.clear()
})

describe('runs-list time and grouping normalisation', () => {
  it('accepts only the supported time windows', () => {
    expect(normalizeTimeFilter('1h')).toBe('1h')
    expect(normalizeTimeFilter('24h')).toBe('24h')
    expect(normalizeTimeFilter('7d')).toBe('7d')
    expect(normalizeTimeFilter('30d')).toBe('30d')
    expect(normalizeTimeFilter('90d')).toBe('')
    expect(normalizeTimeFilter('')).toBe('')
    expect(normalizeTimeFilter(['24h'])).toBe('24h')
    expect(normalizeTimeFilter(undefined)).toBe('')
  })

  it('defaults grouping to pipeline for unknown values', () => {
    expect(normalizeGroupBy('status')).toBe('status')
    expect(normalizeGroupBy('none')).toBe('none')
    expect(normalizeGroupBy('pipeline')).toBe('pipeline')
    expect(normalizeGroupBy('something-else')).toBe('pipeline')
    expect(normalizeGroupBy(undefined)).toBe('pipeline')
  })
})

describe('runs-list URL and localStorage precedence', () => {
  it('treats a URL carrying any filter param as the complete shared filter set', () => {
    localStorage.setItem(`${RUNS_FILTER_STORAGE_KEY}.status`, 'failed')
    localStorage.setItem(`${RUNS_FILTER_STORAGE_KEY}.pipeline_id`, 'saved-pipeline')

    const parsed = parseRunsFilters(
      { status: 'running', time: '24h', group_by: 'status' },
      localStorage,
    )

    expect(parsed).toEqual({
      status: 'running',
      triggerType: '',
      search: '',
      pipelineId: '',
      time: '24h',
      groupBy: 'status',
    })
  })

  it('restores the last-used filter set from storage on a bare URL', () => {
    persistRunsFilters(localStorage, state({
      status: 'failed',
      triggerType: 'cron',
      search: 'nightly',
      pipelineId: 'p1',
      time: '7d',
      groupBy: 'status',
    }))

    expect(parseRunsFilters({}, localStorage)).toEqual({
      status: 'failed',
      triggerType: 'cron',
      search: 'nightly',
      pipelineId: 'p1',
      time: '7d',
      groupBy: 'status',
    })
  })

  it('ignores pagination-only query params when deciding URL ownership', () => {
    localStorage.setItem(`${RUNS_FILTER_STORAGE_KEY}.status`, 'failed')

    const parsed = parseRunsFilters({ cursor: 'abc' }, localStorage)

    expect(parsed.status).toBe('failed')
  })

  it('round-trips the persisted filter set', () => {
    const original = state({ status: 'running', pipelineId: 'p2', time: '30d', groupBy: 'none' })
    persistRunsFilters(localStorage, original)

    expect(loadPersistedRunsFilters(localStorage)).toEqual(original)
  })
})

describe('runs-list filter activity and time windows', () => {
  it('counts every narrowing filter as active and excludes grouping', () => {
    expect(hasActiveRunsFilters(state())).toBe(false)
    expect(hasActiveRunsFilters(state({ groupBy: 'status' }))).toBe(false)
    expect(hasActiveRunsFilters(state({ status: 'running' }))).toBe(true)
    expect(hasActiveRunsFilters(state({ triggerType: 'cron' }))).toBe(true)
    expect(hasActiveRunsFilters(state({ search: 'nightly' }))).toBe(true)
    expect(hasActiveRunsFilters(state({ pipelineId: 'p1' }))).toBe(true)
    expect(hasActiveRunsFilters(state({ time: '1h' }))).toBe(true)
  })

  it('maps each time window to its cutoff', () => {
    expect(timeFilterCutoffIso('', NOW)).toBeNull()
    expect(timeFilterCutoffIso('1h', NOW)).toBe('2026-01-02T11:00:00.000Z')
    expect(timeFilterCutoffIso('24h', NOW)).toBe('2026-01-01T12:00:00.000Z')
    expect(timeFilterCutoffIso('7d', NOW)).toBe('2025-12-26T12:00:00.000Z')
    expect(timeFilterCutoffIso('30d', NOW)).toBe('2025-12-03T12:00:00.000Z')
  })
})

describe('runs-list query and request builders', () => {
  it('omits default grouping and empty fields from the URL query', () => {
    expect(buildRunsQuery(state(), null)).toEqual({})
  })

  it('maps the full filter set and cursor into the URL query', () => {
    const query = buildRunsQuery(
      state({
        status: 'running',
        triggerType: 'webhook',
        search: 'deploy',
        pipelineId: 'p1',
        time: '24h',
        groupBy: 'status',
      }),
      'next-cursor',
    )

    expect(query).toEqual({
      cursor: 'next-cursor',
      status: 'running',
      trigger_type: 'webhook',
      search: 'deploy',
      pipeline_id: 'p1',
      time: '24h',
      group_by: 'status',
    })
  })

  it('maps the filter set and time window into request params', () => {
    const params = buildRunsParams(
      state({
        status: 'failed',
        triggerType: 'cron',
        search: 'nightly',
        pipelineId: 'p1',
        time: '7d',
        groupBy: 'none',
      }),
      { pageSize: 20, cursor: 'cur', nowMs: NOW },
    )

    expect(params).toEqual({
      page_size: 20,
      cursor: 'cur',
      status: 'failed',
      trigger_type: 'cron',
      search: 'nightly',
      pipeline_id: 'p1',
      created_after: '2025-12-26T12:00:00.000Z',
    })
  })

  it('sends no created_after for the all-time window', () => {
    const params = buildRunsParams(state(), { pageSize: 20, nowMs: NOW })

    expect(params.created_after).toBeUndefined()
    expect(params).toEqual({ page_size: 20 })
  })
})
