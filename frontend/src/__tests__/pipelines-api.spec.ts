import { beforeEach, describe, expect, it, vi } from 'vitest'

const mockPost = vi.hoisted(() => vi.fn())
const mockGet = vi.hoisted(() => vi.fn())

vi.mock('../lib/api/client', () => ({
  api: { POST: mockPost, GET: mockGet },
}))

import { createBlankPipeline } from '../lib/api/pipelines'

const defaultWorkspaces = {
  data: {
    items: [
      { id: 'ws-other', name: 'Alpha', visibility: 'org' },
      { id: 'ws-default', name: 'Default', visibility: 'org' },
    ],
    total: 2,
    page: 1,
    page_size: 100,
  },
  error: undefined,
}

const blankDefaults = {
  workspace_id: 'ws-default',
  visibility: 'org',
  max_concurrent_runs: 10,
  lock_wait_timeout_seconds: 30,
  node_timeout_seconds: 300,
  default_autonomy_level: 'manual_approval',
  max_duration_seconds: 3600,
  stale_run_timeout_minutes: 30,
}

describe('createBlankPipeline', () => {
  beforeEach(() => {
    mockPost.mockReset()
    mockGet.mockReset()
    mockGet.mockResolvedValue(defaultWorkspaces)
    mockPost.mockResolvedValue({ data: { id: 'p1' }, error: undefined, response: new Response(null, { status: 201 }) })
  })

  it('sends the exact blank-pipeline body with the list view folder', async () => {
    await createBlankPipeline('Untitled pipeline', { folderId: 'f1' })

    expect(mockGet).toHaveBeenCalledWith('/api/v1/workspaces', {
      params: { query: { page_size: 100 } },
    })
    expect(mockPost).toHaveBeenCalledTimes(1)
    expect(mockPost).toHaveBeenCalledWith('/api/v1/pipelines', {
      body: {
        name: 'Untitled pipeline',
        description: null,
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
        ...blankDefaults,
      },
    })
    expect(mockPost).toHaveBeenNthCalledWith(2, '/api/v1/pipelines', {
      body: {
        name: 'Null description',
        description: null,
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

  it('returns the api.POST result unchanged', async () => {
    const result = { data: { id: 'p1' }, error: undefined, response: new Response(null, { status: 201 }) }
    mockPost.mockResolvedValueOnce(result)

    const returned = await createBlankPipeline('Returned pipeline')

    expect(returned).toBe(result)
  })

  it('rejects without creating when the organisation has no Default workspace', async () => {
    mockGet.mockResolvedValueOnce({
      data: { items: [{ id: 'ws-alpha', name: 'Alpha', visibility: 'org' }], total: 1, page: 1, page_size: 100 },
      error: undefined,
    })

    await expect(createBlankPipeline('Untitled pipeline')).rejects.toThrow('Default workspace was not found')
    expect(mockPost).not.toHaveBeenCalled()
  })

  it('rejects without creating when the workspace lookup fails', async () => {
    mockGet.mockResolvedValueOnce({
      data: undefined,
      error: { type: 'urn:problem:modulo:internal_error', title: 'Internal Error', status: 500, detail: 'workspaces unavailable' },
    })

    await expect(createBlankPipeline('Untitled pipeline')).rejects.toThrow('workspaces unavailable')
    expect(mockPost).not.toHaveBeenCalled()
  })
})
