import { beforeEach, describe, expect, it, vi } from 'vitest'

const mockGet = vi.hoisted(() => vi.fn())

vi.mock('../lib/api/client', () => ({
  api: { GET: mockGet },
}))

import { resolveDefaultWorkspaceId } from '../lib/api/workspaces'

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

function listResponse(items: ReturnType<typeof workspace>[]) {
  return {
    data: { items, total: items.length, page: 1, page_size: 100 },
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
      params: { query: { page_size: 100 } },
    })
  })

  it('returns the only workspace when the organisation has exactly one', async () => {
    mockGet.mockResolvedValueOnce(listResponse([workspace('ws-only', 'Production')]))

    await expect(resolveDefaultWorkspaceId()).resolves.toBe('ws-only')
  })

  it('rejects when the workspaces request returns no data', async () => {
    mockGet.mockResolvedValueOnce({
      data: undefined,
      error: { detail: 'boom' },
      response: new Response(null, { status: 500 }),
    })

    await expect(resolveDefaultWorkspaceId()).rejects.toThrow(
      'Could not load workspaces to resolve the default workspace',
    )
  })

  it('rejects when the organisation has no workspace', async () => {
    mockGet.mockResolvedValueOnce(listResponse([]))

    await expect(resolveDefaultWorkspaceId()).rejects.toThrow('No workspace is available')
  })

  it('rejects when multiple workspaces exist and none is named Default', async () => {
    mockGet.mockResolvedValueOnce(listResponse([workspace('ws-a', 'Alpha'), workspace('ws-b', 'Beta')]))

    await expect(resolveDefaultWorkspaceId()).rejects.toThrow(
      'Multiple workspaces exist and none is named Default; cannot choose one',
    )
  })

  it('rejects when more than one workspace is named Default', async () => {
    mockGet.mockResolvedValueOnce(listResponse([workspace('ws-1', 'Default'), workspace('ws-2', 'default')]))

    await expect(resolveDefaultWorkspaceId()).rejects.toThrow(
      'Multiple workspaces are named Default; cannot choose one',
    )
  })
})
