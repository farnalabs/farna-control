import { beforeEach, describe, expect, it, vi } from 'vitest'

const { apiGetMock } = vi.hoisted(() => ({ apiGetMock: vi.fn() }))

vi.mock('../../lib/api/client', () => ({
  api: { GET: apiGetMock },
}))

import {
  providerSupportsReadOnly,
  supportsWorkspaceSelection,
  useWorkspaceCapability,
  workspaceSelectionIssue,
} from '../../composables/workspaceFolderSelection'

const FOLDER = {
  id: '11111111-1111-1111-1111-111111111111',
  name: 'Default run directory',
  read_only: false,
  is_default: true,
  exists_on_disk: true,
}

const READ_ONLY_FOLDER = {
  id: '22222222-2222-2222-2222-222222222222',
  name: 'Read-only reference',
  read_only: true,
  is_default: false,
  exists_on_disk: true,
}

const MISSING_FOLDER = {
  id: '33333333-3333-3333-3333-333333333333',
  name: 'Missing folder',
  read_only: false,
  is_default: false,
  exists_on_disk: false,
}

function capability(overrides: Record<string, unknown> = {}) {
  return {
    allowlist_enforced: true,
    local_runner_available: true,
    local_runner_state: 'available',
    default_workspace_exists: true,
    local_supports_read_only: false,
    docker_supports_read_only: true,
    docker_engine_configured: true,
    workspace_selection_field: 'config_json.workspace_folder_id',
    folders: [FOLDER, READ_ONLY_FOLDER, MISSING_FOLDER],
    ...overrides,
  }
}

describe('workspaceFolderSelection helpers', () => {
  it('recognises only local and runner_docker as workspace-selection providers', () => {
    expect(supportsWorkspaceSelection('local')).toBe(true)
    expect(supportsWorkspaceSelection('runner_docker')).toBe(true)
    expect(supportsWorkspaceSelection(' LOCAL ')).toBe(true)
    expect(supportsWorkspaceSelection('e2b')).toBe(false)
    expect(supportsWorkspaceSelection('local_docker')).toBe(false)
    expect(supportsWorkspaceSelection(null)).toBe(false)
  })

  it('reads read-only support from the chosen provider capability flag', () => {
    const cap = capability({ local_supports_read_only: false, docker_supports_read_only: true })
    expect(providerSupportsReadOnly(cap, 'local')).toBe(false)
    expect(providerSupportsReadOnly(cap, 'runner_docker')).toBe(true)
    expect(providerSupportsReadOnly(null, 'runner_docker')).toBe(false)
    expect(providerSupportsReadOnly(cap, 'e2b')).toBe(false)
  })

  it('derives the blocking issue for a selection from capability state', () => {
    const loaded = { capability: capability(), loaded: true, loading: false, error: null }
    expect(workspaceSelectionIssue('local', null, loaded)).toBeNull()
    expect(workspaceSelectionIssue('e2b', FOLDER.id, loaded)).toBe('unsupported_provider')
    expect(workspaceSelectionIssue('local', FOLDER.id, loaded)).toBeNull()
    expect(workspaceSelectionIssue('local', 'unknown-id', loaded)).toBe('stale')
    expect(workspaceSelectionIssue('local', MISSING_FOLDER.id, loaded)).toBe('missing_on_disk')
    expect(workspaceSelectionIssue('local', READ_ONLY_FOLDER.id, loaded)).toBe('read_only_unsupported')
    expect(workspaceSelectionIssue('runner_docker', READ_ONLY_FOLDER.id, loaded)).toBeNull()
    expect(workspaceSelectionIssue('local', FOLDER.id, { capability: null, loaded: false, loading: true, error: null })).toBe('loading')
    expect(workspaceSelectionIssue('local', FOLDER.id, { capability: null, loaded: false, loading: false, error: 'Forbidden' })).toBe('unverified')
    expect(workspaceSelectionIssue('local', FOLDER.id, { capability: null, loaded: true, loading: false, error: null })).toBe('stale')
    expect(workspaceSelectionIssue('local', FOLDER.id, {
      capability: capability({ folders: undefined }),
      loaded: true,
      loading: false,
      error: null,
    })).toBe('stale')
  })

  it('refuses a selection on an unsupported provider even when capability is unloaded', () => {
    const unloaded = { capability: null, loaded: false, loading: true, error: null }
    expect(workspaceSelectionIssue('e2b', FOLDER.id, unloaded)).toBe('unsupported_provider')
    expect(workspaceSelectionIssue('local_docker', FOLDER.id, unloaded)).toBe('unsupported_provider')
    expect(workspaceSelectionIssue(' E2B ', FOLDER.id, unloaded)).toBe('unsupported_provider')
    expect(workspaceSelectionIssue('e2b', '   ', unloaded)).toBeNull()
  })
})

describe('useWorkspaceCapability', () => {
  beforeEach(() => {
    apiGetMock.mockReset()
  })

  it('loads path-free folder summaries and capability from the operator endpoint', async () => {
    const payload = capability()
    apiGetMock.mockResolvedValue({ data: payload, error: null })
    const state = useWorkspaceCapability()

    await state.load()

    expect(apiGetMock).toHaveBeenCalledWith('/api/v1/runners/workspaces/capability')
    expect(state.loaded.value).toBe(true)
    expect(state.loading.value).toBe(false)
    expect(state.error.value).toBeNull()
    expect(state.capability.value?.folders).toHaveLength(3)
  })

  it('surfaces a 403 problem response and recovers on retry', async () => {
    const forbidden = {
      type: 'urn:problem:modulo:forbidden',
      title: 'Forbidden',
      status: 403,
      detail: 'Insufficient scope for environment_profile.test',
    }
    apiGetMock.mockResolvedValueOnce({ error: forbidden, response: { status: 403 } })
    const state = useWorkspaceCapability()

    await state.load()
    expect(state.loaded.value).toBe(false)
    expect(state.loading.value).toBe(false)
    expect(state.error.value).toBe('Insufficient scope for environment_profile.test')

    apiGetMock.mockResolvedValueOnce({ data: capability(), error: null })
    await state.load()
    expect(state.error.value).toBeNull()
    expect(state.loaded.value).toBe(true)
  })

  it('surfaces a thrown transport error and a missing payload as errors', async () => {
    apiGetMock.mockRejectedValueOnce(new Error('Network down'))
    const state = useWorkspaceCapability()
    await state.load()
    expect(state.error.value).toBe('Network down')

    apiGetMock.mockResolvedValueOnce({ data: undefined, error: undefined })
    await state.load()
    expect(state.error.value).toBe('')
  })

  it('ensureLoaded loads once and skips when already loaded or in flight', async () => {
    let resolveFetch: (value: { data: unknown; error: null }) => void = () => {}
    apiGetMock.mockImplementationOnce(() => new Promise((resolve) => { resolveFetch = resolve }))
    const state = useWorkspaceCapability()

    const first = state.ensureLoaded()
    const second = state.ensureLoaded()
    const concurrentLoad = state.load()
    resolveFetch({ data: capability(), error: null })
    await Promise.all([first, second, concurrentLoad])
    expect(apiGetMock).toHaveBeenCalledTimes(1)

    await state.ensureLoaded()
    expect(apiGetMock).toHaveBeenCalledTimes(1)
  })
})
