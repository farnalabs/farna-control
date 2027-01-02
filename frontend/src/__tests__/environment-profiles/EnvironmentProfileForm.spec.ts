import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'

const routeState = vi.hoisted(() => ({ params: {} as Record<string, string> }))

const { getMock, postMock, putMock, delMock, routerPush, apiGetMock } = vi.hoisted(() => ({
  getMock: vi.fn(),
  postMock: vi.fn(),
  putMock: vi.fn(),
  delMock: vi.fn(),
  routerPush: vi.fn(),
  apiGetMock: vi.fn(),
}))

vi.mock('../../composables/useApi', () => ({
  useApi: () => ({ get: getMock, post: postMock, put: putMock, delete: delMock, patch: vi.fn() }),
}))

vi.mock('../../lib/api/client', () => ({
  api: { GET: apiGetMock },
}))

vi.mock('../../lib/api/workspaces', () => ({
  resolveDefaultWorkspaceId: vi.fn().mockResolvedValue('ws-1'),
}))

vi.mock('vue-router', () => ({
  useRoute: vi.fn(() => ({
    path: '/environment-profiles/new',
    fullPath: '/environment-profiles/new',
    params: routeState.params,
    query: {},
    hash: '',
    matched: [],
    name: null,
    redirectedFrom: undefined,
    meta: {},
  })),
  useRouter: vi.fn(() => ({ push: routerPush, replace: vi.fn() })),
  createRouter: vi.fn(),
  createWebHistory: vi.fn(() => ({})),
}))

import EnvironmentProfileForm from '../../views/environment-profiles/EnvironmentProfileForm.vue'
import AppSelect from '../../components/shared/AppSelect.vue'
import { ApiError } from '../../lib/api/apiError'

const WORKSPACE_FOLDER = {
  id: '11111111-1111-1111-1111-111111111111',
  name: 'Default run directory',
  read_only: false,
  is_default: true,
  exists_on_disk: true,
}

const OTHER_WORKSPACE_FOLDER = {
  id: '22222222-2222-2222-2222-222222222222',
  name: 'Project folder',
  read_only: false,
  is_default: false,
  exists_on_disk: true,
}

const READ_ONLY_WORKSPACE_FOLDER = {
  id: '33333333-3333-3333-3333-333333333333',
  name: 'Read-only reference',
  read_only: true,
  is_default: false,
  exists_on_disk: true,
}

const MISSING_WORKSPACE_FOLDER = {
  id: '44444444-4444-4444-4444-444444444444',
  name: 'Missing folder',
  read_only: false,
  is_default: false,
  exists_on_disk: false,
}

function capabilityPayload(overrides: Record<string, unknown> = {}) {
  return {
    allowlist_enforced: true,
    local_runner_available: true,
    local_runner_state: 'available',
    default_workspace_exists: true,
    local_supports_read_only: false,
    docker_supports_read_only: true,
    docker_engine_configured: true,
    workspace_selection_field: 'config_json.workspace_folder_id',
    folders: [WORKSPACE_FOLDER, OTHER_WORKSPACE_FOLDER, READ_ONLY_WORKSPACE_FOLDER, MISSING_WORKSPACE_FOLDER],
    ...overrides,
  }
}

function fullProfile(over: Record<string, unknown> = {}) {
  return {
    id: 'prof-1',
    name: 'Existing Profile',
    description: 'A stored profile',
    provider_type: 'e2b',
    image_ref: 'python:3.12-slim',
    capabilities: ['git', 'shell'],
    network_policy: 'none',
    initialisation_strategy: 'blank',
    persistence_policy: 'retained',
    status: 'active',
    owner_team_id: null,
    visibility: 'org',
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...over,
  }
}

function mountForm() {
  return mount(EnvironmentProfileForm, {
    global: {
      mocks: { $router: { push: routerPush } },
    },
  })
}

async function flush() {
  await flushPromises()
  await nextTick()
}

beforeEach(() => {
  apiGetMock.mockReset()
  apiGetMock.mockResolvedValue({ data: capabilityPayload(), error: null })
})

describe('EnvironmentProfileForm — create mode', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    routeState.params = {}
  })

  it('renders the create form and does not fetch a profile when id is "new"', async () => {
    const wrapper = mountForm()
    await flush()

    expect(wrapper.text()).toContain('New Environment Profile')
    expect(getMock).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="envprofile-form-name"]').exists()).toBe(true)
  })

  it('renders exactly one <h1> — its own create page title (FAR-2723)', async () => {
    const wrapper = mountForm()
    await flush()

    const headings = wrapper.findAll('h1')
    expect(headings).toHaveLength(1)
    expect(headings[0].text()).toBe('New Environment Profile')
    expect(wrapper.findAll('[data-page-heading]')).toHaveLength(1)
  })

  it('submit without a name runs the handler, shows the required error and never calls the API', async () => {
    const wrapper = mountForm()
    await flush()

    const nameInput = wrapper.find('[data-testid="envprofile-form-name"]')
    // FAR-2779: `Field required` marks the control with aria-required only.
    // A native `required` would let the browser block submit before
    // handleSubmit ran, so the app's own "Name is required" message below
    // would never render (and jsdom's synthetic submit hides that regression).
    expect(nameInput.attributes('aria-required')).toBe('true')
    expect(nameInput.attributes('required')).toBeUndefined()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(wrapper.text()).toContain('Name is required')
    expect(postMock).not.toHaveBeenCalled()
    expect(nameInput.classes()).toContain('border-destructive')
    // FAR-1614: the provider-required error announces itself (role="alert"),
    // mirroring the tier hint's role="status" — an error a screen reader
    // never hears is not surfaced at all.
    const providerError = wrapper.find('#envprofile-form-provider-error')
    expect(providerError.exists()).toBe(true)
    expect(providerError.attributes('role')).toBe('alert')
  })

  it('create: valid submit POSTs the exact snake_case payload and navigates back to the list', async () => {
    postMock.mockResolvedValue(fullProfile({ name: 'python-dev' }))
    const wrapper = mountForm()
    await flush()

    const vm = wrapper.vm as unknown as { form: { provider_type: string } }
    vm.form.provider_type = 'local_docker'
    await nextTick()

    await wrapper.find('[data-testid="envprofile-form-name"]').setValue('python-dev')
    await wrapper.find('[data-testid="envprofile-form-description"]').setValue('  dev sandbox  ')
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue('python:3.12-slim')
    // FAR-587 made provider_type a required field with no default, so it is
    // selected explicitly above (provider_type = 'local_docker') before submit.
    await wrapper.find('form').trigger('submit')
    await flush()

    expect(postMock).toHaveBeenCalledTimes(1)
    const [path, payload] = postMock.mock.calls[0]
    expect(path).toBe('/api/v1/environment-profiles')
    expect(payload).toEqual({
      name: 'python-dev',
      workspace_id: 'ws-1',
      description: 'dev sandbox',
      provider_type: 'local_docker',
      image_ref: 'python:3.12-slim',
       capabilities: [],
       max_node_seconds: 3300,
       network_policy: 'outbound',

      initialisation_strategy: 'git_clone',
      persistence_policy: 'ephemeral',
      visibility: 'org',
    })
    expect(routerPush).toHaveBeenCalledWith('/environment-profiles')
  })

  it('capabilities toggle on and off via the checkboxes and land in the payload', async () => {
    postMock.mockResolvedValue(fullProfile())
    const wrapper = mountForm()
    await flush()

    const vm = wrapper.vm as unknown as { form: { provider_type: string; capabilities: string[] } }
    vm.form.provider_type = 'local_docker'
    await nextTick()

    await wrapper.find('[data-testid="envprofile-form-name"]').setValue('cap-profile')

    const pv = wrapper.vm as unknown as { form: { provider_type: string } }
    pv.form.provider_type = 'local_docker'
    await nextTick()

    expect(wrapper.findAll('input[type="checkbox"]')).toHaveLength(6)

    // FAR-587 made provider_type required (no default) - select it so submit passes.
    const vmCap = wrapper.vm as unknown as { form: { provider_type: string } }
    vmCap.form.provider_type = 'local_docker'

    // Toggle 'git' (index 0) on and 'shell' (index 3) on, then 'shell' off again.
    await wrapper.findAll('input[type="checkbox"]')[0].trigger('change')
    await wrapper.findAll('input[type="checkbox"]')[3].trigger('change')
    await wrapper.findAll('input[type="checkbox"]')[3].trigger('change')

    expect(vm.form.capabilities).toEqual(['git'])
    vm.form.provider_type = 'local_docker'
    await nextTick()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(postMock).toHaveBeenCalledTimes(1)
    expect(postMock.mock.calls[0][1].capabilities).toEqual(['git'])
  })

  it('offers kubernetes as a third provider type alongside local_docker and e2b', async () => {
    const wrapper = mountForm()
    await flush()

    const providerSelect = wrapper
      .findAllComponents(AppSelect)
      .find((s) => s.find('[data-testid="envprofile-form-provider"]').exists())
    expect(providerSelect).toBeTruthy()

    const options = providerSelect!.props('options') as Array<{ value: string; label: string }>
    // FAR-3279 adds the OS-sandboxed local runner (no Docker engine) ahead of
    // the Docker/E2B/Kubernetes options.
    expect(options.map((o) => o.value)).toEqual(['local', 'local_docker', 'e2b', 'kubernetes'])
    expect(options.map((o) => o.label)).toEqual([
      'Local Runner (OS sandbox)',
      'Bundled Runner (Docker)',
      'External Runner (E2B)',
      'External Runner (Kubernetes)',
    ])
  })

  it('local provider defaults network_policy to none (deny-by-default) and posts the mxc sandbox', async () => {
    postMock.mockResolvedValue(fullProfile({ name: 'local-runner', provider_type: 'local' }))
    const wrapper = mountForm()
    await flush()

    const vm = wrapper.vm as unknown as { form: { provider_type: string; network_policy: string } }
    vm.form.provider_type = 'local'
    await nextTick()
    expect(vm.form.network_policy).toBe('none')

    await wrapper.find('[data-testid="envprofile-form-name"]').setValue('local-runner')
    await wrapper.find('form').trigger('submit')
    await flush()

    const [, payload] = postMock.mock.calls[0]
    expect(payload.network_policy).toBe('none')
    expect(payload.config_json).toEqual({ sandbox: { engine: 'mxc' } })
  })

  it('labels the provider select and links its dynamic tier hint via aria-describedby', async () => {
    const wrapper = mountForm()
    await flush()

    const selectRoot = wrapper.find('[data-testid="envprofile-form-provider"]')
    expect(selectRoot.exists()).toBe(true)

    // The visible label's `for` resolves to the combobox's id, which carries
    // the accessible name (PrimeVue renders a span[role=combobox], not input).
    const combobox = selectRoot.find('[role="combobox"]')
    expect(combobox.exists()).toBe(true)
    expect(combobox.attributes('aria-label')).toBe('Provider Type')
    expect(combobox.attributes('id')).toBe('environmentprofileform-field-5')
    expect(wrapper.find('label[for="environmentprofileform-field-5"]').exists()).toBe(true)

    // The dynamic tier hint is a status region, referenced by the combobox.
    const vm = wrapper.vm as unknown as { form: { provider_type: string } }
    vm.form.provider_type = 'kubernetes'
    await nextTick()

    const hint = wrapper.find('#envprofile-form-tier-hint')
    expect(hint.exists()).toBe(true)
    // Native <output> carries the implicit status role (Web:S6819).
    expect(hint.element.tagName).toBe('OUTPUT')
    expect(hint.attributes('role')).toBeUndefined()
    expect(combobox.attributes('aria-describedby')).toContain('envprofile-form-tier-hint')
  })

  it('create: selecting kubernetes POSTs provider_type kubernetes', async () => {
    postMock.mockResolvedValue(fullProfile({ provider_type: 'kubernetes' }))
    const wrapper = mountForm()
    await flush()

    const vm = wrapper.vm as unknown as { form: { provider_type: string } }
    vm.form.provider_type = 'kubernetes'
    await nextTick()

    await wrapper.find('[data-testid="envprofile-form-name"]').setValue('k8s-profile')
    await wrapper.find('form').trigger('submit')
    await flush()

    expect(postMock).toHaveBeenCalledTimes(1)
    expect(postMock.mock.calls[0][1].provider_type).toBe('kubernetes')
    expect(routerPush).toHaveBeenCalledWith('/environment-profiles')
  })

  it('shows the tier badge once a provider with a runner tier is selected', async () => {
    const wrapper = mountForm()
    await flush()

    // No tier badge is shown until a provider with a runner tier is selected.
    expect(wrapper.find('[data-testid="envprofile-form-tier-badge"]').exists()).toBe(false)

    const vm = wrapper.vm as unknown as { form: { provider_type: string } }
    vm.form.provider_type = ''
    await nextTick()

    // The badge only renders once a provider with a runner tier is selected.
    expect(wrapper.find('[data-testid="envprofile-form-tier-badge"]').exists()).toBe(false)

    vm.form.provider_type = 'e2b'
    await nextTick()

    const badge = wrapper.find('[data-testid="envprofile-form-tier-badge"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text().length).toBeGreaterThan(0)
  })

  it('create failure surfaces the store error message inline and stays on the form', async () => {
    postMock.mockRejectedValue(new Error('quota exhausted'))
    const wrapper = mountForm()
    await flush()

    const vm = wrapper.vm as unknown as { form: { provider_type: string } }
    vm.form.provider_type = 'local_docker'
    await nextTick()

    await wrapper.find('[data-testid="envprofile-form-name"]').setValue('doomed')
    // FAR-587 made provider_type required (no default) - select it so submit reaches the API.
    const vmFail = wrapper.vm as unknown as { form: { provider_type: string } }
    vmFail.form.provider_type = 'local_docker'
    await wrapper.find('form').trigger('submit')
    await flush()

    expect(wrapper.text()).toContain('quota exhausted')
    expect(routerPush).not.toHaveBeenCalled()
  })

  it('create failure with a non-Error rejection falls back to the generic save error', async () => {
    postMock.mockRejectedValue('quota exhausted (non-Error)')
    const wrapper = mountForm()
    await flush()

    await wrapper.find('[data-testid="envprofile-form-name"]').setValue('doomed')
    // FAR-587 made provider_type required (no default) - select it so submit reaches the API.
    const vm = wrapper.vm as unknown as { form: { provider_type: string } }
    vm.form.provider_type = 'local_docker'
    await nextTick()

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(wrapper.text()).toContain('Failed to save profile')
    expect(routerPush).not.toHaveBeenCalled()
  })

  it('back and cancel buttons navigate back to the list', async () => {
    const wrapper = mountForm()
    await flush()

    await wrapper.find('[data-testid="envprofile-form-back"]').trigger('click')
    expect(routerPush).toHaveBeenCalledWith('/environment-profiles')

    await wrapper.find('[data-testid="envprofile-form-cancel"]').trigger('click')
    expect(routerPush).toHaveBeenCalledWith('/environment-profiles')
  })
})

describe('EnvironmentProfileForm — edit mode', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    routeState.params = { id: 'prof-1' }
  })

  async function mountEdit() {
    getMock.mockResolvedValue(fullProfile())
    const wrapper = mountForm()
    await flush()
    return wrapper
  }

  it('fetches the profile on mount and prefills every form field', async () => {
    const wrapper = await mountEdit()

    expect(getMock).toHaveBeenCalledWith('/api/v1/environment-profiles/prof-1')
    expect(wrapper.text()).toContain('Edit Environment Profile')
    expect((wrapper.find('[data-testid="envprofile-form-name"]').element as HTMLInputElement).value).toBe('Existing Profile')
    expect((wrapper.find('[data-testid="envprofile-form-description"]').element as HTMLTextAreaElement).value).toBe('A stored profile')
    expect((wrapper.find('[data-testid="envprofile-form-image"]').element as HTMLInputElement).value).toBe('python:3.12-slim')

    const vm = wrapper.vm as unknown as { form: Record<string, unknown> }
    expect(vm.form.provider_type).toBe('e2b')
    expect(vm.form.capabilities).toEqual(['git', 'shell'])
    expect(vm.form.network_policy).toBe('none')
    expect(vm.form.initialisation_strategy).toBe('blank')
    expect(vm.form.persistence_policy).toBe('retained')
  })

  it('renders exactly one <h1> — its own edit page title (FAR-2723)', async () => {
    const wrapper = await mountEdit()

    const headings = wrapper.findAll('h1')
    expect(headings).toHaveLength(1)
    expect(headings[0].text()).toBe('Edit Environment Profile')
    expect(wrapper.findAll('[data-page-heading]')).toHaveLength(1)
  })

  it('edit: submit PUTs the profile id with the edited fields', async () => {
    putMock.mockResolvedValue(fullProfile({ name: 'Renamed' }))
    const wrapper = await mountEdit()

    await wrapper.find('[data-testid="envprofile-form-name"]').setValue('Renamed')
    await wrapper.find('form').trigger('submit')
    await flush()

    expect(putMock).toHaveBeenCalledTimes(1)
    const [path, payload] = putMock.mock.calls[0]
    expect(path).toBe('/api/v1/environment-profiles/prof-1')
    expect(payload.name).toBe('Renamed')
    expect(payload.provider_type).toBe('e2b')
    expect(routerPush).toHaveBeenCalledWith('/environment-profiles')
  })

  it('edit: local save merges the sandbox engine and preserves stored config_json keys', async () => {
    const localProfile = fullProfile({
      provider_type: 'local',
      image_ref: null,
      network_policy: 'none',
      config_json: { timeout_seconds: 900, memory_mb: 2048, sandbox: { engine: 'mxc', extra_option: true } },
    })
    getMock.mockResolvedValue(localProfile)
    putMock.mockResolvedValue(localProfile)
    const wrapper = mountForm()
    await flush()

    await wrapper.find('[data-testid="envprofile-form-name"]').setValue('Local Renamed')
    await wrapper.find('form').trigger('submit')
    await flush()

    const [, payload] = putMock.mock.calls[0]
    expect(payload.network_policy).toBe('none')
    expect(payload.config_json).toEqual({
      timeout_seconds: 900,
      memory_mb: 2048,
      sandbox: { engine: 'mxc', extra_option: true },
    })
  })

  it('edit: echoes the loaded team-scoped visibility instead of flipping it to org', async () => {
    const teamProfile = fullProfile({ visibility: 'team', owner_team_id: 'team-777' })
    getMock.mockResolvedValue(teamProfile)
    putMock.mockResolvedValue(teamProfile)
    const wrapper = mountForm()
    await flush()

    await wrapper.find('[data-testid="envprofile-form-name"]').setValue('Renamed')
    await wrapper.find('form').trigger('submit')
    await flush()

    const [, payload] = putMock.mock.calls[0]
    // The form does not own visibility: it must echo the loaded value so a
    // team-scoped profile (owner_team_id preserved by the backend's
    // exclude_unset update) is never silently made org-visible.
    expect(payload.visibility).toBe('team')
    expect(payload.owner_team_id).toBeUndefined()
  })

  it('edit: fetch failure shows the store error and leaves the form blank', async () => {
    getMock.mockRejectedValue(new Error('profile not found'))
    const wrapper = mountForm()
    await flush()

    expect(wrapper.text()).toContain('profile not found')
    const vm = wrapper.vm as unknown as { form: Record<string, unknown> }
    expect(vm.form.name).toBe('')
    expect(postMock).not.toHaveBeenCalled()
  })
})

describe('EnvironmentProfileForm — BYO image path and digest pinning (FAR-1779)', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    routeState.params = {}
  })

  async function mountWithProvider(provider: string) {
    const wrapper = mountForm()
    await flush()
    const vm = wrapper.vm as unknown as { form: { provider_type: string } }
    vm.form.provider_type = provider
    await nextTick()
    return wrapper
  }

  it('renders persistent BYO helper copy truthful for run dispatch and Test Connection', async () => {
    const wrapper = await mountWithProvider('runner_docker')
    const help = wrapper.find('#envprofile-form-image-help')
    expect(help.exists()).toBe(true)
    expect(help.text()).toContain('Bring your own agent image')
    expect(help.text()).toContain('agent commands')
    // FAR-1779 F2 (corrected): real pipeline runs take the E2B template from
    // the sandbox_agent node, but the Runners-page Test Connection provisions
    // from this profile's image reference — the copy must state both.
    expect(help.text()).toContain('Test Connection')
    expect(help.text()).toContain('provisions a sandbox from this image reference')
    expect(help.text()).toContain('real pipeline runs take the E2B template from each sandbox_agent node')
    expect(help.text()).not.toContain('not on this profile')
  })

  it('acknowledges a digest-pinned ref and shows no mutable-tag warning', async () => {
    const wrapper = await mountWithProvider('runner_docker')
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue(`ghcr.io/acme/agent@sha256:${'a'.repeat(64)}`)
    await nextTick()

    const pinned = wrapper.find('[data-testid="envprofile-form-image-pinned"]')
    expect(pinned.exists()).toBe(true)
    expect(pinned.element.tagName).toBe('OUTPUT')
    expect(pinned.text()).toContain('Pinned by digest')
    expect(wrapper.find('[data-testid="envprofile-form-image-tag-warning"]').exists()).toBe(false)
  })

  it('acknowledges a digest-pinned ref on the dispatchable runner_docker provider', async () => {
    // FAR-1779 F2: runner_docker is the provider that actually dispatches a
    // container image (local_docker is refused at dispatch), so the digest
    // classification must apply to it.
    const wrapper = await mountWithProvider('runner_docker')
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue(`modulo-runner:opencode@sha256:${'c'.repeat(64)}`)
    await nextTick()

    expect(wrapper.find('[data-testid="envprofile-form-image-pinned"]').exists()).toBe(true)
  })

  it.each([
    ['mixed-case registry host', `GHCR.io/library/alpine@sha256:${'a'.repeat(64)}`],
    ['mixed-case registry host with a port', `MyRegistry.local:5000/team/agent@sha256:${'a'.repeat(64)}`],
    ['IPv6 registry host with a port', `[::1]:5000/team/agent@sha256:${'a'.repeat(64)}`],
    ['uppercase first component with no registry dot', `GHCR/acme/agent@sha256:${'a'.repeat(64)}`],
  ])('accepts a mixed-case registry host (%s) as pinned', async (_label, ref) => {
    // FAR-1779 F3 (corrected): Docker's `splitDockerDomain` treats the first
    // component as a registry host when it contains `.`/`:`, is `localhost`,
    // OR is not all-lowercase — "Uppercase namespaces are not allowed, so if
    // the first element is not lowercase, we assume it to be a domain-name".
    // So `GHCR/acme/agent` is a valid reference (host `GHCR`, lowercase path
    // `acme/agent`) and is classified pinned/mutable, never invalid — measured
    // against the daemon it parses. Only the repository PATH is case-sensitive.
    const wrapper = await mountWithProvider('runner_docker')
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue(ref)
    await nextTick()

    expect(wrapper.find('[data-testid="envprofile-form-image-pinned"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="envprofile-form-image-invalid"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="envprofile-form-image-tag-warning"]').exists()).toBe(false)
  })

  it.each([
    ['sha256', 'a'.repeat(64)],
    ['sha384', 'b'.repeat(96)],
    ['sha512', 'c'.repeat(128)],
  ])('accepts a digest pinned with the %s algorithm as pinned', async (algorithm, hex) => {
    // go-digest registers sha256/sha384/sha512 and the Docker daemon parses all
    // three (`docker image inspect 'ghcr.io/acme/agent@sha512:<128 hex>'` →
    // "No such image", i.e. parsed), so each must classify as pinned — not
    // invalid — with the algorithm's exact lowercase-hex length.
    const wrapper = await mountWithProvider('runner_docker')
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue(`ghcr.io/acme/agent@${algorithm}:${hex}`)
    await nextTick()

    const pinned = wrapper.find('[data-testid="envprofile-form-image-pinned"]')
    expect(pinned.exists()).toBe(true)
    expect(pinned.text()).toContain('Pinned by digest')
    expect(wrapper.find('[data-testid="envprofile-form-image-invalid"]').exists()).toBe(false)
  })

  it.each([
    ['sha256 with a 63-character digest', `sha256:${'a'.repeat(63)}`],
    ['sha256 with a 65-character digest', `sha256:${'a'.repeat(65)}`],
    ['sha384 with a 64-character digest (a sha256-length hex)', `sha384:${'a'.repeat(64)}`],
    ['sha512 with a 96-character digest (a sha384-length hex)', `sha512:${'a'.repeat(96)}`],
    ['uppercase hex in a sha384 digest', `sha384:${'A'.repeat(96)}`],
    ['md5, an algorithm the daemon does not support', `md5:${'a'.repeat(32)}`],
    ['blake3, an algorithm the daemon does not support', `blake3:${'a'.repeat(64)}`],
  ])('reports a digest with %s as invalid, never pinned or mutable', async (_label, digest) => {
    // The hex length is fixed per algorithm and the algorithm must be one
    // go-digest registers; a wrong-length digest is not valid and the daemon
    // rejects an unsupported algorithm (`md5`, `blake3`, …) with "unsupported
    // digest algorithm", so neither may render the green pinned assurance.
    const wrapper = await mountWithProvider('runner_docker')
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue(`ghcr.io/acme/agent@${digest}`)
    await nextTick()

    expect(wrapper.find('[data-testid="envprofile-form-image-pinned"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="envprofile-form-image-tag-warning"]').exists()).toBe(false)
    const invalid = wrapper.find('[data-testid="envprofile-form-image-invalid"]')
    expect(invalid.exists()).toBe(true)
    expect(invalid.element.tagName).toBe('OUTPUT')
    expect(invalid.text()).toContain('not a valid image reference')
  })

  it.each([
    ['uppercase digest hex', `ghcr.io/acme/agent@sha256:${'A'.repeat(64)}`],
    ['uppercase repository path component', `ghcr.io/ACME/agent@sha256:${'a'.repeat(64)}`],
    ['embedded space', `ghcr.io/acme/agent @sha256:${'a'.repeat(64)}`],
    // Docker's separator is a single `.`/`_`, a double `__`, or hyphens — not
    // an arbitrary one-or-two of [._-]. These are NOT valid references and
    // must never render the green immutability assurance.
    ['double-dot repository', `ghcr.io/acme/my..repo@sha256:${'a'.repeat(64)}`],
    ['dot-underscore repository', `ghcr.io/acme/my._repo@sha256:${'a'.repeat(64)}`],
    ['underscore-dot repository', `ghcr.io/acme/my_.repo@sha256:${'a'.repeat(64)}`],
    ['underscore-hyphen repository', `ghcr.io/acme/my-_repo@sha256:${'a'.repeat(64)}`],
    ['dot-hyphen repository', `ghcr.io/acme/my.-repo@sha256:${'a'.repeat(64)}`],
    // A Docker Hub namespace (no registry host) is measured against the
    // repository-path cap as the WHOLE name, and its path is lowercase-only.
    ['uppercase component in a Hub namespace path', `acme/AGENT@sha256:${'a'.repeat(64)}`],
    ['over-long Hub namespace path', `acme/${'a'.repeat(251)}@sha256:${'a'.repeat(64)}`],
    // A malformed tag (must start with [A-Za-z0-9_]) is not a valid reference.
    ['invalid tag', 'ghcr.io/acme/agent:.bad'],
  ])('reports a ref with a %s as invalid, never pinned or mutable', async (_label, ref) => {
    // FAR-1779 F1/F3: Docker/containerd reject these, so classifying them as
    // pinned would assert immutability the runtime would refuse to honour — and
    // calling them a mutable tag would advise "pin it by digest", which is
    // exactly what the operator already tried. They get the invalid state and
    // its accurate copy.
    const wrapper = await mountWithProvider('runner_docker')
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue(ref)
    await nextTick()

    expect(wrapper.find('[data-testid="envprofile-form-image-pinned"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="envprofile-form-image-tag-warning"]').exists()).toBe(false)
    const invalid = wrapper.find('[data-testid="envprofile-form-image-invalid"]')
    expect(invalid.exists()).toBe(true)
    expect(invalid.element.tagName).toBe('OUTPUT')
    expect(invalid.text()).toContain('not a valid image reference')
  })

  it.each([
    ['double-hyphen repository', `ghcr.io/acme/my--repo@sha256:${'a'.repeat(64)}`],
    ['double-underscore repository', `ghcr.io/acme/my__repo@sha256:${'a'.repeat(64)}`],
    ['triple-hyphen repository', `ghcr.io/acme/my---repo@sha256:${'a'.repeat(64)}`],
    ['registry host containing a double hyphen', `my--registry.io/acme/agent@sha256:${'a'.repeat(64)}`],
    ['registry host containing a triple hyphen', `my---registry.io/acme/agent@sha256:${'a'.repeat(64)}`],
    // A first component with no registry marker (`.`, `:`, `localhost`, or an
    // uppercase character) is a Docker Hub namespace, not a host — its whole
    // name is a valid, pinnable repository path.
    ['Hub namespace with no registry host', `acme/agent@sha256:${'a'.repeat(64)}`],
  ])('acknowledges a valid ref with a %s as pinned', async (_label, ref) => {
    // FAR-1779 F3 (corrected): Docker's separator is a single `.`/`_`, a double
    // `__`, or a run of one-or-more `-`, so these are valid names and must not
    // be mislabelled invalid (or mutable).
    const wrapper = await mountWithProvider('runner_docker')
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue(ref)
    await nextTick()

    expect(wrapper.find('[data-testid="envprofile-form-image-pinned"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="envprofile-form-image-invalid"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="envprofile-form-image-tag-warning"]').exists()).toBe(false)
  })

  it('caps the repository path at Docker\u2019s 255-character limit', async () => {
    // distribution/reference caps the repository path — the name once the
    // registry host is split off — at 255 characters; the daemon reports
    // "repository name must not be more than 255 characters". Measured against
    // the daemon: a 255-character path parses (`No such image`), 256 is
    // rejected. An over-length ref cannot be pulled, so it must be `invalid`,
    // never the green pinned assurance.
    const digest = `sha256:${'a'.repeat(64)}`
    const wrapper = await mountWithProvider('runner_docker')

    // `acme/` (5) + 250 = a 255-character path is valid.
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue(`ghcr.io/acme/${'a'.repeat(250)}@${digest}`)
    await nextTick()
    expect(wrapper.find('[data-testid="envprofile-form-image-pinned"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="envprofile-form-image-invalid"]').exists()).toBe(false)

    // `acme/` (5) + 251 = a 256-character path is rejected.
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue(`ghcr.io/acme/${'a'.repeat(251)}@${digest}`)
    await nextTick()
    expect(wrapper.find('[data-testid="envprofile-form-image-pinned"]').exists()).toBe(false)
    const invalid = wrapper.find('[data-testid="envprofile-form-image-invalid"]')
    expect(invalid.exists()).toBe(true)
    expect(invalid.text()).toContain('not a valid image reference')
  })

  it('caps a Docker Hub name with no namespace at 247 characters', async () => {
    // A no-namespace Hub name is normalised to `library/<name>` before the
    // 255-character repository-path cap is applied, so the raw name may only be
    // 247 characters (255 - len(`library/`)). Measured against the daemon: 247
    // parses (`No such image`), 248 is rejected with "repository name must not
    // be more than 255 characters" — an over-length ref cannot be pulled, so it
    // is `invalid`, never the green pinned assurance.
    const digest = `sha256:${'a'.repeat(64)}`
    const wrapper = await mountWithProvider('runner_docker')

    // 247 characters is valid and digest-pinned.
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue(`${'a'.repeat(247)}@${digest}`)
    await nextTick()
    expect(wrapper.find('[data-testid="envprofile-form-image-pinned"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="envprofile-form-image-invalid"]').exists()).toBe(false)

    // 248 characters normalises to 256 and is rejected.
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue(`${'a'.repeat(248)}@${digest}`)
    await nextTick()
    expect(wrapper.find('[data-testid="envprofile-form-image-pinned"]').exists()).toBe(false)
    const invalid = wrapper.find('[data-testid="envprofile-form-image-invalid"]')
    expect(invalid.exists()).toBe(true)
    expect(invalid.text()).toContain('not a valid image reference')
  })

  it('reports the release placeholder digest as unresolvable, never pinned', async () => {
    // FAR-1779 C1: the release placeholder is syntactically a valid digest but
    // no registry image exists behind it, so the green "pinned / immutable"
    // assurance would be a lie. It gets its own unresolvable state.
    const wrapper = await mountWithProvider('runner_docker')
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue(`modulo-runner:opencode@sha256:${'0'.repeat(64)}`)
    await nextTick()

    expect(wrapper.find('[data-testid="envprofile-form-image-pinned"]').exists()).toBe(false)
    const placeholder = wrapper.find('[data-testid="envprofile-form-image-placeholder"]')
    expect(placeholder.exists()).toBe(true)
    expect(placeholder.element.tagName).toBe('OUTPUT')
    expect(placeholder.text()).toContain('cannot be pulled')
  })

  it('does not digest-classify a local_docker profile because dispatch refuses the provider', async () => {
    // FAR-1779 F2: local_docker cannot dispatch a container image
    // (SandboxDispatchUnboundError), so it is NOT in the pinnable set.
    const wrapper = await mountWithProvider('local_docker')
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue(`ghcr.io/acme/agent@sha256:${'a'.repeat(64)}`)
    await nextTick()

    expect(wrapper.find('[data-testid="envprofile-form-image-pinned"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="envprofile-form-image-tag-warning"]').exists()).toBe(false)
  })

  it('warns without blocking when a mutable tag is used, and still saves', async () => {
    postMock.mockResolvedValue(fullProfile({ name: 'byo' }))
    const wrapper = await mountWithProvider('runner_docker')

    await wrapper.find('[data-testid="envprofile-form-name"]').setValue('byo')
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue('ghcr.io/acme/agent:latest')
    await nextTick()

    const warning = wrapper.find('[data-testid="envprofile-form-image-tag-warning"]')
    expect(warning.exists()).toBe(true)
    expect(warning.element.tagName).toBe('OUTPUT')
    expect(warning.text()).toContain('pin the image by digest')
    expect(wrapper.find('[data-testid="envprofile-form-image-pinned"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="envprofile-form-image-invalid"]').exists()).toBe(false)

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(postMock).toHaveBeenCalledTimes(1)
    expect(postMock.mock.calls[0][1].image_ref).toBe('ghcr.io/acme/agent:latest')
  })

  it('warns on an implicit latest ref with no tag at all', async () => {
    const wrapper = await mountWithProvider('kubernetes')
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue('ghcr.io/acme/agent')
    await nextTick()

    expect(wrapper.find('[data-testid="envprofile-form-image-tag-warning"]').exists()).toBe(true)
  })

  it('does not digest-warn an E2B template ID because image_ref is not a container image', async () => {
    const wrapper = await mountWithProvider('e2b')
    await wrapper.find('[data-testid="envprofile-form-image"]').setValue('modulo-opencode')
    await nextTick()

    expect(wrapper.find('[data-testid="envprofile-form-image-tag-warning"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="envprofile-form-image-pinned"]').exists()).toBe(false)
  })

  it('references the dynamic state region only while it is rendered', async () => {
    const wrapper = await mountWithProvider('runner_docker')
    const input = wrapper.find('[data-testid="envprofile-form-image"]')
    expect(input.attributes('aria-describedby')).toBe('envprofile-form-image-help')

    await input.setValue(`ghcr.io/acme/agent@sha256:${'b'.repeat(64)}`)
    await nextTick()

    const describedBy = input.attributes('aria-describedby') ?? ''
    expect(describedBy).toContain('envprofile-form-image-help')
    expect(describedBy).toContain('envprofile-form-image-state')
  })
})

describe('EnvironmentProfileForm — run directory selector', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    routeState.params = {}
  })

  async function mountWithProvider(provider: string) {
    const wrapper = mountForm()
    await flush()
    const vm = wrapper.vm as unknown as { form: { provider_type: string } }
    vm.form.provider_type = provider
    await flush()
    return wrapper
  }

  async function mountEditProfile(profile: Record<string, unknown>) {
    routeState.params = { id: 'prof-1' }
    getMock.mockResolvedValue(fullProfile(profile))
    const wrapper = mountForm()
    await flush()
    return wrapper
  }

  async function chooseFolder(wrapper: ReturnType<typeof mountForm>, folderId: string) {
    const input = wrapper.find(`input[type="radio"][value="${folderId}"]`)
    expect(input.exists()).toBe(true)
    await input.trigger('change')
    await nextTick()
  }

  it('loads capability once for a supporting provider and renders the folder list', async () => {
    const wrapper = await mountWithProvider('local')

    expect(apiGetMock).toHaveBeenCalledTimes(1)
    expect(apiGetMock).toHaveBeenCalledWith('/api/v1/runners/workspaces/capability')
    expect(wrapper.find('[data-testid="workspace-folder-selector"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Default run directory')
    expect(wrapper.text()).toContain('Project folder')
  })

  it('surfaces a 403 capability error and retries the load', async () => {
    apiGetMock.mockReset()
    apiGetMock.mockResolvedValueOnce({
      error: {
        type: 'about:blank',
        title: 'Forbidden',
        status: 403,
        detail: 'Insufficient scope for environment_profile.test',
      },
      response: { status: 403 },
    })
    const wrapper = await mountWithProvider('local')
    const error = wrapper.find('[data-testid="workspace-folder-load-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('Insufficient scope for environment_profile.test')

    apiGetMock.mockResolvedValueOnce({ data: capabilityPayload(), error: null })
    await wrapper.find('[data-testid="workspace-folder-retry"]').trigger('click')
    await flush()

    expect(apiGetMock).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-testid="workspace-folder-load-error"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('Default run directory')
  })

  it('renders the empty-list state when no folders are allowlisted', async () => {
    apiGetMock.mockResolvedValue({ data: capabilityPayload({ folders: [] }), error: null })
    const wrapper = await mountWithProvider('local')
    expect(wrapper.find('[data-testid="workspace-folder-empty"]').exists()).toBe(true)
  })

  it('offers the selector only for supporting providers and does not reload on provider switching', async () => {
    const wrapper = await mountWithProvider('local')
    expect(wrapper.find('[data-testid="workspace-folder-selector"]').exists()).toBe(true)

    const vm = wrapper.vm as unknown as { form: { provider_type: string } }
    vm.form.provider_type = 'e2b'
    await flush()
    expect(wrapper.find('[data-testid="workspace-folder-selector"]').exists()).toBe(false)

    vm.form.provider_type = 'local'
    await flush()
    expect(wrapper.find('[data-testid="workspace-folder-selector"]').exists()).toBe(true)
    expect(apiGetMock).toHaveBeenCalledTimes(1)
  })

  it('create: persists workspace_folder_id alongside the local sandbox config', async () => {
    postMock.mockResolvedValue(fullProfile({ provider_type: 'local' }))
    const wrapper = await mountWithProvider('local')
    await wrapper.find('[data-testid="envprofile-form-name"]').setValue('local-workspace')
    await chooseFolder(wrapper, OTHER_WORKSPACE_FOLDER.id)

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(postMock).toHaveBeenCalledTimes(1)
    const [, payload] = postMock.mock.calls[0]
    expect(payload.config_json).toEqual({
      sandbox: { engine: 'mxc' },
      workspace_folder_id: OTHER_WORKSPACE_FOLDER.id,
    })
    expect(wrapper.find('[data-testid="workspace-folder-selected"]').text()).toContain('Project folder')
  })

  it('edit: preserves stored config keys and the selected run directory on local save', async () => {
    putMock.mockResolvedValue(fullProfile({ provider_type: 'local' }))
    const wrapper = await mountEditProfile({
      provider_type: 'local',
      image_ref: null,
      network_policy: 'none',
      config_json: {
        timeout_seconds: 900,
        memory_mb: 2048,
        sandbox: { engine: 'mxc', extra_option: true },
        workspace_folder_id: WORKSPACE_FOLDER.id,
      },
    })
    expect(wrapper.find('[data-testid="workspace-folder-selected"]').text()).toContain('Default run directory')

    await wrapper.find('form').trigger('submit')
    await flush()

    const [, payload] = putMock.mock.calls[0]
    expect(payload.config_json).toEqual({
      timeout_seconds: 900,
      memory_mb: 2048,
      sandbox: { engine: 'mxc', extra_option: true },
      workspace_folder_id: WORKSPACE_FOLDER.id,
    })
  })

  it('edit: clears workspace_folder_id while preserving other stored config keys', async () => {
    putMock.mockResolvedValue(fullProfile({ provider_type: 'local' }))
    const wrapper = await mountEditProfile({
      provider_type: 'local',
      image_ref: null,
      network_policy: 'none',
      config_json: {
        timeout_seconds: 900,
        sandbox: { engine: 'mxc' },
        workspace_folder_id: WORKSPACE_FOLDER.id,
      },
    })
    const noneInput = wrapper.find('input[type="radio"][value=""]')
    await noneInput.trigger('change')
    await nextTick()

    await wrapper.find('form').trigger('submit')
    await flush()

    const [, payload] = putMock.mock.calls[0]
    expect(payload.config_json).toEqual({
      timeout_seconds: 900,
      sandbox: { engine: 'mxc' },
    })
  })

  it('edit: strips a stored workspace_folder_id when switching to an unsupported provider', async () => {
    putMock.mockResolvedValue(fullProfile({ provider_type: 'e2b' }))
    const wrapper = await mountEditProfile({
      provider_type: 'local',
      image_ref: null,
      network_policy: 'none',
      config_json: {
        timeout_seconds: 900,
        sandbox: { engine: 'mxc' },
        workspace_folder_id: WORKSPACE_FOLDER.id,
      },
    })
    const vm = wrapper.vm as unknown as { form: { provider_type: string } }
    vm.form.provider_type = 'e2b'
    await flush()
    expect(wrapper.find('[data-testid="workspace-folder-selector"]').exists()).toBe(false)

    await wrapper.find('form').trigger('submit')
    await flush()

    const [, payload] = putMock.mock.calls[0]
    expect(payload.config_json).toEqual({
      timeout_seconds: 900,
      sandbox: { engine: 'mxc' },
    })
  })

  it('edit: drops a legacy workspace_path while preserving stored keys and the selected folder', async () => {
    putMock.mockResolvedValue(fullProfile({ provider_type: 'local' }))
    const wrapper = await mountEditProfile({
      provider_type: 'local',
      image_ref: null,
      network_policy: 'none',
      config_json: {
        timeout_seconds: 900,
        memory_mb: 2048,
        workspace_path: '/srv/legacy-workspace',
        workspace_folder_id: WORKSPACE_FOLDER.id,
      },
    })

    await wrapper.find('form').trigger('submit')
    await flush()

    const [, payload] = putMock.mock.calls[0]
    expect(payload.config_json).toEqual({
      timeout_seconds: 900,
      memory_mb: 2048,
      sandbox: { engine: 'mxc' },
      workspace_folder_id: WORKSPACE_FOLDER.id,
    })
    expect(payload.config_json).not.toHaveProperty('workspace_path')
  })

  it('edit: drops a legacy workspace_path when clearing the folder selection', async () => {
    putMock.mockResolvedValue(fullProfile({ provider_type: 'local' }))
    const wrapper = await mountEditProfile({
      provider_type: 'local',
      image_ref: null,
      network_policy: 'none',
      config_json: {
        timeout_seconds: 900,
        workspace_path: '/srv/legacy-workspace',
        workspace_folder_id: WORKSPACE_FOLDER.id,
      },
    })
    const noneInput = wrapper.find('input[type="radio"][value=""]')
    await noneInput.trigger('change')
    await nextTick()

    await wrapper.find('form').trigger('submit')
    await flush()

    const [, payload] = putMock.mock.calls[0]
    expect(payload.config_json).toEqual({
      timeout_seconds: 900,
      sandbox: { engine: 'mxc' },
    })
    expect(payload.config_json).not.toHaveProperty('workspace_path')
  })

  it('edit: strips a legacy workspace_path on an unsupported provider while preserving other keys', async () => {
    putMock.mockResolvedValue(fullProfile({ provider_type: 'e2b' }))
    const wrapper = await mountEditProfile({
      provider_type: 'e2b',
      image_ref: null,
      network_policy: 'none',
      config_json: {
        timeout_seconds: 900,
        workspace_path: '/srv/legacy-workspace',
      },
    })

    await wrapper.find('form').trigger('submit')
    await flush()

    const [, payload] = putMock.mock.calls[0]
    expect(payload.config_json).toEqual({ timeout_seconds: 900 })
    expect(payload.config_json).not.toHaveProperty('workspace_path')
  })

  it('edit: sends an empty config_json when a legacy workspace_path was the only stored key', async () => {
    putMock.mockResolvedValue(fullProfile({ provider_type: 'e2b' }))
    const wrapper = await mountEditProfile({
      provider_type: 'e2b',
      image_ref: null,
      network_policy: 'none',
      config_json: {
        workspace_path: '/srv/legacy-workspace',
      },
    })

    await wrapper.find('form').trigger('submit')
    await flush()

    const [, payload] = putMock.mock.calls[0]
    expect(payload.config_json).toEqual({})
    expect(payload.config_json).not.toHaveProperty('workspace_path')
  })

  it('requires replacing or clearing a saved folder no longer in the allowlist', async () => {
    putMock.mockResolvedValue(fullProfile({ provider_type: 'local' }))
    const staleId = '99999999-9999-9999-9999-999999999999'
    const wrapper = await mountEditProfile({
      provider_type: 'local',
      image_ref: null,
      network_policy: 'none',
      config_json: { sandbox: { engine: 'mxc' }, workspace_folder_id: staleId },
    })
    expect(wrapper.find('[data-testid="workspace-folder-stale-warning"]').exists()).toBe(true)

    await wrapper.find('form').trigger('submit')
    await flush()
    expect(putMock).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('no longer in the allowlist')

    const noneInput = wrapper.find('input[type="radio"][value=""]')
    await noneInput.trigger('change')
    await nextTick()
    await wrapper.find('form').trigger('submit')
    await flush()
    expect(putMock).toHaveBeenCalledTimes(1)
    expect(putMock.mock.calls[0][1].config_json.workspace_folder_id).toBeUndefined()
  })

  it('blocks saving a saved folder that is missing on disk', async () => {
    putMock.mockResolvedValue(fullProfile({ provider_type: 'local' }))
    const wrapper = await mountEditProfile({
      provider_type: 'local',
      image_ref: null,
      network_policy: 'none',
      config_json: { sandbox: { engine: 'mxc' }, workspace_folder_id: MISSING_WORKSPACE_FOLDER.id },
    })
    expect(wrapper.find('[data-testid="workspace-folder-missing-warning"]').exists()).toBe(true)

    await wrapper.find('form').trigger('submit')
    await flush()
    expect(putMock).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('missing on disk')
  })

  it('blocks a read-only selection the local runner cannot enforce', async () => {
    putMock.mockResolvedValue(fullProfile({ provider_type: 'local' }))
    const wrapper = await mountEditProfile({
      provider_type: 'local',
      image_ref: null,
      network_policy: 'none',
      config_json: { sandbox: { engine: 'mxc' }, workspace_folder_id: READ_ONLY_WORKSPACE_FOLDER.id },
    })
    expect(wrapper.find('[data-testid="workspace-folder-readonly-warning"]').exists()).toBe(true)

    await wrapper.find('form').trigger('submit')
    await flush()
    expect(putMock).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('cannot enforce a read-only run directory')
  })

  it('blocks saving a selected folder while the capability is still loading', async () => {
    let resolveLoad: (value: { data: unknown; error: null }) => void = () => {}
    apiGetMock.mockReset()
    apiGetMock.mockImplementationOnce(() => new Promise((resolve) => { resolveLoad = resolve }))
    putMock.mockResolvedValue(fullProfile({ provider_type: 'local' }))
    const wrapper = await mountEditProfile({
      provider_type: 'local',
      image_ref: null,
      network_policy: 'none',
      config_json: { sandbox: { engine: 'mxc' }, workspace_folder_id: WORKSPACE_FOLDER.id },
    })

    await wrapper.find('form').trigger('submit')
    await flush()
    expect(putMock).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('Loading run directories')

    resolveLoad({ data: capabilityPayload(), error: null })
    await flush()
  })

  it('blocks saving a selected folder when the capability could not be verified', async () => {
    apiGetMock.mockReset()
    apiGetMock.mockResolvedValue({
      error: {
        type: 'about:blank',
        title: 'Forbidden',
        status: 403,
        detail: 'Insufficient scope for environment_profile.test',
      },
      response: { status: 403 },
    })
    putMock.mockResolvedValue(fullProfile({ provider_type: 'local' }))
    const wrapper = await mountEditProfile({
      provider_type: 'local',
      image_ref: null,
      network_policy: 'none',
      config_json: { sandbox: { engine: 'mxc' }, workspace_folder_id: WORKSPACE_FOLDER.id },
    })

    await wrapper.find('form').trigger('submit')
    await flush()
    expect(putMock).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('Could not verify the selected run directory')
  })

  it('passes a typed backend rejection through as actionable copy', async () => {
    putMock.mockRejectedValue(new ApiError('backend raw detail', 422, 'workspace_folder_not_allowlisted'))
    const wrapper = await mountEditProfile({
      provider_type: 'local',
      image_ref: null,
      network_policy: 'none',
      config_json: { sandbox: { engine: 'mxc' }, workspace_folder_id: WORKSPACE_FOLDER.id },
    })

    await wrapper.find('form').trigger('submit')
    await flush()

    expect(wrapper.text()).toContain('no longer in the allowlist')
    expect(wrapper.text()).not.toContain('backend raw detail')
  })
})
