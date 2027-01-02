import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { defineComponent, nextTick, ref } from 'vue'

const getMock = vi.hoisted(() => vi.fn())
const postMock = vi.hoisted(() => vi.fn())
const patchMock = vi.hoisted(() => vi.fn())
const deleteMock = vi.hoisted(() => vi.fn())

vi.mock('@/lib/api/workspaces', () => ({
  resolveDefaultWorkspaceId: vi.fn(async () => 'ws-1'),
}))

vi.mock('@/lib/api/client', () => ({
  api: {
    GET: (...args: unknown[]) => getMock(...args),
    POST: (...args: unknown[]) => postMock(...args),
    PATCH: (...args: unknown[]) => patchMock(...args),
    DELETE: (...args: unknown[]) => deleteMock(...args),
  },
}))

import OnboardingSourceStep from '../../components/onboarding/OnboardingSourceStep.vue'
import SourceForgeConnection from '../../components/onboarding/SourceForgeConnection.vue'
import SourceForgeTargetPicker from '../../components/onboarding/SourceForgeTargetPicker.vue'
import AppSelect from '../../components/shared/AppSelect.vue'
import RadioGroup from '../../components/ui/RadioGroup.vue'

// Every test mounts the step and may start a connection flow; tear wrappers
// down after each test so pending requests cannot settle into a later spec.
enableAutoUnmount(afterEach)

const SECRET_TOKEN = 'ghp_secret_token_value_123'

function ok(data: unknown) {
  return { data, error: undefined, response: { status: 200 } }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function existingConnectors(items = [connector()]) {
  return ok({ items, total: items.length, page: 1, page_size: 100 })
}

async function chooseExisting(wrapper: ReturnType<typeof mount>, id = 'conn-1') {
  await wrapper.find(`[data-testid="first-run-wizard-source-connector-choice"] input[value="existing:${id}"]`).trigger('change')
  await settle()
}

function created(data: unknown) {
  return { data, error: undefined, response: { status: 201 } }
}

function fail(status: number, detail: string) {
  return { data: undefined, error: { detail }, response: { status } }
}

function connector(over: Record<string, unknown> = {}) {
  return {
    id: 'conn-1',
    name: 'GitHub org',
    connector_type_id: 'github',
    has_credentials: true,
    status: 'active',
    visibility: 'org',
    ...over,
  }
}

const ALL_CODE_SOURCE_CAPABILITIES = [
  'resolve_ref',
  'repository_metadata',
  'read_file',
  'list_files',
  'list_repositories',
  'list_branches',
  'list_pull_requests',
  'get_pull_request',
  'create_branch',
  'push_branch',
  'create_pull_request',
  'post_pull_request_review',
  'tracker_read',
]

function descriptorCapabilities(provider: string): string[] {
  if (provider === 'azure_repos') {
    return ALL_CODE_SOURCE_CAPABILITIES.filter(
      capability => capability !== 'post_pull_request_review' && capability !== 'tracker_read',
    )
  }
  return ALL_CODE_SOURCE_CAPABILITIES
}

function terminologyFor(provider: string) {
  if (provider === 'gitlab') return { repository: 'project', pull_request: 'merge request', review: 'approval' }
  if (provider === 'azure_repos') return { repository: 'repository', pull_request: 'pull request', review: 'approval' }
  return { repository: 'repository', pull_request: 'pull request', review: 'review' }
}

function descriptor(provider = 'github') {
  return {
    provider,
    capabilities: descriptorCapabilities(provider),
    terminology: terminologyFor(provider),
  }
}

function codeSourceList(provider: string, items: Array<Record<string, unknown>>) {
  return ok({ provider, items, next_cursor: null, limit: 100 })
}

function workspaceCapability(folders: Array<Record<string, unknown>> = []) {
  return ok({
    allowlist_enforced: true,
    local_runner_available: true,
    local_runner_state: 'available',
    default_workspace_exists: true,
    local_supports_read_only: false,
    docker_supports_read_only: true,
    docker_engine_configured: true,
    workspace_selection_field: 'config_json.workspace_folder_id',
    folders,
  })
}

async function settle() {
  await nextTick()
  await flushPromises()
  await nextTick()
  await flushPromises()
  await nextTick()
  await flushPromises()
  await nextTick()
}

function mountStep(props: Record<string, unknown> = {}) {
  return mount(OnboardingSourceStep, { props })
}

function selectComponent(wrapper: ReturnType<typeof mount>, inputId: string) {
  const match = wrapper.findAllComponents(AppSelect).find(component => component.props('inputId') === inputId)
  if (!match) throw new Error(`AppSelect ${inputId} not found`)
  return match
}

interface ApiOptions {
  connectors?: unknown
  health?: unknown
  descriptor?: unknown
  repositories?: unknown
  branches?: unknown
  pullRequests?: unknown
  capability?: unknown
  create?: unknown
}

function mockApi(options: ApiOptions = {}) {
  getMock.mockImplementation(async (url: string) => {
    if (url === '/api/v1/workspaces') {
      return ok({ items: [{ id: 'ws-1', name: 'Default', description: null, visibility: 'org', owner_team_id: null }], total: 1, page: 1, page_size: 100 })
    }
    if (url === '/api/v1/connectors') {
      return options.connectors ?? ok({ items: [], total: 0, page: 1, page_size: 100 })
    }
    if (url === '/api/v1/runners/workspaces/capability') {
      return options.capability ?? workspaceCapability()
    }
    if (url.endsWith('/health')) {
      return options.health ?? ok({ ok: true, detail: 'octocat' })
    }
    if (url.endsWith('/code-source')) {
      return options.descriptor ?? ok(descriptor())
    }
    if (url.endsWith('/code-source/repositories')) {
      return options.repositories ?? codeSourceList('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }])
    }
    if (url.endsWith('/code-source/branches')) {
      return options.branches ?? codeSourceList('github', [{ name: 'main', commit_sha: 'abc' }])
    }
    if (url.endsWith('/code-source/pull-requests')) {
      return options.pullRequests ?? codeSourceList('github', [])
    }
    return { data: null, error: undefined, response: { status: 200 } }
  })
  postMock.mockImplementation(async () => options.create ?? created({
    id: 'conn-new',
    name: 'Onboarding GitHub',
    connector_type_id: 'github',
  }))
}

async function connectNew(wrapper: ReturnType<typeof mount>, token = SECRET_TOKEN) {
  await wrapper.find('[data-testid="first-run-wizard-source-token"]').setValue(token)
  await wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').trigger('submit')
  await settle()
}

async function pickFirstRepository(wrapper: ReturnType<typeof mount>) {
  selectComponent(wrapper, 'first-run-wizard-source-repository').vm.$emit('update:modelValue', '0')
  await settle()
}

beforeEach(() => {
  getMock.mockReset()
  postMock.mockReset()
  patchMock.mockReset()
  deleteMock.mockReset()
  deleteMock.mockResolvedValue({ data: undefined, error: undefined, response: { status: 204 } })
})

describe('OnboardingSourceStep', () => {
  it('connects a new forge, lists repositories and branches and emits a credential-free selection', async () => {
    mockApi({
      repositories: codeSourceList('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }]),
    })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-step"]').attributes('aria-labelledby')).toBe('first-run-wizard-source-heading')
    expect(wrapper.text()).toContain('Where should the change happen?')
    expect(wrapper.text()).toContain('Pipeline job capabilities (least privilege)')
    expect(wrapper.text()).toContain('Read the repository')
    expect(wrapper.text()).toContain('Open a pull request')
    expect(wrapper.find('[data-testid="first-run-wizard-source-scopes"]').findAll('[data-testid="first-run-wizard-source-scope"]')).toHaveLength(6)
    expect(wrapper.find('[data-testid="first-run-wizard-source-token-scopes"]').text()).toContain('GitHub token scopes required to connect')
    const tokenScopes = wrapper.find('[data-testid="first-run-wizard-source-token-scopes"]').findAll('[data-testid="first-run-wizard-source-token-scope"]')
    expect(tokenScopes.map(item => item.text())).toEqual(['repo', 'read:org', 'contents:read', 'contents:write', 'pull_requests:write'])
    expect(wrapper.text()).toContain('This saves an organisation-visible connector named Onboarding GitHub')

    await wrapper.find('[data-testid="first-run-wizard-source-base-url"]').setValue('https://ghe.example.com/api/v3')
    await connectNew(wrapper)

    expect(postMock).toHaveBeenCalledWith('/api/v1/connectors', {
      body: {
        name: 'Onboarding GitHub',
        connector_type_id: 'github',
        credentials: SECRET_TOKEN,
        config_json: { base_url: 'https://ghe.example.com/api/v3' },
        workspace_id: 'ws-1',
        allowed_operations: [],
        visibility: 'org',
        tier: 'native',
      },
    })
    expect(getMock).toHaveBeenCalledWith('/api/v1/connectors/{connector_id}/health', { params: { path: { connector_id: 'conn-new' } } })
    expect(getMock).toHaveBeenCalledWith('/api/v1/connectors/{connector_id}/code-source', { params: { path: { connector_id: 'conn-new' } } })
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').text()).toContain('Onboarding GitHub')
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').text()).toContain('visible to your organisation')
    expect(wrapper.find('[data-testid="first-run-wizard-source-token"]').exists()).toBe(false)

    await pickFirstRepository(wrapper)
    expect(getMock).toHaveBeenCalledWith(
      '/api/v1/connectors/{connector_id}/code-source/branches',
      { params: { path: { connector_id: 'conn-new' }, query: { repository: 'repo', limit: 100, owner: 'octo' } } },
    )
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([{
      kind: 'forge',
      connectorId: 'conn-new',
      provider: 'github',
      connectorTypeId: 'github',
      repository: 'repo',
      owner: 'octo',
      ref: 'main',
      pullRequestNumber: null,
    }])
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([true])
    expect(JSON.stringify(wrapper.emitted())).not.toContain(SECRET_TOKEN)
    expect(wrapper.html()).not.toContain(SECRET_TOKEN)
  })

  it('shows a secret-free ask-admin state on a role refusal and clears the token', async () => {
    mockApi({ create: fail(403, 'Insufficient role') })
    const wrapper = mountStep()
    await settle()

    await connectNew(wrapper)

    const askAdmin = wrapper.find('[data-testid="first-run-wizard-source-ask-admin"]')
    expect(askAdmin.exists()).toBe(true)
    expect(askAdmin.attributes('role')).toBe('alert')
    expect(askAdmin.text()).toContain('administrator or operator')
    expect(askAdmin.text()).toContain('The token was not saved')
    expect(askAdmin.text()).not.toContain(SECRET_TOKEN)
    expect(wrapper.find('[data-testid="first-run-wizard-source-token"]').exists()).toBe(false)
    expect(JSON.stringify(wrapper.emitted())).not.toContain(SECRET_TOKEN)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
    expect(getMock).not.toHaveBeenCalledWith(expect.stringContaining('/health'), expect.anything())

    await wrapper.find('[data-testid="first-run-wizard-source-ask-admin-retry"]').trigger('click')
    await nextTick()
    const tokenInput = wrapper.find('[data-testid="first-run-wizard-source-token"]')
    expect(tokenInput.exists()).toBe(true)
    expect((tokenInput.element as HTMLInputElement).value).toBe('')
  })

  it('keeps the ask-admin state visible when the connector list failed and connect is refused', async () => {
    mockApi({
      connectors: fail(500, 'list down'),
      create: fail(403, 'Insufficient role'),
    })
    const wrapper = mountStep()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connectors-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').exists()).toBe(true)

    await connectNew(wrapper)

    const askAdmin = wrapper.find('[data-testid="first-run-wizard-source-ask-admin"]')
    expect(askAdmin.exists()).toBe(true)
    expect(askAdmin.text()).toContain('administrator or operator')
    expect(askAdmin.text()).not.toContain(SECRET_TOKEN)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').exists()).toBe(false)
  })

  it('shows a typed missing-scope error when the connection fails scope validation', async () => {
    mockApi({ create: fail(422, 'GitHub token is missing required OAuth scopes: repo') })
    const wrapper = mountStep()
    await settle()

    await connectNew(wrapper)

    const error = wrapper.find('[data-testid="first-run-wizard-source-connect-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('missing required scopes')
    expect(error.attributes('role')).toBe('alert')
    expect(error.text()).not.toContain(SECRET_TOKEN)
    expect(wrapper.find('[data-testid="first-run-wizard-source-token"]').exists()).toBe(true)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('requires an Azure DevOps organisation before connecting and sends it in config_json', async () => {
    mockApi({
      descriptor: ok(descriptor('azure_repos')),
      repositories: codeSourceList('azure_repos', []),
      create: created({ id: 'az-1', name: 'Onboarding Azure Repos', connector_type_id: 'azure_repos' }),
    })
    const wrapper = mountStep()
    await settle()

    const providerRadio = wrapper.find('[data-testid="first-run-wizard-source-provider-azure_repos"]')
    await providerRadio.setValue(true)
    await nextTick()

    expect(wrapper.find('[data-testid="first-run-wizard-source-organization"]').exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-source-token"]').setValue(SECRET_TOKEN)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect"]').attributes('disabled')).toBeDefined()
    await wrapper.find('[data-testid="first-run-wizard-source-organization"]').setValue('my-org')
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect"]').attributes('disabled')).toBeUndefined()
    await wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').trigger('submit')
    await settle()

    expect(postMock).toHaveBeenCalledWith('/api/v1/connectors', {
      body: {
        name: 'Onboarding Azure Repos',
        connector_type_id: 'azure_repos',
        credentials: SECRET_TOKEN,
        config_json: { organization: 'my-org' },
        workspace_id: 'ws-1',
        allowed_operations: [],
        visibility: 'org',
        tier: 'native',
      },
    })
  })

  it('offers explicit reuse of an org-visible connector and never auto-binds it', async () => {
    mockApi({
      connectors: ok({
        items: [
          connector(),
          connector({ id: 'conn-team', name: 'Team GitHub', visibility: 'team' }),
          connector({ id: 'conn-outdated', name: 'Old GitHub', status: 'disabled' }),
          connector({ id: 'conn-nokey', name: 'No key GitHub', has_credentials: false }),
          connector({ id: 'conn-slack', name: 'Slack', connector_type_id: 'slack' }),
        ],
        total: 5,
        page: 1,
        page_size: 100,
      }),
      repositories: codeSourceList('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }]),
    })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-connector-choice"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Use existing connector: GitHub org')
    expect(wrapper.text()).not.toContain('Team GitHub')
    expect(wrapper.text()).not.toContain('Old GitHub')
    expect(wrapper.text()).not.toContain('No key GitHub')
    expect(wrapper.text()).not.toContain('Slack')
    expect(getMock).not.toHaveBeenCalledWith(expect.stringContaining('/health'), expect.anything())
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([null])

    const existingRadio = wrapper.find('[data-testid="first-run-wizard-source-connector-choice"] input[value="existing:conn-1"]')
    expect(existingRadio.exists()).toBe(true)
    await existingRadio.trigger('change')
    await settle()

    expect(getMock).toHaveBeenCalledWith('/api/v1/connectors/{connector_id}/health', { params: { path: { connector_id: 'conn-1' } } })
    expect(getMock).toHaveBeenCalledWith('/api/v1/connectors/{connector_id}/code-source', { params: { path: { connector_id: 'conn-1' } } })
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').text()).toContain('GitHub org')
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').exists()).toBe(false)

    await pickFirstRepository(wrapper)
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([{
      kind: 'forge',
      connectorId: 'conn-1',
      provider: 'github',
      connectorTypeId: 'github',
      repository: 'repo',
      owner: 'octo',
      ref: 'main',
      pullRequestNumber: null,
    }])
  })

  it('shows a typed error with retry when reusing an existing connector fails its health check', async () => {
    mockApi({
      connectors: ok({ items: [connector()], total: 1, page: 1, page_size: 100 }),
      health: ok({ ok: false, detail: 'Missing scopes: repo, read:org' }),
    })
    const wrapper = mountStep()
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-source-connector-choice"] input[value="existing:conn-1"]').trigger('change')
    await settle()
    const error = wrapper.find('[data-testid="first-run-wizard-source-connection-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('missing required scopes')
    expect(wrapper.find('[data-testid="first-run-wizard-source-target"]').exists()).toBe(false)

    await wrapper.find('[data-testid="first-run-wizard-source-connection-retry"]').trigger('click')
    await settle()
    expect(getMock.mock.calls.filter(call => String(call[0]).endsWith('/health')).length).toBe(2)

    await wrapper.find('[data-testid="first-run-wizard-source-connection-change"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').exists()).toBe(true)
  })

  it('switches provider, uses native GitLab terms and lists merge requests for Review a PR', async () => {
    mockApi({
      descriptor: ok(descriptor('gitlab')),
      repositories: codeSourceList('gitlab', [{ id: 1, name: 'group/project', default_branch: 'main' }]),
      branches: codeSourceList('gitlab', [{ name: 'main', commit_sha: 'abc' }]),
      pullRequests: codeSourceList('gitlab', [{ number: 5, title: 'Ship it', target_branch: 'main', source_branch: 'feature' }]),
      create: created({ id: 'gl-1', name: 'Onboarding GitLab', connector_type_id: 'gitlab' }),
    })
    const wrapper = mountStep({ goal: 'review_pr' })
    await settle()

    expect(wrapper.text()).toContain('Post the review on a pull request')
    expect(wrapper.find('[data-testid="first-run-wizard-source-scopes"]').findAll('[data-testid="first-run-wizard-source-scope"]')).toHaveLength(1)
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    await nextTick()
    expect(wrapper.text()).toContain('GitLab access token')

    await connectNew(wrapper)
    await pickFirstRepository(wrapper)

    expect(wrapper.text()).toContain('Choose the project')
    expect(wrapper.text()).toContain('Merge request')
    expect(wrapper.text()).toContain('Post the approval on a merge request')
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([null])

    selectComponent(wrapper, 'first-run-wizard-source-pull-request').vm.$emit('update:modelValue', '5')
    await settle()
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([{
      kind: 'forge',
      connectorId: 'gl-1',
      provider: 'gitlab',
      connectorTypeId: 'gitlab',
      repository: 'group/project',
      owner: null,
      ref: 'main',
      pullRequestNumber: '5',
    }])
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([true])
  })

  it('resets the connection state when the provider changes', async () => {
    mockApi({
      connectors: ok({ items: [connector()], total: 1, page: 1, page_size: 100 }),
      health: ok({ ok: true, detail: 'octocat' }),
      repositories: codeSourceList('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }]),
    })
    const wrapper = mountStep()
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-source-connector-choice"] input[value="existing:conn-1"]').trigger('change')
    await settle()
    await pickFirstRepository(wrapper)
    expect(wrapper.find('[data-testid="first-run-wizard-source-target"]').exists()).toBe(true)

    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-source-target"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').exists()).toBe(false)
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([null])
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('shows an actionable error with retry when existing connections cannot be loaded', async () => {
    let calls = 0
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') {
        calls += 1
        return calls === 1 ? fail(500, 'boom') : ok({ items: [connector()], total: 1, page: 1, page_size: 100 })
      }
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-connectors-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-source-connectors-retry"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connectors-error"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('Use existing connector: GitHub org')
  })

  it('lets the user switch to a local workspace, select a folder and emits the local selection', async () => {
    mockApi({
      capability: workspaceCapability([
        { id: 'folder-1', name: 'App code', read_only: false, is_default: true, exists_on_disk: true },
      ]),
    })
    const wrapper = mountStep()
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-source-kind-local"]').setValue(true)
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-local"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-source-forge"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-local-meaning"]').text()).toContain('host machine')
    expect(getMock).toHaveBeenCalledWith('/api/v1/runners/workspaces/capability')
    expect(wrapper.find('[data-testid="first-run-wizard-source-local-required"]').exists()).toBe(true)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])

    await wrapper.find('[data-testid="workspace-folder-option"]').setValue(true)
    await settle()

    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([{
      kind: 'local',
      workspaceFolderId: 'folder-1',
      readOnly: false,
      folderName: 'App code',
    }])
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([true])
    expect(wrapper.text()).not.toContain('/home/')
  })

  it('clears stale forge state when switching to local and back to forge', async () => {
    mockApi({
      repositories: codeSourceList('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }]),
      capability: workspaceCapability([
        { id: 'folder-1', name: 'App code', read_only: false, is_default: true, exists_on_disk: true },
      ]),
    })
    const wrapper = mountStep()
    await settle()
    await connectNew(wrapper)
    await pickFirstRepository(wrapper)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([true])

    await wrapper.find('[data-testid="first-run-wizard-source-kind-local"]').setValue(true)
    await settle()
    await wrapper.find('[data-testid="workspace-folder-option"]').setValue(true)
    await settle()
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([true])

    await wrapper.find('[data-testid="first-run-wizard-source-kind-forge"]').setValue(true)
    await settle()
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([null])
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('does not emit a local selection when the folder is read-only and unsupported', async () => {
    mockApi({
      capability: workspaceCapability([
        { id: 'folder-ro', name: 'Reference', read_only: true, is_default: false, exists_on_disk: true },
      ]),
    })
    const wrapper = mountStep({
      initialSelection: { kind: 'local', workspaceFolderId: 'folder-ro', readOnly: true, folderName: 'Reference' },
    })
    await settle()

    expect(wrapper.find('[data-testid="workspace-folder-readonly-warning"]').exists()).toBe(true)
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([null])
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('withdraws readiness when the goal switches to Review a PR without a PR number and keeps a target on the same connector', async () => {
    mockApi({
      repositories: codeSourceList('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }]),
    })
    const wrapper = mountStep()
    await settle()
    await connectNew(wrapper)
    await pickFirstRepository(wrapper)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([true])

    await wrapper.setProps({ goal: 'review_pr' })
    await settle()
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([null])
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])

    const connection = wrapper.findComponent(SourceForgeConnection)
    const payload = {
      connectorId: 'conn-new',
      provider: 'github' as const,
      connectorName: 'Onboarding GitHub',
      capabilities: descriptorCapabilities('github'),
      terminology: terminologyFor('github'),
    }
    connection.vm.$emit('connected', payload)
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-source-target"]').exists()).toBe(true)
  })

  it('surfaces descriptor failures as typed errors', async () => {
    mockApi({ connectors: existingConnectors(), descriptor: fail(403, 'no_access: denied') })
    let wrapper = mountStep()
    await settle()
    await chooseExisting(wrapper)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').text()).toContain('cannot access')
    wrapper.unmount()

    getMock.mockReset()
    postMock.mockReset()
    mockApi({ connectors: existingConnectors(), descriptor: ok({ ...descriptor(), provider: 'local' }) })
    wrapper = mountStep()
    await settle()
    await chooseExisting(wrapper)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').text()).toContain('does not support')
    wrapper.unmount()

    getMock.mockReset()
    postMock.mockReset()
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return existingConnectors()
      if (url.endsWith('/health')) return ok({ ok: true, detail: 'octocat' })
      if (url.endsWith('/code-source')) throw new Error('descriptor down')
      return { data: null, error: undefined, response: { status: 200 } }
    })
    wrapper = mountStep()
    await settle()
    await chooseExisting(wrapper)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').text()).toContain('forge request failed')
    wrapper.unmount()

    getMock.mockReset()
    postMock.mockReset()
    mockApi({ connectors: existingConnectors(), descriptor: fail(404, 'not_found: connector missing') })
    wrapper = mountStep()
    await settle()
    await chooseExisting(wrapper)
    const notFoundError = wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').text()
    expect(notFoundError).toContain('connector could not be found')
    expect(notFoundError).not.toContain('repository, branch or pull request')
  })

  it('maps health-check API errors and thrown health checks to typed errors', async () => {
    mockApi({ connectors: existingConnectors(), health: fail(403, 'missing_scope: lacks scope') })
    let wrapper = mountStep()
    await settle()
    await chooseExisting(wrapper)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').text()).toContain('missing required scopes')
    wrapper.unmount()

    getMock.mockReset()
    postMock.mockReset()
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return existingConnectors()
      if (url.endsWith('/health')) throw new Error('health down')
      return { data: null, error: undefined, response: { status: 200 } }
    })
    wrapper = mountStep()
    await settle()
    await chooseExisting(wrapper)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').text()).toContain('forge request failed')
  })

  it('retries a failed connect action and treats a thrown role refusal as ask-admin', async () => {
    mockApi({ connectors: ok({ items: [], total: 0, page: 1, page_size: 100 }) })
    postMock.mockRejectedValueOnce(new Error('network down'))
    const wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-token"]').setValue(SECRET_TOKEN)
    await wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').trigger('submit')
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-error"]').text()).toContain('forge request failed')
    postMock.mockRejectedValueOnce(Object.assign(new Error('Forbidden'), { status: 403, detail: 'Forbidden' }))
    await wrapper.find('[data-testid="first-run-wizard-source-connect-retry"]').trigger('click')
    await settle()

    expect(postMock).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-testid="first-run-wizard-source-ask-admin"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-source-token"]').exists()).toBe(false)
  })

  it('ignores an empty-credential submit request and reports a connector-list rejection', async () => {
    mockApi({ connectors: ok({ items: [], total: 0, page: 1, page_size: 100 }) })
    let wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').trigger('submit')
    await settle()
    expect(postMock).not.toHaveBeenCalled()
    wrapper.unmount()

    getMock.mockReset()
    postMock.mockReset()
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') throw new Error('list down')
      return { data: null, error: undefined, response: { status: 200 } }
    })
    wrapper = mountStep()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connectors-error"]').exists()).toBe(true)
  })

  it('switches back to a new connection, shows provider-specific fields and falls back to the connector id', async () => {
    mockApi({
      connectors: existingConnectors([connector(), connector({ id: 'conn-2', name: 'Second' })]),
      health: ok({ ok: true, detail: 'octocat' }),
      repositories: codeSourceList('github', []),
    })
    const wrapper = mountStep()
    await settle()
    await chooseExisting(wrapper)
    await wrapper.find('[data-testid="first-run-wizard-source-connector-choice"] input[value="new"]').trigger('change')
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').exists()).toBe(true)

    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitea"]').setValue(true)
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-source-base-url"]').attributes('placeholder')).toBe('https://codeberg.org')
    await wrapper.find('[data-testid="first-run-wizard-source-provider-bitbucket"]').setValue(true)
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-source-base-url"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-organization"]').exists()).toBe(false)

    await wrapper.find('[data-testid="first-run-wizard-source-provider-github"]').setValue(true)
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').exists()).toBe(true)
  })

  it('ignores stale health, descriptor and create responses after a provider switch', async () => {
    const healthPending = deferred<{ data: unknown; error: undefined; response: { status: number } }>()
    mockApi({ connectors: existingConnectors() })
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return existingConnectors()
      if (url.endsWith('/health')) return healthPending.promise
      return { data: null, error: undefined, response: { status: 200 } }
    })
    let wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-connector-choice"] input[value="existing:conn-1"]').trigger('change')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    healthPending.resolve(ok({ ok: true, detail: 'octocat' }))
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').exists()).toBe(false)
    wrapper.unmount()

    const descriptorPending = deferred<{ data: unknown; error: undefined; response: { status: number } }>()
    getMock.mockReset()
    postMock.mockReset()
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return existingConnectors()
      if (url.endsWith('/health')) return ok({ ok: true, detail: 'octocat' })
      if (url.endsWith('/code-source')) return descriptorPending.promise
      return { data: null, error: undefined, response: { status: 200 } }
    })
    wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-connector-choice"] input[value="existing:conn-1"]').trigger('change')
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    descriptorPending.resolve(ok(descriptor()))
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').exists()).toBe(false)
    wrapper.unmount()

    const postPending = deferred<{ data: unknown; error: undefined; response: { status: number } }>()
    getMock.mockReset()
    postMock.mockReset()
    mockApi({ connectors: ok({ items: [], total: 0, page: 1, page_size: 100 }) })
    postMock.mockImplementation(() => postPending.promise)
    wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-token"]').setValue(SECRET_TOKEN)
    await wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').trigger('submit')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    postPending.resolve(created({ id: 'late', name: 'Late', connector_type_id: 'github' }))
    await settle()
    expect(getMock.mock.calls.some(call => String(call[0]).endsWith('/health'))).toBe(false)
  })

  it('surfaces the connector id when a chosen existing connector is missing from the list', async () => {
    mockApi({
      connectors: existingConnectors(),
      health: ok({ ok: true, detail: 'octocat' }),
      descriptor: ok(descriptor()),
      repositories: codeSourceList('github', []),
    })
    const wrapper = mountStep()
    await settle()
    const groups = wrapper.findAllComponents(RadioGroup)
    expect(groups.length).toBe(3)
    const connectorRadio = groups[2] as unknown as { vm: { $emit: (event: string, value: unknown) => void } }
    connectorRadio.vm.$emit('update:modelValue', 'existing:ghost')
    await settle()
    expect(getMock).toHaveBeenCalledWith('/api/v1/connectors/{connector_id}/health', { params: { path: { connector_id: 'ghost' } } })
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').text()).toContain('ghost')
  })

  it('tolerates missing connector list arrays and default status/visibility values', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return ok({})
      return { data: null, error: undefined, response: { status: 200 } }
    })
    let wrapper = mountStep()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').exists()).toBe(true)
    wrapper.unmount()

    getMock.mockReset()
    postMock.mockReset()
    mockApi({
      connectors: ok({
        items: [{ id: 'conn-null', name: 'Null defaults', connector_type_id: 'github', has_credentials: true }],
        total: 1,
        page: 1,
        page_size: 100,
      }),
    })
    wrapper = mountStep()
    await settle()
    expect(wrapper.text()).toContain('Use existing connector: Null defaults')
  })

  it('does not bind a restored connector id that is no longer in the org-visible list', async () => {
    mockApi({ connectors: ok({ items: [], total: 0, page: 1, page_size: 100 }) })
    const wrapper = mountStep({
      initialSelection: {
        kind: 'forge',
        connectorId: 'ghost',
        provider: 'github',
        connectorTypeId: 'github',
        repository: 'repo',
        owner: 'octo',
        ref: 'main',
        pullRequestNumber: null,
      },
    })
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-source-target"]').exists()).toBe(false)
    expect(getMock).not.toHaveBeenCalledWith(expect.stringContaining('/health'), expect.anything())
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([null])
  })

  it('ignores thrown descriptor, health and create errors that arrive after a provider switch', async () => {
    const descriptorPending = deferred<never>()
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return existingConnectors()
      if (url.endsWith('/health')) return ok({ ok: true, detail: 'octocat' })
      if (url.endsWith('/code-source')) return descriptorPending.promise
      return { data: null, error: undefined, response: { status: 200 } }
    })
    let wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-connector-choice"] input[value="existing:conn-1"]').trigger('change')
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    descriptorPending.reject(new Error('late descriptor failure'))
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').exists()).toBe(false)
    wrapper.unmount()

    const healthPending = deferred<never>()
    getMock.mockReset()
    postMock.mockReset()
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return existingConnectors()
      if (url.endsWith('/health')) return healthPending.promise
      return { data: null, error: undefined, response: { status: 200 } }
    })
    wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-connector-choice"] input[value="existing:conn-1"]').trigger('change')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    healthPending.reject(new Error('late health failure'))
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').exists()).toBe(false)
    wrapper.unmount()

    const postPending = deferred<never>()
    getMock.mockReset()
    postMock.mockReset()
    mockApi({ connectors: ok({ items: [], total: 0, page: 1, page_size: 100 }) })
    postMock.mockImplementation(() => postPending.promise)
    wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-token"]').setValue(SECRET_TOKEN)
    await wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').trigger('submit')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    postPending.reject(new Error('late create failure'))
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-ask-admin"]').exists()).toBe(false)
  })

  it('restores an initial forge selection through the connector, target and ref', async () => {
    mockApi({
      connectors: ok({ items: [connector()], total: 1, page: 1, page_size: 100 }),
      health: ok({ ok: true, detail: 'octocat' }),
      repositories: codeSourceList('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }]),
      branches: codeSourceList('github', [{ name: 'release', commit_sha: 'abc' }]),
    })
    const wrapper = mountStep({
      initialSelection: {
        kind: 'forge',
        connectorId: 'conn-1',
        provider: 'github',
        connectorTypeId: 'github',
        repository: 'repo',
        owner: 'octo',
        ref: 'release',
        pullRequestNumber: null,
      },
    })
    await settle()

    expect(getMock).toHaveBeenCalledWith('/api/v1/connectors/{connector_id}/health', { params: { path: { connector_id: 'conn-1' } } })
    expect(wrapper.find('[data-testid="first-run-wizard-source-manual-ref"]').exists()).toBe(true)
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([{
      kind: 'forge',
      connectorId: 'conn-1',
      provider: 'github',
      connectorTypeId: 'github',
      repository: 'repo',
      owner: 'octo',
      ref: 'release',
      pullRequestNumber: null,
    }])
  })

  it('keeps a restored selection pending while the connector list fails and restores it on retry', async () => {
    let listCalls = 0
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') {
        listCalls += 1
        return listCalls === 1
          ? fail(500, 'list down')
          : ok({ items: [connector()], total: 1, page: 1, page_size: 100 })
      }
      if (url === '/api/v1/runners/workspaces/capability') return workspaceCapability()
      if (url.endsWith('/health')) return ok({ ok: true, detail: 'octocat' })
      if (url.endsWith('/code-source')) return ok(descriptor('github'))
      if (url.endsWith('/code-source/repositories')) return codeSourceList('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }])
      if (url.endsWith('/code-source/branches')) return codeSourceList('github', [{ name: 'release', commit_sha: 'abc' }])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const restored = {
      kind: 'forge' as const,
      connectorId: 'conn-1',
      provider: 'github' as const,
      connectorTypeId: 'github',
      repository: 'repo',
      owner: 'octo',
      ref: 'release',
      pullRequestNumber: null,
    }
    const wrapper = mountStep({ initialSelection: restored })
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-connectors-error"]').exists()).toBe(true)
    const selections = wrapper.emitted('update:selection') ?? []
    expect(selections.some(args => args[0] === null)).toBe(false)

    await wrapper.find('[data-testid="first-run-wizard-source-connectors-retry"]').trigger('click')
    await settle()

    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([restored])
  })

  it('does not emit null when restore settles after a target selection already resolved', async () => {
    const connectorsPending = deferred<{ data: unknown; error: undefined; response: { status: number } }>()
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return connectorsPending.promise
      if (url.endsWith('/health')) return ok({ ok: true, detail: 'octocat' })
      if (url.endsWith('/code-source')) return ok(descriptor('github'))
      return ok(null)
    })
    const restored = {
      kind: 'forge' as const,
      connectorId: 'conn-1',
      provider: 'github' as const,
      connectorTypeId: 'github',
      repository: 'repo',
      owner: 'octo',
      ref: 'release',
      pullRequestNumber: null,
    }
    const wrapper = mountStep({ initialSelection: restored })
    await nextTick()

    const connection = wrapper.findComponent(SourceForgeConnection)
    connection.vm.$emit('connected', {
      connectorId: 'conn-1',
      provider: 'github',
      connectorName: 'Onboarding GitHub',
      capabilities: descriptorCapabilities('github'),
      terminology: terminologyFor('github'),
    })
    await nextTick()
    wrapper.findComponent(SourceForgeTargetPicker).vm.$emit('update:value', {
      owner: 'octo',
      repository: 'repo',
      ref: 'release',
      pullRequestNumber: null,
    })
    connection.vm.$emit('restore-settled')
    await settle()

    const selections = wrapper.emitted('update:selection') ?? []
    expect(selections.some(args => args[0] === null)).toBe(false)
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([restored])
    wrapper.unmount()
  })

  it('keeps a restored local selection pending while the capability load fails and restores it on retry', async () => {
    let capabilityCalls = 0
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/runners/workspaces/capability') {
        capabilityCalls += 1
        if (capabilityCalls === 1) throw new Error('network down')
        return workspaceCapability([
          { id: 'folder-1', name: 'App code', read_only: false, is_default: true, exists_on_disk: true },
        ])
      }
      return ok({ items: [], total: 0, page: 1, page_size: 100 })
    })
    const restored = {
      kind: 'local' as const,
      workspaceFolderId: 'folder-1',
      readOnly: false,
      folderName: 'App code',
    }
    const wrapper = mountStep({ initialSelection: restored })
    await settle()

    expect(wrapper.find('[data-testid="workspace-folder-load-error"]').exists()).toBe(true)
    const selections = wrapper.emitted('update:selection') ?? []
    expect(selections.some(args => args[0] === null)).toBe(false)

    await wrapper.find('[data-testid="workspace-folder-retry"]').trigger('click')
    await settle()

    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([restored])
  })

  it('renders connection failure feedback with Change while the initial connector list failed', async () => {
    mockApi({
      connectors: fail(500, 'list down'),
      health: ok({ ok: false, detail: 'Invalid or expired GitHub token (HTTP 401)' }),
    })
    // Cleanup of the rejected connector also fails, so the connection failure
    // feedback and its Change action must stay visible instead of falling back
    // to the connect form.
    deleteMock.mockImplementation(async () => fail(500, 'delete down'))
    const wrapper = mountStep()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connectors-error"]').exists()).toBe(true)

    await connectNew(wrapper)

    expect(postMock).toHaveBeenCalledTimes(1)
    expect(getMock).toHaveBeenCalledWith('/api/v1/connectors/{connector_id}/health', {
      params: { path: { connector_id: 'conn-new' } },
    })
    expect(deleteMock).toHaveBeenCalledTimes(1)
    expect(deleteMock).toHaveBeenCalledWith('/api/v1/connectors/{connector_id}', {
      params: { path: { connector_id: 'conn-new' } },
    })
    expect(patchMock).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connectors-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').exists()).toBe(false)
    const connectionError = wrapper.find('[data-testid="first-run-wizard-source-connection-error"]')
    expect(connectionError.exists()).toBe(true)
    expect(connectionError.text()).toContain('rejected these credentials')
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-retry"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-change"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connectors-retry"]').exists()).toBe(true)

    await wrapper.find('[data-testid="first-run-wizard-source-connection-change"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-retry"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connectors-error"]').exists()).toBe(true)
  })

  it('shows the connected notice while the initial connector list failed', async () => {
    mockApi({ connectors: fail(500, 'list down') })
    const wrapper = mountStep()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connectors-error"]').exists()).toBe(true)

    await connectNew(wrapper)

    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').text()).toContain('Onboarding GitHub')
  })

  it('discards the created connector when its post-create health check fails and retries with the corrected token', async () => {
    let healthCalls = 0
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return ok({ items: [], total: 0, page: 1, page_size: 100 })
      if (url === '/api/v1/runners/workspaces/capability') return workspaceCapability()
      if (url.endsWith('/health')) {
        healthCalls += 1
        if (healthCalls === 1) return ok({ ok: false, detail: 'Invalid or expired GitLab token (HTTP 401)' })
        return ok({ ok: true, detail: 'octocat' })
      }
      if (url.endsWith('/code-source')) return ok(descriptor('gitlab'))
      if (url.endsWith('/code-source/repositories')) return codeSourceList('gitlab', [{ id: 1, name: 'group/project', default_branch: 'main' }])
      if (url.endsWith('/code-source/branches')) return codeSourceList('gitlab', [{ name: 'main', commit_sha: 'abc' }])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    postMock
      .mockImplementationOnce(async () => created({ id: 'conn-new', name: 'Onboarding GitLab', connector_type_id: 'gitlab' }))
      .mockImplementationOnce(async () => created({ id: 'conn-new-2', name: 'Onboarding GitLab', connector_type_id: 'gitlab' }))
    deleteMock.mockImplementation(async () => ({ data: undefined, error: undefined, response: { status: 204 } }))
    const wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    await nextTick()

    await connectNew(wrapper, 'glpat-wrong')
    expect(postMock).toHaveBeenCalledTimes(1)
    expect(deleteMock).toHaveBeenCalledWith('/api/v1/connectors/{connector_id}', {
      params: { path: { connector_id: 'conn-new' } },
    })
    expect(patchMock).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-error"]').text()).toContain('rejected these credentials')
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').exists()).toBe(true)

    await connectNew(wrapper, 'glpat-corrected')

    expect(postMock).toHaveBeenCalledTimes(2)
    expect(postMock).toHaveBeenLastCalledWith('/api/v1/connectors', {
      body: {
        name: 'Onboarding GitLab',
        connector_type_id: 'gitlab',
        credentials: 'glpat-corrected',
        config_json: {},
        workspace_id: 'ws-1',
        allowed_operations: [],
        visibility: 'org',
        tier: 'native',
      },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').text()).toContain('Onboarding GitLab')
    await pickFirstRepository(wrapper)
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([{
      kind: 'forge',
      connectorId: 'conn-new-2',
      provider: 'gitlab',
      connectorTypeId: 'gitlab',
      repository: 'group/project',
      owner: null,
      ref: 'main',
      pullRequestNumber: null,
    }])
  })

  it('retries a post-create failure from the connect form without a silent no-op', async () => {
    let healthCalls = 0
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return ok({ items: [], total: 0, page: 1, page_size: 100 })
      if (url === '/api/v1/runners/workspaces/capability') return workspaceCapability()
      if (url.endsWith('/health')) {
        healthCalls += 1
        if (healthCalls === 1) return ok({ ok: false, detail: 'Invalid or expired GitLab token (HTTP 401)' })
        return ok({ ok: true, detail: 'octocat' })
      }
      if (url.endsWith('/code-source')) return ok(descriptor('gitlab'))
      if (url.endsWith('/code-source/repositories')) return codeSourceList('gitlab', [{ id: 1, name: 'group/project', default_branch: 'main' }])
      if (url.endsWith('/code-source/branches')) return codeSourceList('gitlab', [{ name: 'main', commit_sha: 'abc' }])
      return { data: null, error: undefined, response: { status: 200 } }
    })
    postMock
      .mockImplementationOnce(async () => created({ id: 'conn-new', name: 'Onboarding GitLab', connector_type_id: 'gitlab' }))
      .mockImplementationOnce(async () => created({ id: 'conn-new-2', name: 'Onboarding GitLab', connector_type_id: 'gitlab' }))
    deleteMock.mockImplementation(async () => ({ data: undefined, error: undefined, response: { status: 204 } }))
    const wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    await nextTick()

    await connectNew(wrapper, 'glpat-wrong')
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-error"]').exists()).toBe(true)
    expect((wrapper.find('[data-testid="first-run-wizard-source-token"]').element as HTMLInputElement).value).toBe('glpat-wrong')

    await wrapper.find('[data-testid="first-run-wizard-source-connect-retry"]').trigger('click')
    await settle()

    expect(postMock).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').text()).toContain('Onboarding GitLab')
  })

  it('suppresses retry and change while unverified cleanup is in flight so cleanup cannot delete a verified connector', async () => {
    let healthCalls = 0
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return ok({ items: [], total: 0, page: 1, page_size: 100 })
      if (url === '/api/v1/runners/workspaces/capability') return workspaceCapability()
      if (url.endsWith('/health')) {
        healthCalls += 1
        return ok({ ok: false, detail: 'Invalid or expired GitHub token (HTTP 401)' })
      }
      return { data: null, error: undefined, response: { status: 200 } }
    })
    postMock.mockImplementation(async () => created({ id: 'conn-new', name: 'Onboarding GitHub', connector_type_id: 'github' }))
    const deletePending = deferred<{ data: undefined; error: undefined; response: { status: number } }>()
    deleteMock.mockImplementation(() => deletePending.promise)
    const wrapper = mountStep()
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-source-token"]').setValue(SECRET_TOKEN)
    await wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').trigger('submit')
    await settle()

    expect(deleteMock).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-retry"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-change"]').exists()).toBe(false)
    expect(healthCalls).toBe(1)

    deletePending.resolve({ data: undefined, error: undefined, response: { status: 204 } })
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-error"]').exists()).toBe(true)
  })

  it('cleans up a connector created by a superseded POST', async () => {
    const postPending = deferred<{ data: unknown; error: undefined; response: { status: number } }>()
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return ok({ items: [], total: 0, page: 1, page_size: 100 })
      if (url === '/api/v1/runners/workspaces/capability') return workspaceCapability()
      return { data: null, error: undefined, response: { status: 200 } }
    })
    postMock.mockImplementationOnce(() => postPending.promise)
    deleteMock.mockImplementation(async () => ({ data: undefined, error: undefined, response: { status: 204 } }))
    const wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-token"]').setValue(SECRET_TOKEN)
    await wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').trigger('submit')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    await nextTick()

    postPending.resolve(created({ id: 'conn-orphan', name: 'Onboarding GitHub', connector_type_id: 'github' }))
    await settle()

    expect(deleteMock).toHaveBeenCalledTimes(1)
    expect(deleteMock).toHaveBeenCalledWith('/api/v1/connectors/{connector_id}', {
      params: { path: { connector_id: 'conn-orphan' } },
    })
  })

  it('records a superseded POST connector for PATCH rotation when cleanup delete fails', async () => {
    const postPending = deferred<{ data: unknown; error: undefined; response: { status: number } }>()
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return ok({ items: [], total: 0, page: 1, page_size: 100 })
      if (url === '/api/v1/runners/workspaces/capability') return workspaceCapability()
      if (url.endsWith('/health')) return ok({ ok: true, detail: 'octocat' })
      if (url.endsWith('/code-source')) return ok(descriptor('github'))
      return { data: null, error: undefined, response: { status: 200 } }
    })
    postMock.mockImplementationOnce(() => postPending.promise)
    deleteMock.mockImplementation(async () => fail(500, 'delete down'))
    patchMock.mockImplementation(async () => ok({ id: 'conn-orphan', name: 'Onboarding GitHub', connector_type_id: 'github' }))
    const wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-token"]').setValue(SECRET_TOKEN)
    await wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').trigger('submit')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    await nextTick()

    postPending.resolve(created({ id: 'conn-orphan', name: 'Onboarding GitHub', connector_type_id: 'github' }))
    await settle()
    expect(deleteMock).toHaveBeenCalledTimes(1)

    await wrapper.find('[data-testid="first-run-wizard-source-provider-github"]').setValue(true)
    await nextTick()
    await connectNew(wrapper, 'ghp_corrected')

    expect(patchMock).toHaveBeenCalledTimes(1)
    expect(patchMock).toHaveBeenCalledWith('/api/v1/connectors/{connector_id}', {
      params: { path: { connector_id: 'conn-orphan' } },
      body: { credentials: 'ghp_corrected', config_json: {} },
    })
    expect(postMock).toHaveBeenCalledTimes(1)
  })

  it('rotates the created connector credentials when cleanup delete fails and a fresh POST would collide', async () => {
    let healthCalls = 0
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return ok({ items: [], total: 0, page: 1, page_size: 100 })
      if (url === '/api/v1/runners/workspaces/capability') return workspaceCapability()
      if (url.endsWith('/health')) {
        healthCalls += 1
        if (healthCalls === 1) return ok({ ok: false, detail: 'Invalid or expired GitLab token (HTTP 401)' })
        return ok({ ok: true, detail: 'octocat' })
      }
      if (url.endsWith('/code-source')) return ok(descriptor('gitlab'))
      return { data: null, error: undefined, response: { status: 200 } }
    })
    postMock.mockImplementation(async () => created({ id: 'conn-new', name: 'Onboarding GitLab', connector_type_id: 'gitlab' }))
    deleteMock.mockImplementation(async () => fail(500, 'delete down'))
    patchMock.mockImplementation(async () => ok({ id: 'conn-new', name: 'Onboarding GitLab', connector_type_id: 'gitlab' }))
    const wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    await nextTick()

    await connectNew(wrapper, 'glpat-wrong')
    expect(deleteMock).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').exists()).toBe(true)

    await wrapper.find('[data-testid="first-run-wizard-source-connection-change"]').trigger('click')
    await nextTick()
    await connectNew(wrapper, 'glpat-corrected')

    expect(postMock).toHaveBeenCalledTimes(1)
    expect(patchMock).toHaveBeenCalledTimes(1)
    expect(patchMock).toHaveBeenCalledWith('/api/v1/connectors/{connector_id}', {
      params: { path: { connector_id: 'conn-new' } },
      body: {
        credentials: 'glpat-corrected',
        config_json: {},
      },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').text()).toContain('Onboarding GitLab')
  })

  it('classifies a 409 connector name collision as already_exists', async () => {
    mockApi({
      connectors: ok({ items: [], total: 0, page: 1, page_size: 100 }),
      create: fail(409, 'Connector cannot be created — a constraint violation occurred (e.g. duplicate name or invalid reference).'),
    })
    const wrapper = mountStep()
    await settle()

    await connectNew(wrapper)

    const error = wrapper.find('[data-testid="first-run-wizard-source-connect-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('already exists')
    expect(postMock).toHaveBeenCalledTimes(1)
    expect(patchMock).not.toHaveBeenCalled()
  })

  it('preserves a restored selection when a binding parent writes emitted values back and across a remount', async () => {
    mockApi({
      connectors: ok({ items: [connector()], total: 1, page: 1, page_size: 100 }),
      health: ok({ ok: true, detail: 'octocat' }),
      repositories: codeSourceList('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }]),
      branches: codeSourceList('github', [{ name: 'release', commit_sha: 'abc' }]),
    })
    const restored = {
      kind: 'forge' as const,
      connectorId: 'conn-1',
      provider: 'github' as const,
      connectorTypeId: 'github',
      repository: 'repo',
      owner: 'octo',
      ref: 'release',
      pullRequestNumber: null,
    }
    const Host = defineComponent({
      components: { OnboardingSourceStep },
      setup() {
        const selection = ref<Record<string, unknown> | null>({ ...restored })
        const ready = ref(false)
        const show = ref(true)
        return { selection, ready, show }
      },
      template: `
        <div>
          <button type="button" data-testid="host-remount" @click="show = !show">toggle</button>
          <OnboardingSourceStep
            v-if="show"
            :initial-selection="selection"
            @update:selection="selection = $event"
            @update:ready="ready = $event"
          />
        </div>
      `,
    })
    const wrapper = mount(Host)
    await settle()

    expect(wrapper.vm.selection).toEqual(restored)
    expect(wrapper.vm.ready).toBe(true)
    const step = wrapper.findComponent(OnboardingSourceStep)
    const emittedNull = (step.emitted('update:selection') ?? []).some(args => args[0] === null)
    expect(emittedNull).toBe(false)
    expect((wrapper.find('[data-testid="first-run-wizard-source-manual-owner"]').element as HTMLInputElement).value).toBe('octo')
    expect((wrapper.find('[data-testid="first-run-wizard-source-manual-ref"]').element as HTMLInputElement).value).toBe('release')

    await wrapper.find('[data-testid="host-remount"]').trigger('click')
    await nextTick()
    expect(wrapper.findComponent(OnboardingSourceStep).exists()).toBe(false)
    await wrapper.find('[data-testid="host-remount"]').trigger('click')
    await settle()

    expect(wrapper.vm.selection).toEqual(restored)
    expect(wrapper.vm.ready).toBe(true)
    expect((wrapper.find('[data-testid="first-run-wizard-source-manual-owner"]').element as HTMLInputElement).value).toBe('octo')
  })

  it('keeps restoring from the captured initial selection when the parent clears the prop', async () => {
    mockApi({
      connectors: ok({ items: [connector()], total: 1, page: 1, page_size: 100 }),
      health: ok({ ok: true, detail: 'octocat' }),
      repositories: codeSourceList('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }]),
      branches: codeSourceList('github', [{ name: 'release', commit_sha: 'abc' }]),
    })
    const wrapper = mountStep({
      initialSelection: {
        kind: 'forge',
        connectorId: 'conn-1',
        provider: 'github',
        connectorTypeId: 'github',
        repository: 'repo',
        owner: 'octo',
        ref: 'release',
        pullRequestNumber: null,
      },
    })
    await wrapper.setProps({ initialSelection: null })
    await settle()

    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([{
      kind: 'forge',
      connectorId: 'conn-1',
      provider: 'github',
      connectorTypeId: 'github',
      repository: 'repo',
      owner: 'octo',
      ref: 'release',
      pullRequestNumber: null,
    }])
  })

  it('shows an unsupported-capability state for Azure Repos on Review a PR and never emits a selection', async () => {
    mockApi({
      descriptor: ok(descriptor('azure_repos')),
      repositories: codeSourceList('azure_repos', []),
      create: created({ id: 'az-1', name: 'Onboarding Azure Repos', connector_type_id: 'azure_repos' }),
    })
    const wrapper = mountStep({ goal: 'review_pr' })
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-source-provider-azure_repos"]').setValue(true)
    await nextTick()

    const unsupported = wrapper.find('[data-testid="first-run-wizard-source-unsupported"]')
    expect(unsupported.exists()).toBe(true)
    expect(unsupported.text()).toContain('Azure Repos')
    expect(unsupported.text()).toContain('Review a PR')
    expect(unsupported.text()).not.toContain('post_pull_request_review')
    expect(wrapper.find('[data-testid="first-run-wizard-source-scopes"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-target"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-pull-request"]').exists()).toBe(false)
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([null])
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('gates on descriptor capabilities and carries descriptor terminology into the target picker', async () => {
    mockApi({
      connectors: ok({ items: [], total: 0, page: 1, page_size: 100 }),
      descriptor: ok({
        provider: 'github',
        capabilities: descriptorCapabilities('github').filter(capability => capability !== 'post_pull_request_review'),
        terminology: { repository: 'project', pull_request: 'merge request', review: 'approval' },
      }),
      repositories: codeSourceList('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }]),
      pullRequests: codeSourceList('github', [{ number: 7, title: 'Fix', target_branch: 'main' }]),
    })
    const wrapper = mountStep({ goal: 'review_pr' })
    await settle()

    await connectNew(wrapper)

    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').exists()).toBe(true)
    const unsupported = wrapper.find('[data-testid="first-run-wizard-source-unsupported"]')
    expect(unsupported.exists()).toBe(true)
    expect(unsupported.text()).toContain('GitHub')
    expect(unsupported.text()).toContain('Review a PR')
    expect(unsupported.text()).not.toContain('post_pull_request_review')
    expect(wrapper.find('[data-testid="first-run-wizard-source-target"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-pull-request"]').exists()).toBe(false)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([null])
  })

  it('uses descriptor terminology for the picker and scope labels once connected', async () => {
    mockApi({
      connectors: ok({ items: [], total: 0, page: 1, page_size: 100 }),
      descriptor: ok({
        provider: 'github',
        capabilities: descriptorCapabilities('github'),
        terminology: { repository: 'project', pull_request: 'merge request', review: 'approval' },
      }),
      repositories: codeSourceList('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }]),
    })
    const wrapper = mountStep({ goal: 'review_pr' })
    await settle()

    expect(wrapper.text()).toContain('Post the review on a pull request')
    await connectNew(wrapper)
    await pickFirstRepository(wrapper)

    expect(wrapper.text()).toContain('Choose the project')
    expect(wrapper.text()).toContain('Merge request')
    expect(wrapper.text()).toContain('Post the approval on a merge request')
  })

  it('keeps a provider rotation target when another provider connector is created in between', async () => {
    let healthCalls = 0
    getMock.mockImplementation(async (url: string, options?: { params?: { path?: { connector_id?: string } } }) => {
      if (url === '/api/v1/connectors') return ok({ items: [], total: 0, page: 1, page_size: 100 })
      if (url === '/api/v1/runners/workspaces/capability') return workspaceCapability()
      if (url.endsWith('/health')) {
        healthCalls += 1
        if (healthCalls === 1) return ok({ ok: false, detail: 'Invalid or expired GitHub token (HTTP 401)' })
        return ok({ ok: true, detail: 'octocat' })
      }
      if (url.endsWith('/code-source')) {
        const connectorId = options?.params?.path?.connector_id
        return ok(descriptor(connectorId === 'conn-gl' ? 'gitlab' : 'github'))
      }
      return { data: null, error: undefined, response: { status: 200 } }
    })
    postMock
      .mockImplementationOnce(async () => created({ id: 'conn-gh', name: 'Onboarding GitHub', connector_type_id: 'github' }))
      .mockImplementationOnce(async () => created({ id: 'conn-gl', name: 'Onboarding GitLab', connector_type_id: 'gitlab' }))
    deleteMock.mockImplementation(async () => fail(500, 'delete down'))
    patchMock.mockImplementation(async () => ok({ id: 'conn-gh', name: 'Onboarding GitHub', connector_type_id: 'github' }))
    const wrapper = mountStep()
    await settle()

    await connectNew(wrapper, 'ghp_wrong')
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').exists()).toBe(true)

    await wrapper.find('[data-testid="first-run-wizard-source-connection-change"]').trigger('click')
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    await nextTick()
    await connectNew(wrapper, 'glpat-ok')
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').text()).toContain('Onboarding GitLab')
    expect(postMock).toHaveBeenCalledTimes(2)

    await wrapper.find('[data-testid="first-run-wizard-source-provider-github"]').setValue(true)
    await nextTick()
    await connectNew(wrapper, 'ghp_corrected')

    expect(postMock).toHaveBeenCalledTimes(2)
    expect(patchMock).toHaveBeenCalledTimes(1)
    expect(patchMock).toHaveBeenCalledWith('/api/v1/connectors/{connector_id}', {
      params: { path: { connector_id: 'conn-gh' } },
      body: {
        credentials: 'ghp_corrected',
        config_json: {},
      },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').text()).toContain('Onboarding GitHub')
  })

  it('does not delete a created connector when the post-create verification is superseded', async () => {
    const healthPending = deferred<{ data: unknown; error: undefined; response: { status: number } }>()
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return ok({ items: [], total: 0, page: 1, page_size: 100 })
      if (url === '/api/v1/runners/workspaces/capability') return workspaceCapability()
      if (url.endsWith('/health')) return healthPending.promise
      return { data: null, error: undefined, response: { status: 200 } }
    })
    postMock.mockImplementation(async () => created({ id: 'conn-new', name: 'Onboarding GitHub', connector_type_id: 'github' }))
    const wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-token"]').setValue(SECRET_TOKEN)
    await wrapper.find('[data-testid="first-run-wizard-source-connect-form"]').trigger('submit')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    await nextTick()
    healthPending.resolve(ok({ ok: false, detail: 'Invalid or expired GitHub token (HTTP 401)' }))
    await settle()

    expect(deleteMock).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-error"]').exists()).toBe(false)
  })

  it('starts a fresh POST when a pending created connector has been deleted before the retry', async () => {
    let healthCalls = 0
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return ok({ items: [], total: 0, page: 1, page_size: 100 })
      if (url === '/api/v1/runners/workspaces/capability') return workspaceCapability()
      if (url.endsWith('/health')) {
        healthCalls += 1
        if (healthCalls === 1) return ok({ ok: false, detail: 'Invalid or expired GitHub token (HTTP 401)' })
        return ok({ ok: true, detail: 'octocat' })
      }
      if (url.endsWith('/code-source')) return ok(descriptor('github'))
      return { data: null, error: undefined, response: { status: 200 } }
    })
    postMock
      .mockImplementationOnce(async () => created({ id: 'conn-new', name: 'Onboarding GitHub', connector_type_id: 'github' }))
      .mockImplementationOnce(async () => created({ id: 'conn-2', name: 'Onboarding GitHub', connector_type_id: 'github' }))
    deleteMock.mockImplementation(async () => fail(500, 'delete down'))
    patchMock.mockImplementation(async () => fail(404, 'Connector not found'))
    const wrapper = mountStep()
    await settle()
    await connectNew(wrapper, 'ghp_first')
    await wrapper.find('[data-testid="first-run-wizard-source-connection-change"]').trigger('click')
    await nextTick()
    await connectNew(wrapper, 'ghp_second')
    expect(patchMock).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connect-error"]').text()).toContain('connector could not be found')

    await wrapper.find('[data-testid="first-run-wizard-source-connect-retry"]').trigger('click')
    await settle()

    expect(postMock).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-testid="first-run-wizard-source-connection-ok"]').exists()).toBe(true)
  })

  it('falls back to provider terminology when the descriptor omits terminology and declares no capabilities when omitted', async () => {
    mockApi()
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return ok({ items: [], total: 0, page: 1, page_size: 100 })
      if (url === '/api/v1/runners/workspaces/capability') return workspaceCapability()
      if (url.endsWith('/health')) return ok({ ok: true, detail: 'octocat' })
      if (url.endsWith('/code-source')) {
        return ok({ provider: 'gitlab', capabilities: descriptorCapabilities('gitlab') })
      }
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    await nextTick()
    await connectNew(wrapper)
    expect(wrapper.text()).toContain('Choose the project')

    getMock.mockReset()
    postMock.mockReset()
    mockApi()
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return ok({ items: [], total: 0, page: 1, page_size: 100 })
      if (url === '/api/v1/runners/workspaces/capability') return workspaceCapability()
      if (url.endsWith('/health')) return ok({ ok: true, detail: 'octocat' })
      if (url.endsWith('/code-source')) {
        return ok({ provider: 'github', terminology: terminologyFor('github') })
      }
      return { data: null, error: undefined, response: { status: 200 } }
    })
    const second = mountStep()
    await settle()
    await connectNew(second)
    expect(second.find('[data-testid="first-run-wizard-source-connection-ok"]').exists()).toBe(true)
    expect(second.find('[data-testid="first-run-wizard-source-unsupported"]').exists()).toBe(true)
    expect(second.find('[data-testid="first-run-wizard-source-target"]').exists()).toBe(false)
  })

  it('withdraws a completed selection when the goal switches to one the descriptor capabilities cannot run', async () => {
    mockApi({
      connectors: ok({ items: [], total: 0, page: 1, page_size: 100 }),
      descriptor: ok({
        provider: 'github',
        capabilities: descriptorCapabilities('github').filter(capability => capability !== 'post_pull_request_review'),
        terminology: terminologyFor('github'),
      }),
      repositories: codeSourceList('github', [{ id: 1, name: 'octo/repo', default_branch: 'main' }]),
    })
    const wrapper = mountStep()
    await settle()
    await connectNew(wrapper)
    await pickFirstRepository(wrapper)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([true])

    await wrapper.setProps({ goal: 'review_pr' })
    await settle()

    expect(wrapper.emitted('update:selection')?.at(-1)).toEqual([null])
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
    expect(wrapper.find('[data-testid="first-run-wizard-source-unsupported"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-source-target"]').exists()).toBe(false)
  })

  it('shows provider-specific forge token scopes separately from pipeline job capabilities', async () => {
    mockApi()
    const wrapper = mountStep({ goal: 'review_pr' })
    await settle()

    expect(wrapper.text()).toContain('Pipeline job capabilities (least privilege)')
    expect(wrapper.text()).toContain('not forge token scopes')
    expect(wrapper.find('[data-testid="first-run-wizard-source-scopes"]').text()).toContain('Post the review on a pull request')
    expect(wrapper.find('[data-testid="first-run-wizard-source-token-scopes"]').text()).toContain('GitHub token scopes required to connect')

    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitlab"]').setValue(true)
    await nextTick()
    const gitlabSection = wrapper.find('[data-testid="first-run-wizard-source-token-scopes"]')
    expect(gitlabSection.text()).toContain('GitLab token scopes required to connect')
    expect(gitlabSection.text()).toContain('Grant a token with the api scope')
    expect(gitlabSection.text()).toContain('read_api and write_repository is rejected')
    const gitlabScopes = gitlabSection
      .findAll('[data-testid="first-run-wizard-source-token-scope"]')
      .map(item => item.text())
    expect(gitlabScopes).toEqual(['read_api', 'write_repository', 'api'])

    await wrapper.find('[data-testid="first-run-wizard-source-provider-gitea"]').setValue(true)
    await nextTick()
    const giteaSection = wrapper.find('[data-testid="first-run-wizard-source-token-scopes"]')
    expect(giteaSection.text()).toContain('token scopes the Gitea connector operations need')
    expect(giteaSection.text()).not.toContain('connection check verifies these token scopes')
  })
})
