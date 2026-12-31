import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

const { mockGet } = vi.hoisted(() => ({ mockGet: vi.fn() }))

vi.mock('../lib/api/client', () => ({
  api: {
    GET: mockGet,
    POST: vi.fn(),
    PUT: vi.fn(),
    PATCH: vi.fn(),
    DELETE: vi.fn(),
  },
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
}))

import ComponentsView from '../views/ComponentsView.vue'
import AppSelect from '../components/shared/AppSelect.vue'

const RECORD_FIELD_PROVENANCE = {
  stack_tuple: 'declared',
  stack_name: 'declared',
  stack_status: 'declared',
  stack_versions: 'declared',
  status: 'declared',
  compatible: 'derived',
  versions: 'declared',
  reason: 'declared',
  reference: 'derived',
}

const DECISION_FIELD_PROVENANCE = {
  component_id: 'declared',
  component_name: 'declared',
  compatible: 'derived',
  reason: 'derived',
  code: 'derived',
  declared_versions: 'declared',
  reference: 'derived',
}

const TS_STACK_VERSIONS = { language: '6.0.2', toolchain: '12.31.0', package_manager: '12.31.0', test: '5.1.2', lint: '10.17.0' }
const PY_STACK_VERSIONS = { language: '3.12.4', toolchain: '0.11.13', package_manager: '0.11.13', test: '9.1.1', lint: '0.17.8' }

function ok<T>(data: T) {
  return { data, error: undefined, response: { status: 200 } }
}

function component(overrides: Record<string, unknown> = {}) {
  return {
    id: 'control_plane',
    name: 'Farna Control application',
    status: 'present',
    version: '9.9.9',
    version_source: null,
    digest: 'sha256:' + 'd'.repeat(64),
    digest_pinned: true,
    licence: 'BUSL-1.1',
    licence_links: [
      {
        licence: 'BUSL-1.1',
        url: 'https://github.com/farnalabs/farna-control/blob/main/LICENSE',
      },
    ],
    pin_source: 'published image ghcr.io/farnalabs/farna-control',
    note: null,
    pending_reason: null,
    curatorial_health: { state: 'complete', reasons: [] },
    compatibility: [
      {
        stack_tuple: 'typescript-pnpm-vitest',
        stack_name: 'TypeScript with pnpm and vitest',
        stack_status: 'supported',
        stack_versions: { language: '6.0.2', toolchain: '12.31.0', package_manager: '12.31.0', test: '5.1.2', lint: '10.17.0' },
        status: 'compatible',
        compatible: true,
        versions: ['6.0.2'],
        reason: null,
        reference: 'version_manifest.components.control_plane.compatibility:typescript-pnpm-vitest',
        provenance: 'declared',
        field_provenance: RECORD_FIELD_PROVENANCE,
      },
      {
        stack_tuple: 'python-uv-pytest',
        stack_name: 'Python with uv and pytest',
        stack_status: 'not_yet_supported',
        stack_versions: { language: '3.12.4', toolchain: '0.11.13', package_manager: '0.11.13', test: '9.1.1', lint: '0.17.8' },
        status: 'incompatible',
        compatible: false,
        versions: [],
        reason: 'The Python with uv and pytest stack tuple is not supported yet, so it cannot be used until its base end-to-end proof cell is recorded.',
        reference: 'version_manifest.components.control_plane.compatibility:python-uv-pytest',
        provenance: 'declared',
        field_provenance: RECORD_FIELD_PROVENANCE,
      },
    ],
    ...overrides,
  }
}

function delta(overrides: Record<string, unknown> = {}) {
  return {
    port: 'tracker',
    contract_version: '1.0',
    adapter_identifier: 'linear',
    adapter_version: '1',
    capability: 'work_item.list',
    requirement: 'optional',
    reason: 'The tracker is addressed by issue reference and does not list work items.',
    effect: 'The run proceeds without work-item listing; ticket read, link and write remain available.',
    reference: 'version_manifest.capability_deltas:tracker:linear:work_item.list',
    source_identity: 'linear tracker',
    ...overrides,
  }
}

function inventory(overrides: Record<string, unknown> = {}) {
  return {
    schema_version: 3,
    reference_stack: {
      id: 'beta-reference-stack',
      name: 'Beta reference stack',
      version: '1.0.0',
      stack_tuple: 'python-uv-pytest',
    },
    supported_stack_tuples: [
      {
        id: 'typescript-pnpm-vitest',
        name: 'TypeScript with pnpm and vitest',
        milestone: 'v1',
        status: 'supported',
        versions: TS_STACK_VERSIONS,
        support_window: 'Node 26 with TypeScript 6.0 through 6.x',
        repository_probe: 'Pass',
        declined_outcome: 'Decline with a named reason',
        proof_cell: 'typescript-pnpm-vitest-base',
        pending_reason: null,
      },
    ],
    declared_stack_tuples: [
      {
        id: 'python-uv-pytest',
        name: 'Python with uv and pytest',
        milestone: 'Beta',
        status: 'not_yet_supported',
        versions: PY_STACK_VERSIONS,
        support_window: 'Python 3.12 through 3.14',
        repository_probe: 'Pass',
        declined_outcome: 'Decline with a named reason',
        proof_cell: 'beta-reference-stack-base',
        pending_reason: 'A passing base end-to-end proof cell is not recorded yet.',
      },
    ],
    components: [
      component(),
      component({
        id: 'queue',
        name: 'Queue',
        version: '8-alpine',
        version_source: 'docker-compose.yml image tag',
        digest: null,
        digest_pinned: false,
        licence: 'AGPLv3 / RSALv2 / SSPLv1',
        licence_links: [
          {
            licence: 'AGPLv3 / RSALv2 / SSPLv1',
            url: 'https://redis.io/legal/licenses/',
          },
        ],
        pin_source: null,
        note: 'The reference stack licence policy blocks this component.',
        curatorial_health: {
          state: 'needs_attention',
          reasons: ['image digest is not pinned', 'curator note recorded'],
        },
        compatibility: [
          {
            stack_tuple: 'typescript-pnpm-vitest',
            stack_name: 'TypeScript with pnpm and vitest',
            stack_status: 'supported',
            stack_versions: TS_STACK_VERSIONS,
            status: 'incompatible',
            compatible: false,
            versions: [],
            reason: 'The reference stack licence policy blocks the Redis 8 queue.',
            reference: 'version_manifest.components.queue.compatibility:typescript-pnpm-vitest',
            provenance: 'declared',
            field_provenance: RECORD_FIELD_PROVENANCE,
          },
          {
            stack_tuple: 'python-uv-pytest',
            stack_name: 'Python with uv and pytest',
            stack_status: 'not_yet_supported',
            stack_versions: PY_STACK_VERSIONS,
            status: 'incompatible',
            compatible: false,
            versions: [],
            reason: 'The reference stack licence policy blocks the Redis 8 queue.',
            reference: 'version_manifest.components.queue.compatibility:python-uv-pytest',
            provenance: 'declared',
            field_provenance: RECORD_FIELD_PROVENANCE,
          },
        ],
      }),
      component({
        id: 'runner_service',
        name: 'Runner service',
        status: 'pending',
        version: null,
        version_source: null,
        digest: null,
        digest_pinned: false,
        pin_source: null,
        pending_reason: 'The reference runner image is not built yet.',
        curatorial_health: { state: 'pending', reasons: ['The reference runner image is not built yet.'] },
        compatibility: [
          {
            stack_tuple: 'typescript-pnpm-vitest',
            stack_name: 'TypeScript with pnpm and vitest',
            stack_status: 'supported',
            stack_versions: TS_STACK_VERSIONS,
            status: 'incompatible',
            compatible: false,
            versions: [],
            reason: 'The reference runner image is not built yet.',
            reference: 'version_manifest.components.runner_service.compatibility:typescript-pnpm-vitest',
            provenance: 'declared',
            field_provenance: RECORD_FIELD_PROVENANCE,
          },
          {
            stack_tuple: 'python-uv-pytest',
            stack_name: 'Python with uv and pytest',
            stack_status: 'not_yet_supported',
            stack_versions: PY_STACK_VERSIONS,
            status: 'incompatible',
            compatible: false,
            versions: [],
            reason: 'The reference runner image is not built yet.',
            reference: 'version_manifest.components.runner_service.compatibility:python-uv-pytest',
            provenance: 'declared',
            field_provenance: RECORD_FIELD_PROVENANCE,
          },
        ],
      }),
    ],
    capability_deltas: [delta()],
    curatorial_health_signal: 'curation_only',
    curatorial_health_note: 'Curatorial health is a curation signal about the component record, not a readiness assessment.',
    ...overrides,
  }
}

function decision(overrides: Record<string, unknown> = {}) {
  return {
    component_id: 'control_plane',
    component_name: 'Farna Control application',
    compatible: true,
    reason: null,
    code: null,
    declared_versions: ['6.0.2'],
    reference: 'version_manifest.components.control_plane.compatibility:typescript-pnpm-vitest',
    provenance: 'declared',
    field_provenance: DECISION_FIELD_PROVENANCE,
    ...overrides,
  }
}

function compatibilityReport(overrides: Record<string, unknown> = {}) {
  return {
    stack_tuple: 'typescript-pnpm-vitest',
    stack_name: 'TypeScript with pnpm and vitest',
    stack_status: 'supported',
    version: '6.0.2',
    selection_allowed: false,
    components: [
      decision(),
      decision({
        component_id: 'queue',
        component_name: 'Queue',
        compatible: false,
        reason:
          'Queue cannot be used with TypeScript with pnpm and vitest (typescript-pnpm-vitest) version 6.0.2: The reference stack licence policy blocks the Redis 8 queue.',
        code: 'component_compatibility.declaration_incompatible',
        declared_versions: [],
        reference: 'version_manifest.components.queue.compatibility:typescript-pnpm-vitest',
      }),
    ],
    ...overrides,
  }
}

function mockComponentsWithReport(
  value: unknown,
  buildReport: (stackTuple: string, version: string) => unknown = () => compatibilityReport(),
) {
  mockGet.mockImplementation((path: string, options?: { params?: { query?: { stack_tuple?: string; version?: string } } }) => {
    if (path === '/api/v1/components/compatibility') {
      const query = options?.params?.query ?? {}
      return Promise.resolve(ok(buildReport(query.stack_tuple ?? '', query.version ?? '')))
    }
    return Promise.resolve(ok(value))
  })
}

async function mountView() {
  const wrapper = mount(ComponentsView)
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  mockGet.mockReset()
})

describe('ComponentsView (COMP-01, COMP-02, COMP-04, COMP-05)', () => {
  it('renders every installed component field from a seeded inventory', async () => {
    mockGet.mockResolvedValue(ok(inventory()))

    const wrapper = await mountView()

    expect(mockGet).toHaveBeenCalledWith('/api/v1/components')
    expect(wrapper.get('[data-testid="components-page"]').text()).toContain('Components')
    expect(wrapper.get('[data-testid="components-reference-stack-name"]').text()).toBe('Beta reference stack')
    expect(wrapper.get('[data-testid="components-reference-stack-version"]').text()).toBe('1.0.0')
    expect(wrapper.get('[data-testid="components-stack-tuple"]').text()).toBe('python-uv-pytest')

    const supported = wrapper.get('[data-testid="components-stack-tuple-typescript-pnpm-vitest"]')
    expect(supported.text()).toContain('TypeScript with pnpm and vitest')
    expect(supported.text()).toContain('6.0.2')
    expect(supported.text()).toContain('typescript-pnpm-vitest-base')
    const declared = wrapper.get('[data-testid="components-declared-stack-tuples"]')
    expect(declared.text()).toContain('A passing base end-to-end proof cell is not recorded yet.')

    const application = wrapper.get('[data-testid="components-item-control_plane"]')
    expect(application.text()).toContain('Farna Control application')
    expect(application.text()).toContain('Present')
    expect(application.get('[data-testid="components-item-version"]').text()).toBe('9.9.9')
    expect(application.get('[data-testid="components-item-digest"]').text()).toBe('sha256:' + 'd'.repeat(64))
    expect(application.get('[data-testid="components-item-licence"]').text()).toBe('BUSL-1.1')
    const applicationLicenceLink = application.get('[data-testid="components-item-licence-link"]')
    expect(applicationLicenceLink.attributes('href')).toBe('https://github.com/farnalabs/farna-control/blob/main/LICENSE')
    expect(applicationLicenceLink.attributes('target')).toBe('_blank')
    expect(applicationLicenceLink.attributes('rel')).toBe('noopener noreferrer')
    expect(applicationLicenceLink.attributes('aria-label')).toBe(
      'Licence link for Farna Control application: BUSL-1.1 (opens in a new tab)',
    )
    expect(applicationLicenceLink.text()).toBe('BUSL-1.1')
    expect(application.get('[data-testid="components-item-pin-source"]').text()).toBe('published image ghcr.io/farnalabs/farna-control')
    expect(application.get('[data-testid="components-item-curatorial-health"]').text()).toContain('Complete')
    expect(application.get('[data-testid="components-item-status"]').text()).toBe('Present')

    const queue = wrapper.get('[data-testid="components-item-queue"]')
    expect(queue.get('[data-testid="components-item-version"]').text()).toBe('8-alpine')
    expect(queue.get('[data-testid="components-item-digest"]').text()).toBe('Not pinned')
    expect(queue.get('[data-testid="components-item-licence"]').text()).toBe('AGPLv3 / RSALv2 / SSPLv1')
    expect(queue.get('[data-testid="components-item-licence-link"]').attributes('href')).toBe('https://redis.io/legal/licenses/')
    expect(queue.get('[data-testid="components-item-curatorial-health"]').text()).toContain('Needs attention')
    expect(queue.get('[data-testid="components-item-curatorial-health"]').text()).toContain('image digest is not pinned')

    const runner = wrapper.get('[data-testid="components-item-runner_service"]')
    expect(runner.get('[data-testid="components-item-version"]').text()).toBe('Not recorded')
    expect(runner.get('[data-testid="components-item-status"]').text()).toBe('Pending')
    expect(runner.text()).toContain('The reference runner image is not built yet.')

    expect(wrapper.get('[data-testid="components-capability-deltas"]').text()).toContain('linear tracker is missing the optional capability work_item.list')
    expect(wrapper.findAll('[data-testid="components-capability-delta-row"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="components-curatorial-health-note"]').text()).toContain('not a readiness assessment')
  })

  it('renders a seeded capability delta naming its source capability and effect in one sentence', async () => {
    mockGet.mockResolvedValue(ok(inventory()))

    const wrapper = await mountView()

    const row = wrapper.get('[data-testid="components-capability-delta-row"]')
    expect(row.text()).toBe('linear tracker is missing the optional capability work_item.list, so the run proceeds without work-item listing; ticket read, link and write remain available.')
    expect(row.text()).not.toContain('Adapter')
    expect(row.text()).not.toContain('Port')
  })

  it('renders a required capability delta with the required wording', async () => {
    mockGet.mockResolvedValue(
      ok(
        inventory({
          capability_deltas: [
            delta({
              port: 'source_host',
              adapter_identifier: 'github',
              capability: 'repo.write',
              requirement: 'required',
              effect: 'Writes are refused and the run stops before writing.',
              source_identity: 'github source host',
            }),
          ],
        }),
      ),
    )

    const wrapper = await mountView()

    const row = wrapper.get('[data-testid="components-capability-delta-row"]')
    expect(row.text()).toBe('github source host is missing the required capability repo.write, so writes are refused and the run stops before writing.')
  })

  it('renders explicit placeholders when a capability delta reports no source capability requirement or effect', async () => {
    mockGet.mockResolvedValue(
      ok(
        inventory({
          capability_deltas: [
            delta({
              port: '',
              contract_version: '',
              adapter_identifier: '',
              adapter_version: '',
              capability: '',
              requirement: 'optional',
              reason: '',
              effect: '',
              reference: '',
              source_identity: '',
            }),
          ],
        }),
      ),
    )

    const wrapper = await mountView()

    const row = wrapper.get('[data-testid="components-capability-delta-row"]')
    expect(row.text()).toContain('An unreported source')
    expect(row.text()).toContain('an unreported capability')
    expect(row.text()).toContain('its effect is not reported')
    expect(wrapper.find('[data-testid="components-capability-deltas-empty"]').exists()).toBe(false)
  })

  it('renders the empty capability delta state when no deltas were recorded', async () => {
    mockGet.mockResolvedValue(ok(inventory({ capability_deltas: [] })))

    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="components-capability-deltas-empty"]').text()).toBe('No absent or degraded optional capabilities are recorded.')
    expect(wrapper.find('[data-testid="components-capability-delta-row"]').exists()).toBe(false)
  })

  it('shows a retryable error when the components inventory cannot be loaded', async () => {
    mockGet.mockResolvedValueOnce({ data: undefined, error: 'inventory unavailable', response: { status: 500 } })
    mockGet.mockResolvedValueOnce(ok(inventory()))

    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="components-error"]').text()).toContain('inventory unavailable')
    await wrapper.get('[data-testid="components-retry"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="components-error"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="components-list"]').text()).toContain('Farna Control application')
  })

  it('shows an error when the inventory response is incomplete', async () => {
    mockGet.mockResolvedValue(ok({ items: [], total: 0 }))

    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="components-error"]').text()).toContain('The components inventory response was incomplete.')
    expect(wrapper.find('[data-testid="components-list"]').exists()).toBe(false)
  })

  it('renders the empty supported stack tuple state when none are supported', async () => {
    mockGet.mockResolvedValue(ok(inventory({ supported_stack_tuples: [], declared_stack_tuples: [], components: [] })))

    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="components-supported-stack-tuples-empty"]').text()).toBe('No supported stack tuples are recorded yet.')
    expect(wrapper.find('[data-testid="components-declared-stack-tuples"]').exists()).toBe(false)
  })

  it('shows an error when the inventory response is not an object', async () => {
    mockGet.mockResolvedValue(ok('not-an-object'))

    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="components-error"]').text()).toContain('The components inventory response was incomplete.')
  })

  it('shows a retryable error when the components request rejects', async () => {
    mockGet.mockRejectedValue(new Error('network down'))

    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="components-error"]').text()).toContain('network down')
  })

  it('renders version source fallbacks and a pending curatorial health state', async () => {
    mockGet.mockResolvedValue(
      ok(
        inventory({
          supported_stack_tuples: [
            {
              id: 'typescript-pnpm-vitest',
              name: 'TypeScript with pnpm and vitest',
              milestone: 'v1',
              status: 'supported',
              versions: { language: '6.0.2', toolchain: null, package_manager: '12.31.0', test: '5.1.2', lint: '10.17.0' },
              support_window: null,
              repository_probe: null,
              declined_outcome: null,
              proof_cell: null,
              pending_reason: null,
            },
          ],
          declared_stack_tuples: [
            {
              id: 'python-uv-pytest',
              name: 'Python with uv and pytest',
              milestone: 'Beta',
              status: 'planned',
              versions: {},
              support_window: null,
              repository_probe: null,
              declined_outcome: null,
              proof_cell: null,
              pending_reason: null,
            },
          ],
          components: [
            component({
              id: 'worker',
              name: 'Worker',
              status: 'pending',
              version: null,
              version_source: 'backend/pyproject.toml [project].version',
              digest: null,
              digest_pinned: false,
              pending_reason: 'pending reason',
              curatorial_health: { state: 'pending', reasons: ['pending reason'] },
              compatibility: [
                {
                  stack_tuple: 'typescript-pnpm-vitest',
                  stack_name: 'TypeScript with pnpm and vitest',
                  stack_status: 'supported',
                  stack_versions: { language: '6.0.2', toolchain: null, package_manager: '12.31.0', test: '5.1.2', lint: '10.17.0' },
                  status: 'compatible',
                  compatible: true,
                  versions: ['6.0.2'],
                  reason: null,
                  reference: 'version_manifest.components.worker.compatibility:typescript-pnpm-vitest',
                  provenance: 'declared',
                  field_provenance: RECORD_FIELD_PROVENANCE,
                },
                {
                  stack_tuple: 'python-uv-pytest',
                  stack_name: 'Python with uv and pytest',
                  stack_status: 'planned',
                  stack_versions: { language: null, toolchain: null, package_manager: null, test: null, lint: null },
                  status: 'incompatible',
                  compatible: false,
                  versions: [],
                  reason: 'The stack tuple is planned and not supported yet.',
                  reference: 'version_manifest.components.worker.compatibility:python-uv-pytest',
                  provenance: 'declared',
                  field_provenance: RECORD_FIELD_PROVENANCE,
                },
              ],
            }),
          ],
          capability_deltas: [],
        }),
      ),
    )

    const wrapper = await mountView()

    const supported = wrapper.get('[data-testid="components-stack-tuple-typescript-pnpm-vitest"]')
    expect(supported.text()).toContain('Not recorded')
    expect(wrapper.get('[data-testid="components-declared-stack-tuples"]').text()).toContain('Planned')
    const worker = wrapper.get('[data-testid="components-item-worker"]')
    expect(worker.get('[data-testid="components-item-version"]').text()).toBe('From backend/pyproject.toml [project].version')
    expect(worker.get('[data-testid="components-item-curatorial-health"]').text()).toContain('Pending')
    expect(wrapper.get('[data-testid="components-capability-deltas-empty"]').text()).toBe('No absent or degraded optional capabilities are recorded.')
  })

  it('labels curatorial health as a curation signal and not a readiness check', async () => {
    mockGet.mockResolvedValue(ok(inventory()))

    const wrapper = await mountView()

    const note = wrapper.get('[data-testid="components-curatorial-health-note"]')
    expect(note.text()).toContain('curation signal')
    expect(note.text()).toContain('not a readiness assessment')
  })

  it('renders each component compatibility declaration per stack and version with the recorded reason', async () => {
    mockComponentsWithReport(inventory())

    const wrapper = await mountView()

    const application = wrapper.get('[data-testid="components-item-control_plane"]')
    const applicationRows = application.findAll('[data-testid="components-compatibility-row"]')
    expect(applicationRows).toHaveLength(2)
    expect(applicationRows[0].text()).toContain('TypeScript with pnpm and vitest')
    expect(applicationRows[0].text()).toContain('Declared compatible')
    expect(applicationRows[0].get('[data-testid="components-compatibility-stack-status"]').text()).toBe('Supported')
    expect(applicationRows[0].text()).toContain('Versions: 6.0.2')
    expect(applicationRows[1].text()).toContain('Python with uv and pytest')
    expect(applicationRows[1].text()).toContain('Declared not compatible')
    expect(applicationRows[1].get('[data-testid="components-compatibility-stack-status"]').text()).toBe('Not yet supported')
    expect(applicationRows[1].get('[data-testid="components-compatibility-reason"]').text()).toContain('is not supported yet')
    expect(applicationRows[1].find('[data-testid="components-compatibility-versions"]').exists()).toBe(false)

    const queue = wrapper.get('[data-testid="components-item-queue"]')
    const queueRow = queue.get('[data-testid="components-compatibility-row"]')
    expect(queueRow.text()).toContain('Declared not compatible')
    expect(queueRow.get('[data-testid="components-compatibility-reason"]').text()).toBe('The reference stack licence policy blocks the Redis 8 queue.')
    expect(wrapper.get('[data-testid="components-compatibility-basis"]').text()).toContain('not a runtime compatibility check')
  })

  it('rejects a compatible declaration on an unsupported stack tuple instead of showing a success badge', async () => {
    mockComponentsWithReport(
      inventory({
        components: [
          component({
            id: 'stale_component',
            name: 'Stale component',
            compatibility: [
              {
                stack_tuple: 'python-uv-pytest',
                stack_name: 'Python with uv and pytest',
                stack_status: 'not_yet_supported',
                stack_versions: PY_STACK_VERSIONS,
                status: 'compatible',
                compatible: true,
                versions: ['3.12.4'],
                reason: null,
                reference: 'version_manifest.components.stale_component.compatibility:python-uv-pytest',
                provenance: 'declared',
                field_provenance: RECORD_FIELD_PROVENANCE,
              },
            ],
          }),
        ],
      }),
    )

    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="components-error"]').text()).toContain('The components inventory response was incomplete.')
    expect(wrapper.find('[data-testid="components-list"]').exists()).toBe(false)
  })

  it('explains a compatible selection and the reason an incompatible component cannot be used', async () => {
    mockComponentsWithReport(inventory())

    const wrapper = await mountView()

    expect(wrapper.findComponent(AppSelect).props('modelValue')).toBe('typescript-pnpm-vitest')
    expect((wrapper.get('[data-testid="components-compatibility-version-input"]').element as HTMLInputElement).value).toBe('6.0.2')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/components/compatibility', {
      params: { query: { stack_tuple: 'typescript-pnpm-vitest', version: '6.0.2' } },
    })
    const results = wrapper.findAll('[data-testid="components-compatibility-result"]')
    expect(results[0].text()).toContain('Farna Control application')
    expect(results[0].text()).toContain('Declared compatible')
    expect(results[1].text()).toContain('Queue')
    expect(results[1].text()).toContain('Declared not compatible')
    expect(results[1].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('licence policy blocks the Redis 8 queue')
  })

  it('names the reason an unsupported version cannot be used', async () => {
    mockComponentsWithReport(inventory(), (_stackTuple, version) =>
      compatibilityReport({
        version,
        components: [
          decision({
            compatible: false,
            reason: `Farna Control application is not declared compatible with version ${version.trim()} of TypeScript with pnpm and vitest (typescript-pnpm-vitest); declared compatible version(s): 6.0.2.`,
            code: 'component_compatibility.version_not_supported',
            declared_versions: ['6.0.2'],
          }),
        ],
      }),
    )

    const wrapper = await mountView()
    await wrapper.get('[data-testid="components-compatibility-version-input"]').setValue('9.9.9')
    await flushPromises()

    const results = wrapper.findAll('[data-testid="components-compatibility-result"]')
    expect(results[0].get('[data-testid="components-compatibility-result-status"]').text()).toBe('Declared not compatible')
    expect(results[0].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('9.9.9')
    expect(results[0].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('6.0.2')
  })

  it('names the reason a declared stack tuple that is not supported yet cannot be used', async () => {
    mockComponentsWithReport(inventory(), (stackTuple) =>
      stackTuple === 'python-uv-pytest'
        ? compatibilityReport({
            stack_tuple: 'python-uv-pytest',
            stack_name: 'Python with uv and pytest',
            stack_status: 'not_yet_supported',
            version: '3.12.4',
            components: [
              decision({
                compatible: false,
                reason: 'Python with uv and pytest (python-uv-pytest) is not supported yet and cannot be used: A passing base end-to-end proof cell is not recorded yet.',
                code: 'component_compatibility.stack_not_supported',
                declared_versions: ['3.12.4'],
              }),
            ],
          })
        : compatibilityReport(),
    )

    const wrapper = await mountView()
    wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', 'python-uv-pytest')
    await flushPromises()

    expect((wrapper.get('[data-testid="components-compatibility-version-input"]').element as HTMLInputElement).value).toBe('3.12.4')
    const results = wrapper.findAll('[data-testid="components-compatibility-result"]')
    expect(results[0].text()).toContain('Declared not compatible')
    expect(results[0].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('Python with uv and pytest')
    expect(results[0].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('not supported yet')
    expect(results[0].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('A passing base end-to-end proof cell is not recorded yet.')
  })

  it('explains an empty version selection', async () => {
    mockComponentsWithReport(inventory(), (_stackTuple, version) =>
      compatibilityReport({
        version: version.trim(),
        components: [
          decision({
            compatible: false,
            reason: 'Farna Control application is not declared compatible with version  of TypeScript with pnpm and vitest (typescript-pnpm-vitest); declared compatible version(s): 6.0.2.',
            code: 'component_compatibility.version_not_supported',
            declared_versions: ['6.0.2'],
          }),
        ],
      }),
    )

    const wrapper = await mountView()
    await wrapper.get('[data-testid="components-compatibility-version-input"]').setValue('   ')
    await flushPromises()

    const result = wrapper.get('[data-testid="components-compatibility-result"]')
    expect(result.text()).toContain('Declared not compatible')
    expect(result.get('[data-testid="components-compatibility-result-reason"]').text()).toContain('is not declared compatible with version')
    expect(result.get('[data-testid="components-compatibility-result-reason"]').text()).toContain('6.0.2')
  })

  it('explains a component with no compatibility declaration for the selected stack', async () => {
    mockComponentsWithReport(
      inventory(),
      () =>
        compatibilityReport({
          components: [
            decision({
              component_id: 'worker',
              component_name: 'Worker',
              compatible: false,
              reason: 'Worker does not declare compatibility with the TypeScript with pnpm and vitest (typescript-pnpm-vitest) stack.',
              code: 'component_compatibility.declaration_incompatible',
              declared_versions: [],
              reference: '',
            }),
          ],
        }),
    )

    const wrapper = await mountView()

    const result = wrapper.get('[data-testid="components-compatibility-result"]')
    expect(result.text()).toContain('Declared not compatible')
    expect(result.get('[data-testid="components-compatibility-result-reason"]').text()).toBe(
      'Worker does not declare compatibility with the TypeScript with pnpm and vitest (typescript-pnpm-vitest) stack.',
    )
  })

  it('explains an undeclared selected stack tuple', async () => {
    mockComponentsWithReport(inventory(), (stackTuple) =>
      compatibilityReport({
        stack_tuple: stackTuple,
        stack_name: null,
        stack_status: null,
        version: '',
        components: [
          decision({
            compatible: false,
            reason: `The stack tuple '${stackTuple}' is not declared in the pinned version manifest.`,
            code: 'component_compatibility.stack_not_declared',
            declared_versions: [],
            reference: '',
          }),
        ],
      }),
    )

    const wrapper = await mountView()
    wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', 'unknown-stack')
    await flushPromises()

    const result = wrapper.get('[data-testid="components-compatibility-result"]')
    expect(result.text()).toContain('Declared not compatible')
    expect(result.get('[data-testid="components-compatibility-result-reason"]').text()).toBe(
      "The stack tuple 'unknown-stack' is not declared in the pinned version manifest.",
    )
  })

  it('explains a declared stack with no recorded pending reason and no language version', async () => {
    mockComponentsWithReport(
      inventory({
        supported_stack_tuples: [],
        declared_stack_tuples: [
          {
            id: 'python-uv-pytest',
            name: 'Python with uv and pytest',
            milestone: 'Beta',
            status: 'planned',
            versions: {},
            support_window: null,
            repository_probe: null,
            declined_outcome: null,
            proof_cell: null,
            pending_reason: null,
          },
        ],
        components: [],
      }),
      () =>
        compatibilityReport({
          stack_tuple: 'python-uv-pytest',
          stack_name: 'Python with uv and pytest',
          stack_status: 'planned',
          version: '',
          components: [
            decision({
              compatible: false,
              reason: 'Python with uv and pytest (python-uv-pytest) is not supported yet and cannot be used: no passing end-to-end proof is recorded yet.',
              code: 'component_compatibility.stack_not_supported',
              declared_versions: [],
            }),
          ],
        }),
    )

    const wrapper = await mountView()

    expect((wrapper.get('[data-testid="components-compatibility-version-input"]').element as HTMLInputElement).value).toBe('')
    const result = wrapper.get('[data-testid="components-compatibility-result"]')
    expect(result.text()).toContain('Declared not compatible')
    expect(result.get('[data-testid="components-compatibility-result-reason"]').text()).toContain('no passing end-to-end proof is recorded yet.')
  })

  it('renders compatibility declarations with empty version lists without crashing', async () => {
    mockComponentsWithReport(inventory())

    const wrapper = await mountView()

    const queue = wrapper.get('[data-testid="components-item-queue"]')
    const queueRow = queue.get('[data-testid="components-compatibility-row"]')
    expect(queueRow.text()).toContain('Declared not compatible')
    expect(queue.find('[data-testid="components-compatibility-versions"]').exists()).toBe(false)
  })

  it('rejects a stale inventory response with schema_version 2 or a component missing compatibility', async () => {
    mockGet.mockResolvedValue(ok(inventory({ schema_version: 2 })))
    const stale = await mountView()
    expect(stale.get('[data-testid="components-error"]').text()).toContain('The components inventory response was incomplete.')
    expect(stale.find('[data-testid="components-list"]').exists()).toBe(false)

    const missingCompatibility = { ...component(), compatibility: undefined }
    mockGet.mockResolvedValue(ok(inventory({ components: [missingCompatibility] })))
    const incomplete = await mountView()
    expect(incomplete.get('[data-testid="components-error"]').text()).toContain('The components inventory response was incomplete.')
    expect(incomplete.find('[data-testid="components-list"]').exists()).toBe(false)
  })

  it('shows the compatibility loading state while the report is pending', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/components/compatibility') return new Promise(() => {})
      return Promise.resolve(ok(inventory()))
    })

    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="components-compatibility-loading"]').text()).toBe('Checking compatibility...')
  })

  it('shows a compatibility load error while the component inventory still renders', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/components/compatibility') {
        return Promise.resolve({ data: undefined, error: 'compat down', response: { status: 500 } })
      }
      return Promise.resolve(ok(inventory()))
    })

    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="components-compatibility-error"]').text()).toContain('Compatibility could not be checked: compat down')
    expect(wrapper.find('[data-testid="components-list"]').exists()).toBe(true)
  })

  it('clears previously loaded compatibility results when a later load fails', async () => {
    let compatibilityCalls = 0
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/components/compatibility') {
        compatibilityCalls += 1
        if (compatibilityCalls === 1) return Promise.resolve(ok(compatibilityReport()))
        return Promise.resolve({ data: undefined, error: 'compat down', response: { status: 500 } })
      }
      return Promise.resolve(ok(inventory()))
    })

    const wrapper = await mountView()
    expect(wrapper.findAll('[data-testid="components-compatibility-result"]').length).toBeGreaterThan(0)

    await wrapper.get('[data-testid="components-compatibility-version-input"]').setValue('9.9.9')
    await flushPromises()

    expect(wrapper.find('[data-testid="components-compatibility-result"]').exists()).toBe(false)
    const alert = wrapper.get('[data-testid="components-compatibility-error"]')
    expect(alert.text()).toContain('Compatibility could not be checked: compat down')
    expect(alert.attributes('role')).toBe('alert')
    expect(alert.attributes('aria-live')).toBe('assertive')
  })

  it('announces a compatibility load error assertively and retries on demand', async () => {
    let compatibilityCalls = 0
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/components/compatibility') {
        compatibilityCalls += 1
        if (compatibilityCalls === 1) {
          return Promise.resolve({ data: undefined, error: 'compat down', response: { status: 500 } })
        }
        return Promise.resolve(ok(compatibilityReport()))
      }
      return Promise.resolve(ok(inventory()))
    })

    const wrapper = await mountView()

    const alert = wrapper.get('[data-testid="components-compatibility-error"]')
    expect(alert.attributes('role')).toBe('alert')
    expect(alert.attributes('aria-live')).toBe('assertive')
    expect(alert.text()).toContain('Compatibility could not be checked: compat down')
    expect(wrapper.find('[data-testid="components-compatibility-result"]').exists()).toBe(false)

    await wrapper.get('[data-testid="components-compatibility-retry"]').trigger('click')
    await flushPromises()

    expect(compatibilityCalls).toBe(2)
    expect(wrapper.find('[data-testid="components-compatibility-error"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="components-compatibility-result"]').length).toBeGreaterThan(0)
  })

  it('does not refetch compatibility on retry when no stack tuple is selected', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/components/compatibility') {
        return Promise.resolve({ data: undefined, error: 'compat down', response: { status: 500 } })
      }
      return Promise.resolve(ok(inventory()))
    })

    const wrapper = await mountView()
    expect(wrapper.get('[data-testid="components-compatibility-error"]').text()).toContain('compat down')
    const callsBefore = mockGet.mock.calls.filter(([path]) => path === '/api/v1/components/compatibility').length

    wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', '')
    await flushPromises()
    await wrapper.get('[data-testid="components-compatibility-retry"]').trigger('click')
    await flushPromises()

    const callsAfter = mockGet.mock.calls.filter(([path]) => path === '/api/v1/components/compatibility').length
    expect(callsAfter).toBe(callsBefore)
  })

  it('shows an incomplete compatibility response error', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/components/compatibility') return Promise.resolve(ok({ items: [] }))
      return Promise.resolve(ok(inventory()))
    })

    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="components-compatibility-error"]').text()).toContain('The compatibility response was incomplete.')
  })

  it('shows an incomplete compatibility response error for a non-object response', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/components/compatibility') return Promise.resolve(ok('bad-response'))
      return Promise.resolve(ok(inventory()))
    })

    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="components-compatibility-error"]').text()).toContain('The compatibility response was incomplete.')
  })

  it('shows a compatibility network error when the report request rejects', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/components/compatibility') return Promise.reject(new Error('compat network down'))
      return Promise.resolve(ok(inventory()))
    })

    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="components-compatibility-error"]').text()).toContain('compat network down')
  })

  it('exposes no stack tuples before the inventory loads', async () => {
    mockGet.mockReturnValue(new Promise(() => {}))

    const wrapper = mount(ComponentsView)
    const vm = wrapper.vm as unknown as { allStackTuples: unknown[] }

    expect(vm.allStackTuples).toEqual([])
  })

  it('does not request a report when the selected stack tuple is cleared', async () => {
    mockComponentsWithReport(inventory())

    const wrapper = await mountView()
    const callsBefore = mockGet.mock.calls.length
    wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', '')
    await flushPromises()

    expect(mockGet.mock.calls.length).toBe(callsBefore)
    expect(wrapper.get('[data-testid="components-compatibility-result"]').text()).toContain('Farna Control application')
  })

  it('keeps the latest compatibility report when an earlier request resolves later', async () => {
    let resolveEarlier: ((value: unknown) => void) | undefined
    let resolveLatest: ((value: unknown) => void) | undefined
    let reportCalls = 0
    mockGet.mockImplementation((path: string) => {
      if (path !== '/api/v1/components/compatibility') return Promise.resolve(ok(inventory()))
      reportCalls += 1
      if (reportCalls === 1) return Promise.resolve(ok(compatibilityReport()))
      if (reportCalls === 2) return new Promise((resolve) => { resolveEarlier = resolve })
      return new Promise((resolve) => { resolveLatest = resolve })
    })

    const wrapper = await mountView()
    await wrapper.get('[data-testid="components-compatibility-version-input"]').setValue('1.0.0')
    await flushPromises()
    await wrapper.get('[data-testid="components-compatibility-version-input"]').setValue('2.0.0')
    await flushPromises()

    resolveLatest!(ok(compatibilityReport({ version: '2.0.0', components: [decision({ component_id: 'postgres', component_name: 'PostgreSQL' })] })))
    await flushPromises()
    expect(wrapper.get('[data-testid="components-compatibility-result-name"]').text()).toBe('PostgreSQL')

    resolveEarlier!(ok(compatibilityReport({ version: '1.0.0' })))
    await flushPromises()
    expect(wrapper.get('[data-testid="components-compatibility-result-name"]').text()).toBe('PostgreSQL')
  })

  it('ignores a stale compatibility request failure after a newer report resolved', async () => {
    let rejectEarlier: ((reason: Error) => void) | undefined
    let resolveLatest: ((value: unknown) => void) | undefined
    let reportCalls = 0
    mockGet.mockImplementation((path: string) => {
      if (path !== '/api/v1/components/compatibility') return Promise.resolve(ok(inventory()))
      reportCalls += 1
      if (reportCalls === 1) return Promise.resolve(ok(compatibilityReport()))
      if (reportCalls === 2) return new Promise((_resolve, reject) => { rejectEarlier = reject })
      return new Promise((resolve) => { resolveLatest = resolve })
    })

    const wrapper = await mountView()
    await wrapper.get('[data-testid="components-compatibility-version-input"]').setValue('1.0.0')
    await flushPromises()
    await wrapper.get('[data-testid="components-compatibility-version-input"]').setValue('2.0.0')
    await flushPromises()

    resolveLatest!(ok(compatibilityReport({ version: '2.0.0', components: [decision({ component_id: 'postgres', component_name: 'PostgreSQL' })] })))
    await flushPromises()
    rejectEarlier!(new Error('stale failure'))
    await flushPromises()

    expect(wrapper.find('[data-testid="components-compatibility-error"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="components-compatibility-result-name"]').text()).toBe('PostgreSQL')
  })

  it('shows the no stack tuples state when every stack tuple is absent', async () => {
    mockGet.mockResolvedValue(ok(inventory({ supported_stack_tuples: [], declared_stack_tuples: [], components: [] })))

    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="components-compatibility-no-stacks"]').text()).toBe('No stack tuples are declared yet.')
  })

  it('renders every safe https licence link', async () => {
    mockGet.mockResolvedValue(
      ok(
        inventory({
          components: [
            component(),
            component({
              id: 'farna_router',
              name: 'Farna Router gateway',
              licence: 'MIT (wrapped gateway); BUSL-1.1 (wrapper)',
              licence_links: [
                { licence: 'MIT (wrapped gateway)', url: 'https://opensource.org/license/mit' },
                { licence: 'BUSL-1.1 (wrapper)', url: 'https://github.com/farnalabs/farna-control/blob/main/LICENSE' },
              ],
            }),
          ],
        }),
      ),
    )

    const wrapper = await mountView()

    const applicationLink = wrapper.get('[data-testid="components-item-control_plane"] [data-testid="components-item-licence-link"]')
    expect(applicationLink.attributes('href')).toBe('https://github.com/farnalabs/farna-control/blob/main/LICENSE')
    const router = wrapper.get('[data-testid="components-item-farna_router"]')
    const links = router.findAll('[data-testid="components-item-licence-link"]')
    expect(links).toHaveLength(2)
    expect(links[0].attributes('href')).toBe('https://opensource.org/license/mit')
    expect(links[1].attributes('href')).toBe('https://github.com/farnalabs/farna-control/blob/main/LICENSE')
    expect(router.get('[data-testid="components-item-licence"]').text()).toBe('MIT (wrapped gateway); BUSL-1.1 (wrapper)')
    expect(links.every((link) => link.attributes('rel') === 'noopener noreferrer')).toBe(true)
  })

  it('rejects an inventory with an unsafe, null, blank or missing licence link', async () => {
    const invalidLinks: unknown[][] = [
      [{ licence: 'PostgreSQL', url: 'javascript:alert(1)' }],
      [{ licence: 'Worker', url: null }],
      [{ licence: 'Queue', url: '' }],
      [{ licence: 'Relative', url: '/docs/licence' }],
      [],
    ]
    for (const licenceLinks of invalidLinks) {
      mockGet.mockResolvedValue(
        ok(
          inventory({
            components: [
              component({
                id: 'postgres',
                name: 'PostgreSQL',
                licence: 'PostgreSQL',
                licence_links: licenceLinks,
              }),
            ],
          }),
        ),
      )
      const wrapper = await mountView()
      expect(wrapper.get('[data-testid="components-error"]').text()).toContain('The components inventory response was incomplete.')
      expect(wrapper.find('[data-testid="components-list"]').exists()).toBe(false)
      mockGet.mockReset()
    }
  })
})
