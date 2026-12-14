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

  it('sends a null folder and the onboarding description', async () => {
    await createBlankPipeline('Onboarded pipeline', { description: 'From onboarding' })

    expect(mockPost).toHaveBeenCalledWith('/api/v1/pipelines', {
      body: {
        name: 'Onboarded pipeline',
        description: 'From onboarding',
        folder_id: null,
        ...blankDefaults,
      },
    })
  })

  it('sends a null folder when called without options and a null description', async () => {
    await createBlankPipeline('Bare pipeline')
    await createBlankPipeline('Null description', { description: null })

    expect(mockPost).toHaveBeenNthCalledWith(1, '/api/v1/pipelines', {
      body: {
        name: 'Bare pipeline',
        description: null,
        folder_id: null,
        ...blankDefaults,
      },
    })
    expect(mockPost).toHaveBeenNthCalledWith(2, '/api/v1/pipelines', {
      body: {
        name: 'Null description',
        description: null,
        folder_id: null,
        ...blankDefaults,
      },
    })
  })

  it('returns the api.POST result unchanged', async () => {
    const result = { data: { id: 'p1' }, error: undefined, response: new Response(null, { status: 201 }) }
    mockPost.mockResolvedValueOnce(result)

    const returned = await createBlankPipeline('Returned pipeline')

    expect(returned).toBe(result)
  })
})
