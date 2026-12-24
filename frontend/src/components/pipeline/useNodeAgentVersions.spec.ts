import { describe, it, expect, vi, beforeEach } from 'vitest'
import { ref, nextTick } from 'vue'
import { flushPromises } from '@vue/test-utils'

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }))
vi.mock('../../lib/api/client', () => ({ api: { GET: getMock } }))

import { useNodeAgentVersions } from './useNodeAgentVersions'

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const VERSION = {
  id: 'v3',
  organisation_id: 'org-1',
  agent_id: 'agent-1',
  version_no: 3,
  status: 'published',
  kind: 'harness',
  source: 'authored',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
}

beforeEach(() => {
  getMock.mockReset()
})

describe('useNodeAgentVersions', () => {
  it('does not fetch while no agent is selected', async () => {
    const agentId = ref<string | null>(null)
    const state = useNodeAgentVersions(agentId)
    await flushPromises()

    expect(getMock).not.toHaveBeenCalled()
    expect(state.versions.value).toEqual([])
    expect(state.loading.value).toBe(false)
    expect(state.error.value).toBeNull()
  })

  it('loads versions for the selected agent and clears on blank ids', async () => {
    getMock.mockResolvedValue({ data: { items: [VERSION], total: 1, has_more: false }, error: undefined })
    const agentId = ref<string | null | undefined>('agent-1')
    const state = useNodeAgentVersions(agentId)
    await flushPromises()

    expect(getMock).toHaveBeenCalledTimes(1)
    expect(getMock.mock.calls[0][0]).toBe('/api/v1/agents/{agent_id}/versions')
    expect(getMock.mock.calls[0][1].params.path.agent_id).toBe('agent-1')
    expect(getMock.mock.calls[0][1].params.query).toEqual({ limit: 100, status: 'published' })
    expect(state.versions.value).toEqual([VERSION])
    expect(state.loading.value).toBe(false)

    agentId.value = '   '
    await flushPromises()
    expect(state.versions.value).toEqual([])
    expect(state.loading.value).toBe(false)
  })

  it('records a request error and supports retry through reload', async () => {
    getMock.mockResolvedValueOnce({ data: undefined, error: { detail: 'versions endpoint down' } })
    const agentId = ref<string | null>('agent-1')
    const state = useNodeAgentVersions(agentId)
    await flushPromises()

    expect(state.error.value).toContain('versions endpoint down')
    expect(state.loading.value).toBe(false)
    expect(state.versions.value).toEqual([])

    getMock.mockResolvedValueOnce({ data: { items: [VERSION], total: 1, has_more: false }, error: undefined })
    state.reload()
    await flushPromises()
    expect(state.error.value).toBeNull()
    expect(state.versions.value).toEqual([VERSION])
  })

  it('treats an errorless response with no data as an empty version list', async () => {
    getMock.mockResolvedValueOnce({ data: undefined, error: undefined })
    const agentId = ref<string | null>('agent-1')
    const state = useNodeAgentVersions(agentId)
    await flushPromises()

    expect(state.versions.value).toEqual([])
    expect(state.error.value).toBeNull()
    expect(state.loading.value).toBe(false)
  })

  it('records a thrown timeout as an error and clears stale responses', async () => {
    const first = deferred<{ data?: { items: unknown[] }; error?: unknown }>()
    const second = deferred<{ data?: { items: unknown[] }; error?: unknown }>()
    getMock.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
    const agentId = ref<string | null>('agent-1')
    const state = useNodeAgentVersions(agentId)
    await nextTick()

    agentId.value = 'agent-2'
    await nextTick()
    second.resolve({ data: { items: [VERSION] }, error: undefined })
    await flushPromises()
    expect(state.versions.value).toEqual([VERSION])
    expect(state.loading.value).toBe(false)

    first.resolve({ data: { items: [] }, error: undefined })
    await flushPromises()
    expect(state.versions.value).toEqual([VERSION])

    getMock.mockRejectedValueOnce(new Error('request timeout'))
    agentId.value = 'agent-3'
    await flushPromises()
    expect(state.error.value).toContain('request timeout')
    expect(state.loading.value).toBe(false)
  })

  it('ignores a stale thrown failure', async () => {
    const first = deferred<{ data?: { items: unknown[] }; error?: unknown }>()
    const second = deferred<{ data?: { items: unknown[] }; error?: unknown }>()
    getMock.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
    const agentId = ref<string | null>('agent-1')
    const state = useNodeAgentVersions(agentId)
    await nextTick()

    agentId.value = 'agent-2'
    await nextTick()
    second.resolve({ data: { items: [VERSION] }, error: undefined })
    await flushPromises()
    first.reject(new Error('late failure'))
    await flushPromises()

    expect(state.error.value).toBeNull()
    expect(state.versions.value).toEqual([VERSION])
    expect(state.loading.value).toBe(false)
  })
})
