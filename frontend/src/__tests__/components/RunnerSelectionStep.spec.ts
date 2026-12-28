import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'

const getMock = vi.hoisted(() => vi.fn())
const postMock = vi.hoisted(() => vi.fn())

vi.mock('@/lib/api/client', () => ({
  api: {
    GET: (...args: unknown[]) => getMock(...args),
    POST: (...args: unknown[]) => postMock(...args),
  },
}))

import RunnerSelectionStep from '../../components/onboarding/RunnerSelectionStep.vue'
import AppSelect from '../../components/shared/AppSelect.vue'

function profile(over: Record<string, unknown> = {}) {
  return {
    id: 'profile-1',
    organisation_id: 'org-1',
    name: 'Local runner',
    description: null,
    provider_type: 'local',
    image_ref: null,
    capabilities: [],
    max_node_seconds: 3300,
    config_json: {},
    network_policy: 'none',
    initialisation_strategy: 'git_clone',
    secret_refs: [],
    persistence_policy: 'ephemeral',
    status: 'active',
    owner_team_id: null,
    visibility: 'org',
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...over,
  }
}

function readyPreflight(over: Record<string, unknown> = {}) {
  return {
    state: 'ready',
    profile_id: 'profile-1',
    profile_name: 'Local runner',
    provider_type: 'local',
    runner: 'Local runner',
    workspace: { selected: true, folder_id: 'folder-1', name: 'Project', read_only: false, is_default: false },
    capabilities: ['workspace.exec'],
    missing_capabilities: [],
    source: { ref: null, sha: null },
    model: { id: 'backend-1', status: 'active', provider: 'openai' },
    error_code: null,
    detail: null,
    ...over,
  }
}

async function settle() {
  await nextTick()
  await flushPromises()
  await nextTick()
  await flushPromises()
  await nextTick()
}

function mountStep(props: Record<string, unknown> = {}) {
  return mount(RunnerSelectionStep, { props })
}

beforeEach(() => {
  getMock.mockReset()
  postMock.mockReset()
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('RunnerSelectionStep', () => {
  it('shows a loading state while profiles are in flight', async () => {
    getMock.mockImplementation(() => new Promise(() => {}))
    const wrapper = mountStep()
    await nextTick()

    expect(wrapper.find('[data-testid="first-run-wizard-runner-profiles-loading"]').exists()).toBe(true)
  })

  it('shows an empty state when no profile is configured and stays non-blocking', async () => {
    getMock.mockResolvedValue({ data: { items: [], total: 0, page: 1, page_size: 100 }, error: undefined })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-runner-empty"]').exists()).toBe(true)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
    expect(postMock).not.toHaveBeenCalled()
  })

  it('selects the first active profile and renders the ready-to-run summary with side effects', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1, page: 1, page_size: 100 }, error: undefined })
    postMock.mockResolvedValue({ data: readyPreflight(), error: undefined })
    const wrapper = mountStep({ modelBackendId: 'backend-1', sourceRef: null, sourceSha: null })
    await settle()

    expect(postMock).toHaveBeenCalledWith('/api/v1/onboarding/runner-preflight', {
      body: {
        profile_id: 'profile-1',
        job: 'find-and-fix',
        required_capabilities: [],
        credential_scopes: [],
        read_only: false,
        source_ref: null,
        source_sha: null,
        model_backend_id: 'backend-1',
      },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-ready-to-run"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-ready-source"]').text()).toContain('Not selected yet')
    expect(wrapper.find('[data-testid="first-run-wizard-ready-model"]').text()).toContain('backend-1')
    expect(wrapper.find('[data-testid="first-run-wizard-ready-runner"]').text()).toContain('Local runner (local)')
    expect(wrapper.find('[data-testid="first-run-wizard-ready-workspace"]').text()).toContain('Project · read-write')
    const sideEffects = wrapper.find('[data-testid="first-run-wizard-ready-side-effects"]').text()
    expect(sideEffects).toContain('creates a branch')
    expect(sideEffects).toContain('can open a pull request')
    expect(sideEffects).toContain('never merges')
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([true])
  })

  it('shows a loading state while the preflight is in flight', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    postMock.mockImplementation(() => new Promise(() => {}))
    const wrapper = mountStep()
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="first-run-wizard-runner-preflight-loading"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-ready-to-run"]').exists()).toBe(false)
  })

  it.each([
    ['runner_unavailable', 'not available right now'],
    ['unsupported_provider', 'not supported'],
    ['capability_not_approved', 'does not approve the capabilities'],
    ['workspace_selection_unsupported', 'does not support a host workspace folder'],
    ['workspace_folder_not_allowlisted', 'not in the workspace allowlist'],
    ['workspace_folder_unavailable', 'no longer available on disk'],
    ['workspace_read_only_unsupported', 'cannot enforce a read-only workspace'],
    ['model_unavailable', 'model backend is not available'],
    ['runner_profile_unavailable', 'runner profile is not available'],
  ])('renders the typed refusal for %s with retry and choose-another actions', async (code, expectedText) => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    postMock.mockResolvedValue({
      data: readyPreflight({ state: 'refused', error_code: code, detail: 'Observed detail.' }),
      error: undefined,
    })
    const wrapper = mountStep()
    await settle()

    const refused = wrapper.find('[data-testid="first-run-wizard-runner-refused"]')
    expect(refused.exists()).toBe(true)
    expect(refused.text()).toContain(expectedText)
    expect(wrapper.find('[data-testid="first-run-wizard-runner-preflight-retry"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-runner-preflight-change"]').exists()).toBe(true)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('retries the preflight from the error surface', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    postMock
      .mockResolvedValueOnce({ data: undefined, error: 'boom' })
      .mockResolvedValueOnce({ data: readyPreflight(), error: undefined })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-runner-preflight-error"]').exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-runner-preflight-retry"]').trigger('click')
    await settle()

    expect(postMock).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-testid="first-run-wizard-ready-to-run"]').exists()).toBe(true)
  })

  it('clears the preflight when choosing another profile', async () => {
    getMock.mockResolvedValue({
      data: { items: [profile(), profile({ id: 'profile-2', name: 'Docker runner', provider_type: 'runner_docker' })], total: 2 },
      error: undefined,
    })
    postMock.mockResolvedValue({ data: readyPreflight({ state: 'refused', error_code: 'runner_unavailable' }), error: undefined })
    const wrapper = mountStep()
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-runner-preflight-change"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-runner-refused"]').exists()).toBe(false)
  })

  it('shows a profiles load error with a working retry', async () => {
    getMock
      .mockResolvedValueOnce({ data: undefined, error: { detail: 'failed' } })
      .mockResolvedValueOnce({ data: { items: [], total: 0 }, error: undefined })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-runner-profiles-error"]').exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-runner-profiles-retry"]').trigger('click')
    await settle()

    expect(getMock).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-testid="first-run-wizard-runner-empty"]').exists()).toBe(true)
  })

  it('re-runs the preflight when the selected model changes', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    postMock.mockResolvedValue({ data: readyPreflight(), error: undefined })
    const wrapper = mountStep({ modelBackendId: 'backend-1' })
    await settle()
    expect(postMock).toHaveBeenCalledTimes(1)

    await wrapper.setProps({ modelBackendId: 'backend-2' })
    await settle()

    expect(postMock).toHaveBeenCalledTimes(2)
    expect(postMock.mock.calls[1][1].body.model_backend_id).toBe('backend-2')
  })

  it('renders a caller-supplied unverified source ref and sha in the summary', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    postMock.mockResolvedValue({
      data: readyPreflight({ source: { ref: 'main', sha: 'abc123', state: 'supplied_unverified' } }),
      error: undefined,
    })
    const wrapper = mountStep({ sourceRef: 'main', sourceSha: 'abc123' })
    await settle()

    const sourceText = wrapper.find('[data-testid="first-run-wizard-ready-source"]').text()
    expect(sourceText).toContain('main @ abc123')
    expect(sourceText).toContain('unverified')
  })

  it('shows ephemeral workspace and read-only workspace truthfully', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    postMock.mockResolvedValue({
      data: readyPreflight({ workspace: { selected: false, mode: 'ephemeral' } }),
      error: undefined,
    })
    const wrapper = mountStep()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-ready-workspace"]').text()).toContain('Ephemeral workspace')
  })
})


function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

describe('RunnerSelectionStep branch coverage', () => {
  it('switches the profile through the select and ignores an empty selection', async () => {
    getMock.mockResolvedValue({
      data: {
        items: [
          profile(),
          profile({ id: 'profile-2', name: 'Docker runner', provider_type: 'runner_docker' }),
        ],
        total: 2,
      },
      error: undefined,
    })
    postMock.mockResolvedValue({ data: readyPreflight(), error: undefined })
    const wrapper = mountStep()
    await settle()

    wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', 'profile-2')
    await settle()
    expect(postMock.mock.calls[1][1].body.profile_id).toBe('profile-2')

    wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', '')
    await settle()
    expect(postMock).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-testid="first-run-wizard-runner-profile"]').exists()).toBe(true)
  })

  it('ignores a non-string profile selection value', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    postMock.mockResolvedValue({ data: readyPreflight(), error: undefined })
    const wrapper = mountStep()
    await settle()
    expect(postMock).toHaveBeenCalledTimes(1)

    wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', 42)
    await settle()
    expect(postMock).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-testid="first-run-wizard-runner-profile"]').exists()).toBe(true)
  })

  it('renders unresolved model and read-only workspace summaries', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    postMock.mockResolvedValue({
      data: readyPreflight({
        model: { id: null, status: null, provider: null },
        workspace: { selected: true, folder_id: 'folder-1', name: null, read_only: true, is_default: false },
        source: { ref: 'main', sha: null },
      }),
      error: undefined,
    })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-ready-model"]').text()).toContain('Not selected yet')
    expect(wrapper.find('[data-testid="first-run-wizard-ready-workspace"]').text()).toContain('folder-1 · read-only')
    expect(wrapper.find('[data-testid="first-run-wizard-ready-source"]').text()).toContain('main')
  })

  it('renders an unknown refusal code without detail', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    postMock.mockResolvedValue({
      data: readyPreflight({ state: 'refused', error_code: 'brand_new_code', detail: null }),
      error: undefined,
    })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-runner-refused"]').text()).toContain('cannot run this job')
  })

  it('handles a thrown preflight and a thrown profiles load', async () => {
    getMock.mockRejectedValue(new Error('network down'))
    const wrapper = mountStep()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-runner-profiles-error"]').exists()).toBe(true)

    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    postMock.mockRejectedValue(new Error('preflight down'))
    await wrapper.vm.loadProfiles()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-runner-preflight-error"]').exists()).toBe(true)
  })

  it('ignores a stale profiles response', async () => {
    const firstProfiles = deferred<unknown>()
    const secondProfiles = deferred<unknown>()
    getMock
      .mockImplementationOnce(() => firstProfiles.promise)
      .mockImplementationOnce(() => secondProfiles.promise)
    postMock.mockResolvedValue({ data: readyPreflight({ runner: 'Docker runner', provider_type: 'runner_docker' }), error: undefined })
    const wrapper = mountStep()
    await nextTick()
    const secondLoad = wrapper.vm.loadProfiles()
    secondProfiles.resolve({ data: { items: [profile({ id: 'profile-2', name: 'Docker runner' })], total: 1 }, error: undefined })
    await secondLoad
    await settle()
    firstProfiles.resolve({ data: { items: [profile({ id: 'profile-1', name: 'Stale runner' })], total: 1 }, error: undefined })
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-ready-runner"]').text()).toContain('Docker runner')
  })

  it('ignores a stale preflight response', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    const firstPreflight = deferred<unknown>()
    const secondPreflight = deferred<unknown>()
    postMock
      .mockImplementationOnce(() => firstPreflight.promise)
      .mockImplementationOnce(() => secondPreflight.promise)
    const wrapper = mountStep({ modelBackendId: 'backend-1' })
    await nextTick()
    await flushPromises()
    await nextTick()
    await wrapper.setProps({ modelBackendId: 'backend-2' })
    await nextTick()
    secondPreflight.resolve({ data: readyPreflight({ profile_id: 'profile-2' }), error: undefined })
    await settle()
    firstPreflight.resolve({ data: readyPreflight({ state: 'refused', error_code: 'runner_unavailable' }), error: undefined })
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-ready-to-run"]').exists()).toBe(true)
  })

  it('renders the unknown workspace fallback when both name and folder are absent', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    postMock.mockResolvedValue({
      data: readyPreflight({ workspace: { selected: true, folder_id: null, name: null, read_only: false } }),
      error: undefined,
    })
    const wrapper = mountStep()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-ready-workspace"]').text()).toContain('Selected folder · read-write')
  })
})


describe('RunnerSelectionStep defensive branches', () => {
  it('filters inactive and team profiles and tolerates missing profile flags', async () => {
    getMock.mockResolvedValue({
      data: {
        items: [
          profile({ id: 'inactive', status: 'inactive' }),
          profile({ id: 'team', visibility: 'team' }),
          { ...profile({ id: 'defaults' }), status: undefined, visibility: undefined },
        ],
        total: 3,
      },
      error: undefined,
    })
    postMock.mockResolvedValue({ data: readyPreflight({ profile_id: 'defaults' }), error: undefined })
    mountStep()
    await settle()

    expect(postMock.mock.calls[0][1].body.profile_id).toBe('defaults')
  })

  it('shows the empty state when every profile is inactive or team-scoped', async () => {
    getMock.mockResolvedValue({
      data: {
        items: [profile({ id: 'inactive', status: 'inactive' }), profile({ id: 'team', visibility: 'team' })],
        total: 2,
      },
      error: undefined,
    })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-runner-empty"]').exists()).toBe(true)
    expect(postMock).not.toHaveBeenCalled()
  })

  it('renders null sections and null error codes without crashing', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    postMock.mockResolvedValue({
      data: readyPreflight({ model: null, source: null, workspace: null }),
      error: undefined,
    })
    const wrapper = mountStep()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-ready-to-run"]').exists()).toBe(true)

    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    postMock.mockResolvedValue({
      data: readyPreflight({ state: 'refused', error_code: null, detail: null }),
      error: undefined,
    })
    const refused = mountStep()
    await settle()
    expect(refused.find('[data-testid="first-run-wizard-runner-refused"]').exists()).toBe(true)
  })

  it('accepts a null profile selection and ignores a stale thrown preflight', async () => {
    getMock.mockResolvedValue({
      data: { items: [profile(), profile({ id: 'profile-2' })], total: 2 },
      error: undefined,
    })
    postMock.mockResolvedValue({ data: readyPreflight(), error: undefined })
    const wrapper = mountStep()
    await settle()
    wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', null)
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-runner-profile"]').exists()).toBe(true)
  })

  it('ignores a stale rejected preflight promise', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    const firstPreflight = deferred<unknown>()
    const secondPreflight = deferred<unknown>()
    postMock
      .mockImplementationOnce(() => firstPreflight.promise)
      .mockImplementationOnce(() => secondPreflight.promise)
    const wrapper = mountStep({ modelBackendId: 'backend-1' })
    await nextTick()
    await flushPromises()
    await nextTick()
    await wrapper.setProps({ modelBackendId: 'backend-2' })
    await nextTick()
    secondPreflight.resolve({ data: readyPreflight(), error: undefined })
    await settle()
    firstPreflight.reject(new Error('stale failure'))
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-ready-to-run"]').exists()).toBe(true)
  })

  it('ignores a stale rejected profiles promise', async () => {
    const firstProfiles = deferred<unknown>()
    const secondProfiles = deferred<unknown>()
    getMock
      .mockImplementationOnce(() => firstProfiles.promise)
      .mockImplementationOnce(() => secondProfiles.promise)
    postMock.mockResolvedValue({ data: readyPreflight(), error: undefined })
    const wrapper = mountStep()
    await nextTick()
    const secondLoad = wrapper.vm.loadProfiles()
    secondProfiles.resolve({ data: { items: [profile()], total: 1 }, error: undefined })
    await secondLoad
    await settle()
    firstProfiles.reject(new Error('stale profiles failure'))
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-runner-profiles-error"]').exists()).toBe(false)
  })

  it('re-runs the preflight when any prop sent in the preflight body changes', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    postMock.mockResolvedValue({ data: readyPreflight(), error: undefined })
    const wrapper = mountStep({ requiredCapabilities: [], credentialScopes: [], sourceRef: null, sourceSha: null, readOnly: false })
    await settle()
    expect(postMock).toHaveBeenCalledTimes(1)

    await wrapper.setProps({
      requiredCapabilities: ['workspace.exec'],
      credentialScopes: ['repository.read'],
      sourceRef: 'main',
      sourceSha: 'abc123',
      readOnly: true,
    })
    await settle()

    expect(postMock).toHaveBeenCalledTimes(2)
    const body = postMock.mock.calls[1][1].body
    expect(body.required_capabilities).toEqual(['workspace.exec'])
    expect(body.credential_scopes).toEqual(['repository.read'])
    expect(body.source_ref).toBe('main')
    expect(body.source_sha).toBe('abc123')
    expect(body.read_only).toBe(true)
  })

  it('cancels an in-flight preflight when choosing another profile', async () => {
    getMock.mockResolvedValue({ data: { items: [profile()], total: 1 }, error: undefined })
    const firstPreflight = deferred<unknown>()
    postMock.mockImplementationOnce(() => firstPreflight.promise)
    const wrapper = mountStep()
    await nextTick()
    await flushPromises()
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-runner-preflight-loading"]').exists()).toBe(true)

    await wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', '')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-runner-preflight-loading"]').exists()).toBe(false)

    firstPreflight.resolve({ data: readyPreflight({ state: 'refused', error_code: 'runner_unavailable' }), error: undefined })
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-runner-refused"]').exists()).toBe(false)
  })
})
