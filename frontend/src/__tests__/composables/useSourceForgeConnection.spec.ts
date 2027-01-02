import { beforeEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'

const getMock = vi.hoisted(() => vi.fn())
const postMock = vi.hoisted(() => vi.fn())
const patchMock = vi.hoisted(() => vi.fn())
const deleteMock = vi.hoisted(() => vi.fn())

vi.mock('../../lib/api/workspaces', async importOriginal => {
  const actual = await importOriginal<typeof import('../../lib/api/workspaces')>()
  return {
    ...actual,
    resolveDefaultWorkspaceId: vi.fn(async () => 'ws-1'),
  }
})

vi.mock('@/lib/api/client', () => ({
  api: {
    GET: (...args: unknown[]) => getMock(...args),
    POST: (...args: unknown[]) => postMock(...args),
    PATCH: (...args: unknown[]) => patchMock(...args),
    DELETE: (...args: unknown[]) => deleteMock(...args),
  },
}))

import { DefaultWorkspaceResolutionError, resolveDefaultWorkspaceId } from '../../lib/api/workspaces'
import { useSourceForgeConnection } from '../../composables/useSourceForgeConnection'

function ok(data: unknown, status = 200) {
  return { data, error: undefined, response: { status } }
}

function fail(status: number, detail: string) {
  return { data: undefined, error: { detail }, response: { status } }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((res) => {
    resolve = res
  })
  return { promise, resolve }
}

function makeConnection() {
  return useSourceForgeConnection({
    goal: () => 'find_bug',
    initialSelection: () => null,
    connectorName: () => 'Onboarding GitHub',
  })
}

function mockFailedHealth() {
  getMock.mockImplementation(async (url: string) => {
    if (url.endsWith('/health')) return ok({ ok: false, detail: 'Invalid or expired GitHub token (HTTP 401)' })
    return ok(null)
  })
  postMock.mockResolvedValue(ok({ id: 'conn-new', name: 'Onboarding GitHub', connector_type_id: 'github' }, 201))
}

beforeEach(() => {
  getMock.mockReset()
  postMock.mockReset()
  patchMock.mockReset()
  deleteMock.mockReset()
  vi.mocked(resolveDefaultWorkspaceId).mockReset()
  vi.mocked(resolveDefaultWorkspaceId).mockResolvedValue('ws-1')
})

describe('useSourceForgeConnection', () => {
  it('classifies a default-workspace resolution failure without posting the connector', async () => {
    vi.mocked(resolveDefaultWorkspaceId).mockRejectedValueOnce(new DefaultWorkspaceResolutionError('workspace_none_available'))
    const connection = makeConnection()
    connection.token.value = 'tok'

    await connection.connectNew()

    expect(postMock).not.toHaveBeenCalled()
    expect(connection.connectError.value).toBe('workspace_resolution')
    expect(connection.connectSaving.value).toBe(false)
  })

  it('refuses to connect when the goal is unsupported by the provider capabilities', () => {
    const connection = useSourceForgeConnection({
      goal: () => 'review_pr',
      initialSelection: () => ({
        kind: 'forge',
        connectorId: 'conn-az',
        provider: 'azure_repos',
        connectorTypeId: 'azure_repos',
        repository: 'repo',
        owner: 'project',
        ref: 'main',
        pullRequestNumber: '1',
      }),
      connectorName: () => 'Onboarding Azure Repos',
    })
    connection.token.value = 'pat'

    expect(connection.goalSupported.value).toBe(false)
    expect(connection.canConnect.value).toBe(false)
  })

  it('blocks connector selection and retry while unverified cleanup delete is in flight', async () => {
    mockFailedHealth()
    const deletePending = deferred<unknown>()
    deleteMock.mockImplementation(() => deletePending.promise)
    const connection = makeConnection()
    connection.token.value = 'tok'

    const connecting = connection.connectNew()
    await vi.waitFor(() => expect(deleteMock).toHaveBeenCalledTimes(1))
    expect(connection.connectionCleanupPending.value).toBe(true)

    connection.chooseConnector('existing:conn-new')
    connection.chooseNewConnection()
    connection.retryConnection()
    const outcome = await connection.testConnector('conn-new')
    expect(outcome).toBe('cancelled')
    expect(getMock.mock.calls.filter(([url]) => String(url).endsWith('/health'))).toHaveLength(1)
    expect(connection.connectorChoice.value).toBe('existing:conn-new')

    deletePending.resolve(ok(undefined, 204))
    await connecting

    expect(connection.connectionCleanupPending.value).toBe(false)
    expect(connection.connectError.value).toBe('invalid_credentials')
  })

  it('falls back to provider_error when cleanup succeeds without a classified connection error', async () => {
    mockFailedHealth()
    const deletePending = deferred<unknown>()
    deleteMock.mockImplementation(() => deletePending.promise)
    const connection = makeConnection()
    connection.token.value = 'tok'

    const connecting = connection.connectNew()
    await vi.waitFor(() => expect(deleteMock).toHaveBeenCalledTimes(1))
    connection.connectionError.value = null
    deletePending.resolve(ok(undefined, 204))
    await connecting

    expect(connection.connectError.value).toBe('provider_error')
  })

  it('completes cleanup without touching the new provider state after a provider switch', async () => {
    mockFailedHealth()
    const deletePending = deferred<unknown>()
    deleteMock.mockImplementation(() => deletePending.promise)
    const connection = makeConnection()
    connection.token.value = 'tok'

    const connecting = connection.connectNew()
    await vi.waitFor(() => expect(deleteMock).toHaveBeenCalledTimes(1))
    connection.provider.value = 'gitlab'
    await nextTick()
    deletePending.resolve(ok(undefined, 204))
    await connecting

    expect(connection.connectionCleanupPending.value).toBe(false)
    expect(connection.connectError.value).toBeNull()
    expect(connection.connectors.value).toHaveLength(0)
  })

  it('does not delete a superseded POST that resolved with an error', async () => {
    const postPending = deferred<unknown>()
    postMock.mockImplementation(() => postPending.promise)
    const connection = makeConnection()
    connection.token.value = 'tok'

    const connecting = connection.connectNew()
    await vi.waitFor(() => expect(postMock).toHaveBeenCalledTimes(1))
    connection.provider.value = 'gitlab'
    await nextTick()
    postPending.resolve(fail(422, 'bad credentials'))
    await connecting

    expect(deleteMock).not.toHaveBeenCalled()
  })

  it('does not delete a superseded POST response without a connector id', async () => {
    const postPending = deferred<unknown>()
    postMock.mockImplementation(() => postPending.promise)
    const connection = makeConnection()
    connection.token.value = 'tok'

    const connecting = connection.connectNew()
    await vi.waitFor(() => expect(postMock).toHaveBeenCalledTimes(1))
    connection.provider.value = 'gitlab'
    await nextTick()
    postPending.resolve({ data: undefined, error: undefined, response: { status: 201 } })
    await connecting

    expect(deleteMock).not.toHaveBeenCalled()
  })

  it('does not delete an existing connector when a superseded PATCH succeeds', async () => {
    let healthCalls = 0
    getMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/health')) {
        healthCalls += 1
        return healthCalls === 1
          ? ok({ ok: false, detail: 'Invalid or expired GitHub token (HTTP 401)' })
          : ok({ ok: true, detail: 'octocat' })
      }
      return ok(null)
    })
    postMock.mockResolvedValue(ok({ id: 'conn-new', name: 'Onboarding GitHub', connector_type_id: 'github' }, 201))
    deleteMock.mockResolvedValue(fail(500, 'delete down'))
    const connection = makeConnection()
    connection.token.value = 'tok'
    await connection.connectNew()
    expect(deleteMock).toHaveBeenCalledTimes(1)

    const patchPending = deferred<unknown>()
    patchMock.mockImplementation(() => patchPending.promise)
    connection.token.value = 'tok-2'
    const retrying = connection.connectNew()
    await vi.waitFor(() => expect(patchMock).toHaveBeenCalledTimes(1))
    connection.provider.value = 'gitlab'
    await nextTick()
    patchPending.resolve(ok({ id: 'conn-new', name: 'Onboarding GitHub', connector_type_id: 'github' }))
    await retrying

    expect(deleteMock).toHaveBeenCalledTimes(1)
  })
})
