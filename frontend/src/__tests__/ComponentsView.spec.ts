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
      },
      {
        stack_tuple: 'python-uv-pytest',
        stack_name: 'Python with uv and pytest',
        stack_status: 'not_yet_supported',
        stack_versions: { language: '3.12.4', toolchain: '0.11.13', package_manager: '0.11.13', test: '9.1.1', lint: '0.17.8' },
        status: 'compatible',
        compatible: true,
        versions: ['3.12.4'],
        reason: null,
        reference: 'version_manifest.components.control_plane.compatibility:python-uv-pytest',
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
        versions: {
          language: '6.0.2',
          toolchain: '12.31.0',
          package_manager: '12.31.0',
          test: '5.1.2',
          lint: '10.17.0',
        },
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
        versions: {
          language: '3.12.4',
          toolchain: '0.11.13',
          package_manager: '0.11.13',
          test: '9.1.1',
          lint: '0.17.8',
        },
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
            stack_versions: { language: '6.0.2' },
            status: 'incompatible',
            compatible: false,
            versions: [],
            reason: 'The reference stack licence policy blocks the Redis 8 queue.',
            reference: 'version_manifest.components.queue.compatibility:typescript-pnpm-vitest',
          },
          {
            stack_tuple: 'python-uv-pytest',
            stack_name: 'Python with uv and pytest',
            stack_status: 'not_yet_supported',
            stack_versions: { language: '3.12.4' },
            status: 'incompatible',
            compatible: false,
            versions: [],
            reason: 'The reference stack licence policy blocks the Redis 8 queue.',
            reference: 'version_manifest.components.queue.compatibility:python-uv-pytest',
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
            stack_versions: { language: '6.0.2' },
            status: 'incompatible',
            compatible: false,
            versions: [],
            reason: 'The reference runner image is not built yet.',
            reference: 'version_manifest.components.runner_service.compatibility:typescript-pnpm-vitest',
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
    mockGet.mockResolvedValue(ok(inventory({ capability_deltas: [{ capability: '' }] })))

    const wrapper = await mountView()

    const row = wrapper.get('[data-testid="components-capability-delta-row"]')
    expect(row.text()).toContain('An unreported source')
    expect(row.text()).toContain('an unreported capability')
    expect(row.text()).toContain('its effect is not reported')
    expect(row.text()).toContain('has an unreported requirement')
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
    mockGet.mockResolvedValue(ok(inventory({ supported_stack_tuples: [], declared_stack_tuples: [] })))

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

  it('renders version source fallbacks and an unknown curatorial health state', async () => {
    mockGet.mockResolvedValue(
      ok(
        inventory({
          supported_stack_tuples: [
            {
              id: 'typescript-pnpm-vitest',
              name: 'TypeScript with pnpm and vitest',
              milestone: 'v1',
              status: 'supported',
              versions: { language: '6.0.2', toolchain: null },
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
              version: null,
              version_source: 'backend/pyproject.toml [project].version',
              digest: null,
              digest_pinned: false,
              curatorial_health: { state: 'unexpected', reasons: [] },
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
    expect(worker.get('[data-testid="components-item-curatorial-health"]').text()).toContain('Not reported')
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
    mockGet.mockResolvedValue(ok(inventory()))

    const wrapper = await mountView()

    const application = wrapper.get('[data-testid="components-item-control_plane"]')
    const applicationRows = application.findAll('[data-testid="components-compatibility-row"]')
    expect(applicationRows).toHaveLength(2)
    expect(applicationRows[0].text()).toContain('TypeScript with pnpm and vitest')
    expect(applicationRows[0].text()).toContain('Compatible')
    expect(applicationRows[0].text()).toContain('Versions: 6.0.2')
    expect(applicationRows[1].text()).toContain('Python with uv and pytest')
    expect(applicationRows[1].text()).toContain('Versions: 3.12.4')

    const queue = wrapper.get('[data-testid="components-item-queue"]')
    const queueRow = queue.get('[data-testid="components-compatibility-row"]')
    expect(queueRow.text()).toContain('Not compatible')
    expect(queueRow.get('[data-testid="components-compatibility-reason"]').text()).toBe('The reference stack licence policy blocks the Redis 8 queue.')
  })

  it('explains a compatible selection and the reason an incompatible component cannot be used', async () => {
    mockGet.mockResolvedValue(ok(inventory()))

    const wrapper = await mountView()

    expect(wrapper.findComponent(AppSelect).props('modelValue')).toBe('typescript-pnpm-vitest')
    expect((wrapper.get('[data-testid="components-compatibility-version-input"]').element as HTMLInputElement).value).toBe('6.0.2')
    const results = wrapper.findAll('[data-testid="components-compatibility-result"]')
    expect(results[0].text()).toContain('Farna Control application')
    expect(results[0].text()).toContain('Compatible')
    expect(results[1].text()).toContain('Queue')
    expect(results[1].text()).toContain('Not compatible')
    expect(results[1].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('licence policy blocks the Redis 8 queue')
  })

  it('names the reason an unsupported version cannot be used', async () => {
    mockGet.mockResolvedValue(ok(inventory()))

    const wrapper = await mountView()
    await wrapper.get('[data-testid="components-compatibility-version-input"]').setValue('9.9.9')
    await flushPromises()

    const results = wrapper.findAll('[data-testid="components-compatibility-result"]')
    expect(results[0].get('[data-testid="components-compatibility-result-status"]').text()).toBe('Not compatible')
    expect(results[0].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('9.9.9')
    expect(results[0].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('6.0.2')
  })

  it('names the reason a declared stack tuple that is not supported yet cannot be used', async () => {
    mockGet.mockResolvedValue(ok(inventory()))

    const wrapper = await mountView()
    wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', 'python-uv-pytest')
    await flushPromises()

    expect((wrapper.get('[data-testid="components-compatibility-version-input"]').element as HTMLInputElement).value).toBe('3.12.4')
    const results = wrapper.findAll('[data-testid="components-compatibility-result"]')
    expect(results[0].text()).toContain('Not compatible')
    expect(results[0].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('Python with uv and pytest')
    expect(results[0].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('not supported yet')
    expect(results[0].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('A passing base end-to-end proof cell is not recorded yet.')
  })

  it('explains an empty version selection', async () => {
    mockGet.mockResolvedValue(ok(inventory()))

    const wrapper = await mountView()
    await wrapper.get('[data-testid="components-compatibility-version-input"]').setValue('   ')
    await flushPromises()

    const result = wrapper.get('[data-testid="components-compatibility-result"]')
    expect(result.text()).toContain('Not compatible')
    expect(result.get('[data-testid="components-compatibility-result-reason"]').text()).toContain('an empty version')
  })

  it('explains a component with no compatibility declaration for the selected stack', async () => {
    mockGet.mockResolvedValue(
      ok(
        inventory({
          components: [component({ id: 'worker', name: 'Worker', compatibility: [] })],
        }),
      ),
    )

    const wrapper = await mountView()

    const result = wrapper.get('[data-testid="components-compatibility-result"]')
    expect(result.text()).toContain('Not compatible')
    expect(result.get('[data-testid="components-compatibility-result-reason"]').text()).toBe(
      'Worker does not declare compatibility with the TypeScript with pnpm and vitest stack.',
    )
  })

  it('explains an undeclared selected stack tuple', async () => {
    mockGet.mockResolvedValue(ok(inventory()))

    const wrapper = await mountView()
    wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', 'unknown-stack')
    await flushPromises()

    const result = wrapper.get('[data-testid="components-compatibility-result"]')
    expect(result.text()).toContain('Not compatible')
    expect(result.get('[data-testid="components-compatibility-result-reason"]').text()).toBe(
      'The stack tuple unknown-stack is not declared in the pinned version manifest.',
    )
  })

  it('explains a declared stack with no recorded pending reason and no language version', async () => {
    mockGet.mockResolvedValue(
      ok(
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
        }),
      ),
    )

    const wrapper = await mountView()

    expect((wrapper.get('[data-testid="components-compatibility-version-input"]').element as HTMLInputElement).value).toBe('')
    const result = wrapper.get('[data-testid="components-compatibility-result"]')
    expect(result.text()).toContain('Not compatible')
    expect(result.get('[data-testid="components-compatibility-result-reason"]').text()).toContain('Python with uv and pytest is not supported yet')
    expect(result.get('[data-testid="components-compatibility-result-reason"]').text()).toContain('Not recorded')
  })

  it('explains a missing compatibility declaration, a missing incompatible reason and a missing version list', async () => {
    mockGet.mockResolvedValue(
      ok(
        inventory({
          components: [
            component({ id: 'worker', name: 'Worker', compatibility: null }),
            component({
              id: 'queue',
              name: 'Queue',
              compatibility: [
                {
                  stack_tuple: 'typescript-pnpm-vitest',
                  stack_name: 'TypeScript with pnpm and vitest',
                  stack_status: 'supported',
                  stack_versions: { language: '6.0.2' },
                  status: 'incompatible',
                  compatible: false,
                  versions: [],
                  reason: null,
                  reference: 'version_manifest.components.queue.compatibility:typescript-pnpm-vitest',
                },
              ],
            }),
            component({
              id: 'postgres',
              name: 'PostgreSQL',
              compatibility: [
                {
                  stack_tuple: 'typescript-pnpm-vitest',
                  stack_name: 'TypeScript with pnpm and vitest',
                  stack_status: 'supported',
                  stack_versions: { language: '6.0.2' },
                  status: 'compatible',
                  compatible: true,
                  versions: null,
                  reason: null,
                  reference: 'version_manifest.components.postgres.compatibility:typescript-pnpm-vitest',
                },
              ],
            }),
          ],
        }),
      ),
    )

    const wrapper = await mountView()

    const results = wrapper.findAll('[data-testid="components-compatibility-result"]')
    expect(results[0].get('[data-testid="components-compatibility-result-reason"]').text()).toBe(
      'Worker does not declare compatibility with the TypeScript with pnpm and vitest stack.',
    )
    expect(results[1].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('Queue cannot be used with the TypeScript with pnpm and vitest stack')
    expect(results[1].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('Not recorded')
    expect(results[2].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('PostgreSQL is not declared compatible with version 6.0.2')
    expect(results[2].get('[data-testid="components-compatibility-result-reason"]').text()).toContain('declared compatible versions: Not recorded')
  })

  it('shows no compatibility results before the inventory loads', async () => {
    mockGet.mockReturnValue(new Promise(() => {}))

    const wrapper = mount(ComponentsView)
    const vm = wrapper.vm as unknown as { allStackTuples: unknown[]; selectionResults: unknown[] }

    expect(vm.allStackTuples).toEqual([])
    expect(vm.selectionResults).toEqual([])
  })

  it('shows the no stack tuples state when every stack tuple is absent', async () => {
    mockGet.mockResolvedValue(ok(inventory({ supported_stack_tuples: [], declared_stack_tuples: [] })))

    const wrapper = await mountView()

    expect(wrapper.get('[data-testid="components-compatibility-no-stacks"]').text()).toBe('No stack tuples are declared yet.')
  })

  it('renders every safe licence link including a documented path and refuses an unsafe scheme', async () => {
    mockGet.mockResolvedValue(
      ok(
        inventory({
          components: [
            component({
              id: 'farna_router',
              name: 'Farna Router gateway',
              licence: 'MIT (wrapped gateway); BUSL-1.1 (wrapper)',
              licence_links: [
                { licence: 'MIT (wrapped gateway)', url: 'https://opensource.org/license/mit' },
                { licence: 'BUSL-1.1 (wrapper)', url: '/docs/licence' },
              ],
            }),
            component({
              id: 'postgres',
              name: 'PostgreSQL',
              licence: 'PostgreSQL',
              licence_links: [{ licence: 'PostgreSQL', url: 'javascript:alert(1)' }],
            }),
            component({
              id: 'queue',
              name: 'Queue',
              licence: 'Queue',
              licence_links: [{ licence: 'Queue', url: '' }],
            }),
            component({
              id: 'worker',
              name: 'Worker',
              licence: 'Worker',
              licence_links: [{ licence: 'Worker', url: null }],
            }),
            component({
              id: 'runner_service',
              name: 'Runner service',
              licence: 'Runner service',
              licence_links: null,
            }),
          ],
        }),
      ),
    )

    const wrapper = await mountView()

    const router = wrapper.get('[data-testid="components-item-farna_router"]')
    const links = router.findAll('[data-testid="components-item-licence-link"]')
    expect(links).toHaveLength(2)
    expect(links[0].attributes('href')).toBe('https://opensource.org/license/mit')
    expect(links[1].attributes('href')).toBe('/docs/licence')
    expect(router.get('[data-testid="components-item-licence"]').text()).toBe('MIT (wrapped gateway); BUSL-1.1 (wrapper)')
    expect(links.every((link) => link.attributes('rel') === 'noopener noreferrer')).toBe(true)

    for (const [id, licence] of [
      ['postgres', 'PostgreSQL'],
      ['queue', 'Queue'],
      ['worker', 'Worker'],
      ['runner_service', 'Runner service'],
    ] as const) {
      const item = wrapper.get(`[data-testid="components-item-${id}"]`)
      expect(item.find('[data-testid="components-item-licence-link"]').exists()).toBe(false)
      expect(item.get('[data-testid="components-item-licence"]').text()).toBe(licence)
    }
  })
})
