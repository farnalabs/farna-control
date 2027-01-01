import { beforeEach, describe, expect, it, vi } from 'vitest'

const { mockGet, mockPost } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
}))

vi.mock('../lib/api/client', () => ({
  api: { GET: mockGet, POST: mockPost },
}))

import { createBlankPipeline } from '../lib/api/pipelines'

const blankDefaults = {
  visibility: 'org',
  max_concurrent_runs: 10,
  queue_priority: 5,
  lock_wait_timeout_seconds: 30,
  node_timeout_seconds: 300,
  default_autonomy_level: 'manual_approval',
  max_duration_seconds: 3600,
  stale_run_timeout_minutes: 30,
  lost_run_policy: 'fail',
  lost_run_requeue_limit: 1,
}

function defaultWorkspacesResponse() {
  return {
    data: {
      items: [
        {
          id: 'ws-default',
          organisation_id: 'org-1',
          name: 'Default',
          description: 'Default workspace',
          owner_team_id: null,
          visibility: 'org',
          created_by: null,
          created_at: '2026-01-01T00:00:00Z',
          updated_at: '2026-01-01T00:00:00Z',
        },
      ],
      total: 1,
      page: 1,
      page_size: 100,
    },
    error: undefined,
    response: new Response(null, { status: 200 }),
  }
}

describe('createBlankPipeline', () => {
  beforeEach(() => {
    mockGet.mockReset()
    mockPost.mockReset()
    mockGet.mockResolvedValue(defaultWorkspacesResponse())
    mockPost.mockResolvedValue({ data: { id: 'p1' }, error: undefined, response: new Response(null, { status: 201 }) })
  })

  it('sends the exact blank-pipeline body with the list view folder', async () => {
    await createBlankPipeline('Untitled pipeline', { folderId: 'f1' })

    expect(mockGet).toHaveBeenCalledWith('/api/v1/workspaces', {
      params: { query: { page: 1, page_size: 100 } },
    })
    expect(mockPost).toHaveBeenCalledTimes(1)
    expect(mockPost).toHaveBeenCalledWith('/api/v1/pipelines', {
      body: {
        name: 'Untitled pipeline',
        description: null,
        workspace_id: 'ws-default',
        folder_id: 'f1',
        ...blankDefaults,
      },
    })
  })

  it('omits folder_id for the onboarding shape and sends the passed description', async () => {
    await createBlankPipeline('Onboarded pipeline', { description: 'From onboarding' })

    expect(mockPost).toHaveBeenCalledWith('/api/v1/pipelines', {
      body: {
        name: 'Onboarded pipeline',
        description: 'From onboarding',
        workspace_id: 'ws-default',
        ...blankDefaults,
      },
    })
    const [, options] = mockPost.mock.calls[0]
    expect(options.body).not.toHaveProperty('folder_id')
  })

  it('includes folder_id: null when the caller explicitly supplies a null folder', async () => {
    await createBlankPipeline('Unfiled pipeline', { description: null, folderId: null })

    expect(mockPost).toHaveBeenCalledWith('/api/v1/pipelines', {
      body: {
        name: 'Unfiled pipeline',
        description: null,
        workspace_id: 'ws-default',
        folder_id: null,
        ...blankDefaults,
      },
    })
    const [, options] = mockPost.mock.calls[0]
    expect(options.body).toHaveProperty('folder_id', null)
  })

  it('omits folder_id when called without options', async () => {
    await createBlankPipeline('Bare pipeline')
    await createBlankPipeline('Null description', { description: null })

    expect(mockPost).toHaveBeenNthCalledWith(1, '/api/v1/pipelines', {
      body: {
        name: 'Bare pipeline',
        description: null,
        workspace_id: 'ws-default',
        ...blankDefaults,
      },
    })
    expect(mockPost).toHaveBeenNthCalledWith(2, '/api/v1/pipelines', {
      body: {
        name: 'Null description',
        description: null,
        workspace_id: 'ws-default',
        ...blankDefaults,
      },
    })
    const [, firstOptions] = mockPost.mock.calls[0]
    const [, secondOptions] = mockPost.mock.calls[1]
    expect(firstOptions.body).not.toHaveProperty('folder_id')
    expect(secondOptions.body).not.toHaveProperty('folder_id')
  })

  it('sends the Idempotency-Key header when an idempotency key is supplied', async () => {
    await createBlankPipeline('Untitled pipeline', { idempotencyKey: 'key-1' })

    expect(mockPost).toHaveBeenCalledTimes(1)
    expect(mockPost).toHaveBeenCalledWith('/api/v1/pipelines', {
      body: {
        name: 'Untitled pipeline',
        description: null,
        workspace_id: 'ws-default',
        ...blankDefaults,
      },
      params: { header: { 'Idempotency-Key': 'key-1' } },
    })
  })

  it('omits the params option when no idempotency key is supplied', async () => {
    await createBlankPipeline('Untitled pipeline', { folderId: 'f1' })

    const [, options] = mockPost.mock.calls[0]
    expect(options).not.toHaveProperty('params')
  })

  it('sends an explicit workspace_id without resolving the default workspace', async () => {
    await createBlankPipeline('Explicit workspace', { workspaceId: 'ws-explicit' })

    expect(mockGet).not.toHaveBeenCalled()
    expect(mockPost).toHaveBeenCalledWith('/api/v1/pipelines', {
      body: {
        name: 'Explicit workspace',
        description: null,
        workspace_id: 'ws-explicit',
        ...blankDefaults,
      },
    })
  })

  it('rejects without posting when the default workspace cannot be resolved', async () => {
    mockGet.mockResolvedValueOnce({
      data: undefined,
      error: { detail: 'boom' },
      response: new Response(null, { status: 500 }),
    })

    await expect(createBlankPipeline('No workspace')).rejects.toThrow(
      'Could not load workspaces to resolve the default workspace',
    )
    expect(mockPost).not.toHaveBeenCalled()
  })

  it('returns the api.POST result unchanged', async () => {
    const result = { data: { id: 'p1' }, error: undefined, response: new Response(null, { status: 201 }) }
    mockPost.mockResolvedValueOnce(result)

    const returned = await createBlankPipeline('Returned pipeline')

    expect(returned).toBe(result)
  })
})
