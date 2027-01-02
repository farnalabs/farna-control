import { describe, it, expect, vi, beforeEach } from 'vitest'
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { usePipelineEditorPipelineActions } from '../composables/usePipelineEditorPipelineActions'
import type { PipelineRecord } from '../views/pipelineEditorTypes'

const { getMock, postMock, patchMock, deleteMock, timeoutCalls } = vi.hoisted(() => ({
  getMock: vi.fn(),
  postMock: vi.fn(),
  patchMock: vi.fn(),
  deleteMock: vi.fn(),
  timeoutCalls: [] as Array<number | undefined>,
}))

vi.mock('../lib/api/client', () => ({
  api: { GET: getMock, POST: postMock, PATCH: patchMock, DELETE: deleteMock },
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({
    t: (key: string, params?: Record<string, unknown>) =>
      params ? `${key}:${JSON.stringify(params)}` : key,
  }),
}))

// Record the deadline each request is given and still run the real helper.
vi.mock('../lib/requestTimeout', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../lib/requestTimeout')>()
  return {
    ...actual,
    withTimeout: (
      factory: (signal: AbortSignal) => Promise<unknown>,
      ms?: number,
      signal?: AbortSignal,
    ) => {
      timeoutCalls.push(ms)
      return actual.withTimeout(factory, ms, signal)
    },
  }
})

const PIPELINE_ID = 'test-pipeline-id'
const TOGGLE_MS = 30000

function pipelineRecord(fields: Record<string, unknown> = {}): PipelineRecord {
  return { id: PIPELINE_ID, name: 'Test Pipeline', ...fields } as PipelineRecord
}

interface SetupOptions {
  canUpdatePipeline?: boolean
  canDeletePipeline?: boolean
  pipeline?: PipelineRecord | null
}

function setup(options: SetupOptions = {}) {
  const router = useRouter()
  const pushSpy = vi.mocked(router.push)
  const pipeline = ref<PipelineRecord | null | undefined>(
    options.pipeline === undefined ? pipelineRecord() : options.pipeline,
  )
  const pageError = ref<string | null>(null)
  const pipelineLoadError = ref<string | null>(null)
  const maxDurationInput = ref<number | undefined>(undefined)
  const circuitBreakerInput = ref<string | number>('')
  const maxAutonomyInput = ref<string | null>(null)
  const syncHitlReviewWindowFromPipeline = vi.fn()
  const syncQueueTimeoutFromPipeline = vi.fn()
  const syncLostRunPolicyFromPipeline = vi.fn()
  const syncOwnerTeamFromPipeline = vi.fn()
  const syncRetryPolicyFromPipeline = vi.fn()
  const renameName = ref('')
  const renameError = ref<string | null>(null)
  const showRenameDialog = ref(false)
  const renaming = ref(false)
  const canUpdatePipeline = computed(() => options.canUpdatePipeline ?? true)
  const canDeletePipeline = computed(() => options.canDeletePipeline ?? true)
  const deleteError = ref<string | null>(null)
  const saveGraphError = ref<string | null>(null)

  const actions = usePipelineEditorPipelineActions({
    pipelineId: PIPELINE_ID,
    pageError,
    pipelineLoadError,
    pipeline,
    maxDurationInput,
    circuitBreakerInput,
    maxAutonomyInput,
    syncHitlReviewWindowFromPipeline,
    syncQueueTimeoutFromPipeline,
    syncLostRunPolicyFromPipeline,
    syncOwnerTeamFromPipeline,
    syncRetryPolicyFromPipeline,
    renameName,
    renameError,
    showRenameDialog,
    renaming,
    canUpdatePipeline,
    canDeletePipeline,
    deleteError,
    saveGraphError,
    router,
  })

  return {
    actions,
    pushSpy,
    pipeline,
    pageError,
    pipelineLoadError,
    maxDurationInput,
    circuitBreakerInput,
    maxAutonomyInput,
    syncHitlReviewWindowFromPipeline,
    syncQueueTimeoutFromPipeline,
    syncLostRunPolicyFromPipeline,
    syncOwnerTeamFromPipeline,
    syncRetryPolicyFromPipeline,
    renameName,
    renameError,
    showRenameDialog,
    renaming,
    canUpdatePipeline,
    canDeletePipeline,
    deleteError,
    saveGraphError,
    timeoutCalls,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  timeoutCalls.length = 0
})

describe('usePipelineEditorPipelineActions — loadPipeline', () => {
  it('loads the record and populates the settings inputs and sync helpers', async () => {
    const loaded = pipelineRecord({
      name: 'Loaded Pipeline',
      max_duration_seconds: 120,
      circuit_breaker_threshold: 50,
      max_autonomy_level: 'auto',
    })
    getMock.mockResolvedValue({ data: loaded, error: undefined })
    const ctx = setup({ pipeline: pipelineRecord({ name: 'Stale Pipeline' }) })
    ctx.pageError.value = 'old page error'
    ctx.pipelineLoadError.value = 'old load error'

    await ctx.actions.loadPipeline()

    expect(getMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}', expect.objectContaining({
      params: { path: { pipeline_id: PIPELINE_ID } },
    }))
    expect(ctx.pageError.value).toBeNull()
    expect(ctx.pipelineLoadError.value).toBeNull()
    expect(ctx.pipeline.value).toStrictEqual(loaded)
    expect(ctx.maxDurationInput.value).toBe(120)
    expect(ctx.circuitBreakerInput.value).toBe(50)
    expect(ctx.maxAutonomyInput.value).toBe('auto')
    expect(ctx.syncHitlReviewWindowFromPipeline).toHaveBeenCalledTimes(1)
    expect(ctx.syncQueueTimeoutFromPipeline).toHaveBeenCalledTimes(1)
    expect(ctx.syncLostRunPolicyFromPipeline).toHaveBeenCalledTimes(1)
    expect(ctx.syncOwnerTeamFromPipeline).toHaveBeenCalledTimes(1)
    expect(ctx.syncRetryPolicyFromPipeline).toHaveBeenCalledTimes(1)
    expect(ctx.timeoutCalls).toEqual([undefined])
  })

  it('falls back to the empty inputs when the optional record fields are absent', async () => {
    getMock.mockResolvedValue({ data: pipelineRecord(), error: undefined })
    const ctx = setup()
    ctx.maxDurationInput.value = 99
    ctx.circuitBreakerInput.value = 42
    ctx.maxAutonomyInput.value = 'stale'

    await ctx.actions.loadPipeline()

    expect(ctx.maxDurationInput.value).toBeUndefined()
    expect(ctx.circuitBreakerInput.value).toBe('')
    expect(ctx.maxAutonomyInput.value).toBeNull()
  })

  it('routes a non-2xx error response to pipelineLoadError without touching the pipeline', async () => {
    getMock.mockResolvedValue({ data: undefined, error: { detail: 'forbidden' } })
    const stale = pipelineRecord({ name: 'Stale Pipeline' })
    const ctx = setup({ pipeline: stale })
    ctx.pageError.value = 'old page error'

    await ctx.actions.loadPipeline()

    expect(ctx.pageError.value).toBeNull()
    expect(ctx.pipeline.value).toStrictEqual(stale)
    expect(ctx.pipelineLoadError.value).toBe(
      `views.PipelineEditorView.failed_to_load_pipeline:${JSON.stringify({ error: 'forbidden' })}`,
    )
    expect(ctx.syncHitlReviewWindowFromPipeline).not.toHaveBeenCalled()
    expect(ctx.syncQueueTimeoutFromPipeline).not.toHaveBeenCalled()
    expect(ctx.syncOwnerTeamFromPipeline).not.toHaveBeenCalled()
    expect(ctx.syncRetryPolicyFromPipeline).not.toHaveBeenCalled()
  })

  it('routes a thrown transport error to pipelineLoadError', async () => {
    getMock.mockRejectedValue(new Error('network down'))
    const stale = pipelineRecord({ name: 'Stale Pipeline' })
    const ctx = setup({ pipeline: stale })

    await ctx.actions.loadPipeline()

    expect(ctx.pipeline.value).toStrictEqual(stale)
    expect(ctx.pipelineLoadError.value).toBe(
      `views.PipelineEditorView.failed_to_load_pipeline:${JSON.stringify({ error: 'network down' })}`,
    )
  })
})

describe('usePipelineEditorPipelineActions — openRenameDialog', () => {
  it('populates the name from the pipeline and opens the dialog', () => {
    const ctx = setup({ pipeline: pipelineRecord({ name: 'My Pipeline' }) })
    ctx.renameError.value = 'old error'
    ctx.showRenameDialog.value = false

    ctx.actions.openRenameDialog()

    expect(ctx.renameName.value).toBe('My Pipeline')
    expect(ctx.renameError.value).toBeNull()
    expect(ctx.showRenameDialog.value).toBe(true)
  })

  it('falls back to an empty name when no pipeline is loaded', () => {
    const ctx = setup({ pipeline: null })
    ctx.renameName.value = 'leftover'

    ctx.actions.openRenameDialog()

    expect(ctx.renameName.value).toBe('')
    expect(ctx.showRenameDialog.value).toBe(true)
  })
})

describe('usePipelineEditorPipelineActions — handleRename', () => {
  it('does nothing without the update permission', async () => {
    const ctx = setup({ canUpdatePipeline: false })
    ctx.renameName.value = 'Renamed'

    await ctx.actions.handleRename()

    expect(patchMock).not.toHaveBeenCalled()
    expect(ctx.renaming.value).toBe(false)
  })

  it('does nothing when the trimmed name is empty', async () => {
    const ctx = setup()
    ctx.renameName.value = '   '

    await ctx.actions.handleRename()

    expect(patchMock).not.toHaveBeenCalled()
    expect(ctx.renaming.value).toBe(false)
  })

  it('PATCHes the trimmed name, updates the pipeline, and closes the dialog', async () => {
    const renamed = pipelineRecord({ name: 'Renamed' })
    patchMock.mockResolvedValue({ data: renamed, error: undefined })
    const ctx = setup()
    ctx.renameName.value = '  Renamed  '
    ctx.showRenameDialog.value = true
    ctx.renameError.value = 'old error'

    await ctx.actions.handleRename()

    expect(patchMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}', expect.objectContaining({
      params: { path: { pipeline_id: PIPELINE_ID } },
      body: { name: 'Renamed' },
    }))
    expect(ctx.pipeline.value).toStrictEqual(renamed)
    expect(ctx.showRenameDialog.value).toBe(false)
    expect(ctx.renameError.value).toBeNull()
    expect(ctx.renaming.value).toBe(false)
    expect(ctx.timeoutCalls).toEqual([undefined])
  })

  it('sets renameError on failure and resets renaming', async () => {
    patchMock.mockResolvedValue({ data: undefined, error: { detail: 'name taken' } })
    const ctx = setup()
    ctx.renameName.value = 'Renamed'
    ctx.showRenameDialog.value = true

    await ctx.actions.handleRename()

    expect(ctx.renameError.value).toBe('name taken')
    expect(ctx.showRenameDialog.value).toBe(true)
    expect(ctx.renaming.value).toBe(false)
  })

  it('toggles renaming while the PATCH is in flight', async () => {
    let resolvePatch!: (value: { data: PipelineRecord; error: undefined }) => void
    patchMock.mockReturnValue(new Promise((resolve) => {
      resolvePatch = resolve
    }))
    const ctx = setup()
    ctx.renameName.value = 'Renamed'

    const pending = ctx.actions.handleRename()
    expect(ctx.renaming.value).toBe(true)
    resolvePatch({ data: pipelineRecord({ name: 'Renamed' }), error: undefined })
    await pending
    expect(ctx.renaming.value).toBe(false)
  })
})

describe('usePipelineEditorPipelineActions — handleArchive and handleUnarchive', () => {
  it('handleArchive does nothing without the update permission', async () => {
    const original = pipelineRecord({ name: 'Original' })
    const ctx = setup({ canUpdatePipeline: false, pipeline: original })

    await ctx.actions.handleArchive()

    expect(postMock).not.toHaveBeenCalled()
    expect(ctx.pipeline.value?.name).toBe('Original')
  })

  it('handleArchive sets the pipeline with the toggle timeout on success', async () => {
    const archived = pipelineRecord({ archived_at: '2026-01-01T00:00:00Z' })
    postMock.mockResolvedValue({ data: archived, error: undefined })
    const ctx = setup()

    await ctx.actions.handleArchive()

    expect(postMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}/archive', expect.objectContaining({
      params: { path: { pipeline_id: PIPELINE_ID } },
    }))
    expect(ctx.pipeline.value).toStrictEqual(archived)
    expect(ctx.timeoutCalls).toEqual([TOGGLE_MS])
  })

  it('handleArchive reports failure through pageError', async () => {
    postMock.mockResolvedValue({ data: undefined, error: { detail: 'cannot archive' } })
    const ctx = setup()

    await ctx.actions.handleArchive()

    expect(ctx.pageError.value).toBe(
      `views.PipelineEditorView.failed_to_archive_pipeline:${JSON.stringify({ error: 'cannot archive' })}`,
    )
  })

  it('handleUnarchive does nothing without the update permission', async () => {
    const ctx = setup({ canUpdatePipeline: false })

    await ctx.actions.handleUnarchive()

    expect(postMock).not.toHaveBeenCalled()
  })

  it('handleUnarchive sets the pipeline with the toggle timeout on success', async () => {
    const unarchived = pipelineRecord()
    postMock.mockResolvedValue({ data: unarchived, error: undefined })
    const ctx = setup({ pipeline: pipelineRecord({ archived_at: '2026-01-01T00:00:00Z' }) })

    await ctx.actions.handleUnarchive()

    expect(postMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}/unarchive', expect.objectContaining({
      params: { path: { pipeline_id: PIPELINE_ID } },
    }))
    expect(ctx.pipeline.value).toStrictEqual(unarchived)
    expect(ctx.timeoutCalls).toEqual([TOGGLE_MS])
  })

  it('handleUnarchive reports failure through pageError', async () => {
    postMock.mockResolvedValue({ data: undefined, error: { detail: 'cannot unarchive' } })
    const ctx = setup()

    await ctx.actions.handleUnarchive()

    expect(ctx.pageError.value).toBe(
      `views.PipelineEditorView.failed_to_unarchive_pipeline:${JSON.stringify({ error: 'cannot unarchive' })}`,
    )
  })
})

describe('usePipelineEditorPipelineActions — handlePause and handleResume', () => {
  it('handlePause does nothing without the update permission', async () => {
    const ctx = setup({ canUpdatePipeline: false })

    await ctx.actions.handlePause()

    expect(postMock).not.toHaveBeenCalled()
  })

  it('handlePause sets the pipeline and clears saveGraphError on success', async () => {
    const paused = pipelineRecord({ name: 'Paused Pipeline' })
    postMock.mockResolvedValue({ data: paused, error: undefined })
    const ctx = setup()
    ctx.saveGraphError.value = 'old save error'

    await ctx.actions.handlePause()

    expect(postMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}/pause', expect.objectContaining({
      params: { path: { pipeline_id: PIPELINE_ID } },
    }))
    expect(ctx.pipeline.value).toStrictEqual(paused)
    expect(ctx.saveGraphError.value).toBeNull()
    expect(ctx.timeoutCalls).toEqual([TOGGLE_MS])
  })

  it('handlePause reports failure through saveGraphError', async () => {
    postMock.mockResolvedValue({ data: undefined, error: { detail: 'cannot pause' } })
    const ctx = setup()

    await ctx.actions.handlePause()

    expect(ctx.saveGraphError.value).toBe(
      `views.PipelineEditorView.failed_to_pause_pipeline:${JSON.stringify({ error: 'cannot pause' })}`,
    )
  })

  it('handleResume does nothing without the update permission', async () => {
    const ctx = setup({ canUpdatePipeline: false })

    await ctx.actions.handleResume()

    expect(postMock).not.toHaveBeenCalled()
  })

  it('handleResume sets the pipeline and clears saveGraphError on success', async () => {
    const resumed = pipelineRecord()
    postMock.mockResolvedValue({ data: resumed, error: undefined })
    const ctx = setup()
    ctx.saveGraphError.value = 'old save error'

    await ctx.actions.handleResume()

    expect(postMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}/resume', expect.objectContaining({
      params: { path: { pipeline_id: PIPELINE_ID } },
    }))
    expect(ctx.pipeline.value).toStrictEqual(resumed)
    expect(ctx.saveGraphError.value).toBeNull()
    expect(ctx.timeoutCalls).toEqual([TOGGLE_MS])
  })

  it('handleResume reports failure through saveGraphError', async () => {
    postMock.mockResolvedValue({ data: undefined, error: { detail: 'cannot resume' } })
    const ctx = setup()

    await ctx.actions.handleResume()

    expect(ctx.saveGraphError.value).toBe(
      `views.PipelineEditorView.failed_to_resume_pipeline:${JSON.stringify({ error: 'cannot resume' })}`,
    )
  })
})

describe('usePipelineEditorPipelineActions — handleDelete', () => {
  it('does nothing without the delete permission', async () => {
    const ctx = setup({ canDeletePipeline: false })
    ctx.deleteError.value = 'stale'

    await ctx.actions.handleDelete()

    expect(deleteMock).not.toHaveBeenCalled()
    expect(ctx.pushSpy).not.toHaveBeenCalled()
    expect(ctx.deleteError.value).toBe('stale')
  })

  it('DELETEs the pipeline and navigates to the library', async () => {
    deleteMock.mockResolvedValue({ data: undefined, error: undefined })
    const ctx = setup()
    ctx.deleteError.value = 'old error'

    await ctx.actions.handleDelete()

    expect(deleteMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}', expect.objectContaining({
      params: { path: { pipeline_id: PIPELINE_ID } },
    }))
    expect(ctx.deleteError.value).toBeNull()
    expect(ctx.pushSpy).toHaveBeenCalledWith({ name: 'library' })
    expect(ctx.timeoutCalls).toEqual([undefined])
  })

  it('sets deleteError on failure and does not navigate', async () => {
    deleteMock.mockResolvedValue({ data: undefined, error: { detail: 'delete failed' } })
    const ctx = setup()

    await ctx.actions.handleDelete()

    expect(ctx.deleteError.value).toBe('delete failed')
    expect(ctx.pushSpy).not.toHaveBeenCalled()
  })
})
