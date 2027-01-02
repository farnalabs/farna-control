import { beforeEach, describe, expect, it, vi } from 'vitest'

const mockGet = vi.hoisted(() => vi.fn())

vi.mock('../lib/api/client', () => ({
  api: { GET: mockGet },
}))

import { blockingPipelineCount, resolveDefaultWorkspaceId } from '../lib/api/workspaces'

function workspace(id: string, name: string) {
  return {
    id,
    organisation_id: 'org-1',
    name,
    description: null,
    owner_team_id: null,
    visibility: 'org',
    created_by: null,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  }
}

function listResponse(
  items: ReturnType<typeof workspace>[],
  { total = items.length, page = 1 }: { total?: number; page?: number } = {},
) {
  return {
    data: { items, total, page, page_size: 100 },
    error: undefined,
    response: new Response(null, { status: 200 }),
  }
}

describe('resolveDefaultWorkspaceId', () => {
  beforeEach(() => {
    mockGet.mockReset()
  })

  it('picks the workspace named Default case-insensitively among several', async () => {
    mockGet.mockResolvedValueOnce(
      listResponse([workspace('ws-a', 'Alpha'), workspace('ws-d', 'default'), workspace('ws-z', 'Zeta')]),
    )

    await expect(resolveDefaultWorkspaceId()).resolves.toBe('ws-d')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/workspaces', {
      params: { query: { page: 1, page_size: 100 } },
    })
  })

  it('pages through all workspaces until total is reached', async () => {
    mockGet
      .mockResolvedValueOnce(listResponse([workspace('ws-a', 'Alpha'), workspace('ws-b', 'Beta')], { total: 3 }))
      .mockResolvedValueOnce(listResponse([workspace('ws-d', 'Default')], { total: 3, page: 2 }))

    await expect(resolveDefaultWorkspaceId()).resolves.toBe('ws-d')
    expect(mockGet).toHaveBeenCalledTimes(2)
    expect(mockGet).toHaveBeenNthCalledWith(2, '/api/v1/workspaces', {
      params: { query: { page: 2, page_size: 100 } },
    })
  })

  it('stops paging when a page returns no items even if total claims more', async () => {
    mockGet
      .mockResolvedValueOnce(listResponse([workspace('ws-only', 'Production')], { total: 5 }))
      .mockResolvedValueOnce(listResponse([], { total: 5, page: 2 }))

    await expect(resolveDefaultWorkspaceId()).resolves.toBe('ws-only')
    expect(mockGet).toHaveBeenCalledTimes(2)
  })

  it('returns the only workspace when the organisation has exactly one', async () => {
    mockGet.mockResolvedValueOnce(listResponse([workspace('ws-only', 'Production')]))

    await expect(resolveDefaultWorkspaceId()).resolves.toBe('ws-only')
  })

  it('rejects with a translated error when the workspaces request returns no data', async () => {
    mockGet.mockResolvedValueOnce({
      data: undefined,
      error: { detail: 'boom' },
      response: new Response(null, { status: 500 }),
    })

    await expect(resolveDefaultWorkspaceId()).rejects.toMatchObject({
      name: 'DefaultWorkspaceResolutionError',
      code: 'workspaces_load_failed',
      message: 'Could not load workspaces to resolve the default workspace',
    })
  })

  it('rejects when the organisation has no workspace', async () => {
    mockGet.mockResolvedValueOnce(listResponse([]))

    await expect(resolveDefaultWorkspaceId()).rejects.toMatchObject({
      code: 'workspace_none_available',
      message: 'No workspace is available',
    })
  })

  it('rejects when multiple workspaces exist and none is named Default', async () => {
    mockGet.mockResolvedValueOnce(listResponse([workspace('ws-a', 'Alpha'), workspace('ws-b', 'Beta')]))

    await expect(resolveDefaultWorkspaceId()).rejects.toMatchObject({
      code: 'workspace_ambiguous',
      message: 'Multiple workspaces exist and none is named Default; cannot choose one',
    })
  })

  it('rejects when more than one workspace is named Default', async () => {
    mockGet.mockResolvedValueOnce(listResponse([workspace('ws-1', 'Default'), workspace('ws-2', 'default')]))

    await expect(resolveDefaultWorkspaceId()).rejects.toMatchObject({
      code: 'workspace_multiple_defaults',
      message: 'Multiple workspaces are named Default; cannot choose one',
    })
  })
})

describe('blockingPipelineCount', () => {
  it('reads the count from the real problem detail body', () => {
    const problem = {
      type: 'urn:problem:conflict',
      title: 'Conflict',
      status: 409,
      detail: 'Workspace cannot be deleted while 2 pipeline(s) reference it',
      code: 'workspace_has_pipelines',
    }
    expect(blockingPipelineCount(problem, 9)).toBe(2)
  })

  it('ignores a phantom top-level pipeline_count field', () => {
    const problem = {
      detail: 'Workspace cannot be deleted while 3 pipeline(s) reference it',
      pipeline_count: 99,
    }
    expect(blockingPipelineCount(problem, 9)).toBe(3)
  })

  it('falls back to the supplied item count when the detail has no count', () => {
    expect(blockingPipelineCount({ detail: 'Workspace cannot be deleted' }, 4)).toBe(4)
    expect(blockingPipelineCount({}, 7)).toBe(7)
    expect(blockingPipelineCount('not an object', 5)).toBe(5)
  })

  it('returns null when neither the detail nor the fallback supplies a count', () => {
    expect(blockingPipelineCount({ detail: 'Workspace cannot be deleted' }, null)).toBeNull()
    expect(blockingPipelineCount(null, null)).toBeNull()
  })
})
