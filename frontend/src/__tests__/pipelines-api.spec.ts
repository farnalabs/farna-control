import { beforeEach, describe, expect, it, vi } from 'vitest'

const mockPost = vi.hoisted(() => vi.fn())

vi.mock('../lib/api/client', () => ({
  api: { POST: mockPost },
}))

import { createBlankPipeline } from '../lib/api/pipelines'

const blankDefaults = {
  visibility: 'org',
  max_concurrent_runs: 10,
  lock_wait_timeout_seconds: 30,
  node_timeout_seconds: 300,
  default_autonomy_level: 'manual_approval',
  max_duration_seconds: 3600,
  stale_run_timeout_minutes: 30,
  lost_run_policy: 'fail',
  lost_run_requeue_limit: 1,
}

describe('createBlankPipeline', () => {
  beforeEach(() => {
    mockPost.mockReset()
    mockPost.mockResolvedValue({ data: { id: 'p1' }, error: undefined, response: new Response(null, { status: 201 }) })
  })

  it('sends the exact blank-pipeline body with the list view folder', async () => {
    await createBlankPipeline('Untitled pipeline', { folderId: 'f1' })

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
})
