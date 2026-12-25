import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import WorkspaceRulesView from '../views/WorkspaceRulesView.vue'

const apiMocks = vi.hoisted(() => ({
  workspaceRules: vi.fn(),
}))

vi.mock('@/lib/api/client', () => ({
  api: {
    GET: vi.fn((url: string) => {
      if (url === '/api/v1/workspace-rules') return apiMocks.workspaceRules()
      return Promise.resolve({ data: null, error: undefined })
    }),
  },
}))

function workspaceRules(overrides: Record<string, unknown> = {}) {
  return {
    stack_tuple: 'python-uv-pytest',
    repository_source: {
      url: 'https://github.com/farnalabs/farna-control',
      ref: 'main',
      files: [
        {
          path: '.farna/resources/rules/house.md',
          content: '---\nkind: rule\nid: house\n---\n\nHouse rule body.',
        },
      ],
      provenance_class: 'reported',
      detection_only: true,
      label: 'detection-only',
    },
    compiled_artefact: {
      stack_tuple: 'python-uv-pytest',
      source_digest: 'sha256:' + 'a'.repeat(64),
      digest: 'sha256:' + 'b'.repeat(64),
      source_digests: [{ path: '.farna/resources/rules/house.md', digest: 'sha256:' + 'c'.repeat(64) }],
      documents: [
        {
          source_path: '.farna/resources/rules/house.md',
          target_path: 'AGENTS.md',
          kind: 'guidance',
          document_id: 'agents',
          display_name: 'AGENTS.md',
          content: 'House rule body.',
          content_digest: 'sha256:' + 'd'.repeat(64),
        },
      ],
      read_only: true,
      provenance_class: 'reported',
      detection_only: true,
      label: 'detection-only',
    },
    compiled_at: '2026-12-24T12:00:00Z',
    drift: {
      state: 'in_sync',
      label: 'In sync',
      source_digest: 'sha256:' + 'a'.repeat(64),
      compiled_digest: 'sha256:' + 'b'.repeat(64),
      detail: 'repository rule source and compiled rule artefact are in sync',
    },
    projected_files: [
      {
        path: 'AGENTS.md',
        content: 'House rule body.',
        content_digest: 'sha256:' + 'd'.repeat(64),
        author: 'python-workspace-rules',
        provenance_class: 'reported',
        detection_only: true,
        label: 'detection-only',
      },
    ],
    detection_only_outputs: [
      {
        source_kind: 'in_harness_hook',
        source_name: 'pre-commit',
        output: { violations: 1 },
        summary: 'Hook reported one finding.',
        author: 'harness-runner',
        provenance_class: 'reported',
        detection_only: true,
        label: 'detection-only',
      },
    ],
    provenance: {
      provenance_class: 'reported',
      author: 'python-workspace-rules',
      detection_only: true,
      label: 'detection-only',
    },
    provenance_class: 'reported',
    detection_only: true,
    label: 'detection-only',
    disclosure: 'Reported by the runtime or rule projector. Detection-only data; not prevention.',
    ...overrides,
  }
}

function ok(data: unknown) {
  return { data, error: undefined, response: { status: 200 } }
}

async function mountWith(payload: Record<string, unknown> = workspaceRules()) {
  apiMocks.workspaceRules.mockResolvedValue(ok(payload))
  const wrapper = mount(WorkspaceRulesView)
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  apiMocks.workspaceRules.mockReset()
})

describe('WorkspaceRulesView (RULES-01/02/03)', () => {
  it('renders the compiled rule artefact read-only and links the repository source', async () => {
    const wrapper = await mountWith()

    expect(wrapper.get('[data-testid="workspace-rules-read-only-label"]').text()).toBe('Read-only')
    expect(wrapper.get('[data-testid="workspace-rules-artefact-digest"]').text()).toBe('sha256:' + 'b'.repeat(64))
    expect(wrapper.get('[data-testid="workspace-rules-document-content"]').text()).toBe('House rule body.')
    expect(wrapper.get('[data-testid="workspace-rules-document"]').text()).toContain('AGENTS.md')

    const link = wrapper.get('[data-testid="workspace-rules-source-link"]')
    expect(link.element.tagName).toBe('A')
    expect(link.attributes('href')).toBe('https://github.com/farnalabs/farna-control')
    expect(wrapper.get('[data-testid="workspace-rules-source-file"]').text()).toContain('.farna/resources/rules/house.md')
    expect(wrapper.find('input').exists()).toBe(false)
    expect(wrapper.find('textarea').exists()).toBe(false)
    expect(wrapper.find('select').exists()).toBe(false)
    expect(wrapper.find('[contenteditable="true"]').exists()).toBe(false)
  })

  it('renders each of the four named drift states', async () => {
    const cases: Array<[string, string]> = [
      ['in_sync', 'In sync'],
      ['source_changed', 'Source changed'],
      ['compiled_stale', 'Compiled stale'],
      ['source_missing', 'Source missing'],
    ]
    for (const [state, label] of cases) {
      apiMocks.workspaceRules.mockResolvedValue(
        ok(workspaceRules({ drift: { ...workspaceRules().drift, state, label, detail: `detail for ${state}` } })),
      )
      const wrapper = mount(WorkspaceRulesView)
      await flushPromises()
      expect(wrapper.get('[data-testid="workspace-rules-drift-state"]').text()).toBe(label)
      expect(wrapper.get('[data-testid="workspace-rules-drift-detail"]').text()).toBe(`detail for ${state}`)
      wrapper.unmount()
    }
  })

  it('labels projected files and hook outputs with reported provenance and detection-only wording', async () => {
    const wrapper = await mountWith()

    expect(wrapper.get('[data-testid="workspace-rules-detection-only-label"]').text()).toBe('Detection only')
    expect(wrapper.get('[data-testid="workspace-rules-provenance-label"]').text()).toBe('Reported')
    expect(wrapper.get('[data-testid="workspace-rules-disclosure"]').text()).toBe(
      'Reported by the runtime or rule projector. Detection-only data; not prevention.',
    )
    const row = wrapper.get('[data-testid="workspace-rules-projected-file"]')
    expect(row.get('[data-testid="workspace-rules-projected-provenance"]').text()).toBe('Reported')
    expect(row.get('[data-testid="workspace-rules-projected-detection-only"]').text()).toBe('Detection only')
    expect(row.text()).toContain('python-workspace-rules')
    const outputRow = wrapper.get('[data-testid="workspace-rules-detection-only-output-row"]')
    const outputCells = outputRow.findAll('td')
    expect(outputCells[0].text()).toBe('In-harness hook')
    expect(outputCells[1].text()).toBe('pre-commit')
    expect(outputCells[2].text()).toBe('Detection only')
    expect(outputCells[3].text()).toBe('Reported')
    expect(outputCells[4].text()).toBe('harness-runner')
    expect(outputCells[5].text()).toBe('Hook reported one finding.')
    expect(wrapper.text()).not.toMatch(/prevents|blocks|enforces/i)
  })

  it('shows the missing source wording when no repository source is recorded', async () => {
    const wrapper = await mountWith(
      workspaceRules({
        repository_source: null,
        compiled_artefact: null,
        projected_files: [],
        drift: {
          state: 'source_missing',
          label: 'Source missing',
          source_digest: null,
          compiled_digest: null,
          detail: 'no repository rule source is present',
        },
      }),
    )

    expect(wrapper.find('[data-testid="workspace-rules-source-link"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="workspace-rules-source-missing"]').text()).toBe('No repository rule source is recorded.')
    expect(wrapper.get('[data-testid="workspace-rules-artefact-missing"]').text()).toBe('No compiled rule artefact is recorded.')
    expect(wrapper.get('[data-testid="workspace-rules-projected-empty"]').text()).toBe('No projected rule files are recorded.')
  })

  it('refuses a javascript: repository source URL and falls back to the missing source wording', async () => {
    const base = workspaceRules()
    const wrapper = await mountWith(
      workspaceRules({
        repository_source: { ...base.repository_source, url: 'javascript:alert(1)' },
      }),
    )

    expect(wrapper.find('[data-testid="workspace-rules-source-link"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="workspace-rules-source-missing"]').text()).toBe('No repository rule source is recorded.')
    expect(wrapper.text()).not.toContain('javascript:')
  })

  it('announces loading politely and renders an assertive unavailable state that recovers on retry', async () => {
    let resolveRequest: (value: unknown) => void = () => {}
    apiMocks.workspaceRules.mockImplementationOnce(() => new Promise((resolve) => { resolveRequest = resolve }))
    const wrapper = mount(WorkspaceRulesView)
    await flushPromises()

    const loading = wrapper.get('[data-testid="workspace-rules-loading"]')
    expect(loading.find('[aria-busy="true"]').exists()).toBe(true)
    expect(loading.text()).toBe('Loading workspace rules...')

    resolveRequest(ok(workspaceRules()))
    await flushPromises()
    expect(wrapper.find('[data-testid="workspace-rules-loading"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="workspace-rules-content"]').exists()).toBe(true)
  })

  it('renders the empty detection-only outputs state', async () => {
    const wrapper = await mountWith(workspaceRules({ detection_only_outputs: [] }))

    expect(wrapper.get('[data-testid="workspace-rules-detection-only-outputs-empty"]').text()).toBe(
      'No detection-only hook or projected rule outputs are recorded.',
    )
    expect(wrapper.find('[data-testid="workspace-rules-detection-only-output-row"]').exists()).toBe(false)
  })

  it('falls back for unknown drift states, missing document paths and unknown output kinds', async () => {
    const base = workspaceRules()
    const wrapper = await mountWith(
      workspaceRules({
        drift: { ...base.drift, state: 'unknown_state', label: 'Unknown' },
        compiled_artefact: {
          ...base.compiled_artefact,
          documents: [{ content: 'Document without a target path.' }],
        },
        detection_only_outputs: [
          {
            source_kind: 'unknown_source',
            output: null,
            summary: null,
            author: 'unknown-author',
            provenance_class: 'reported',
            detection_only: true,
            label: 'detection-only',
          },
        ],
      }),
    )

    expect(wrapper.get('[data-testid="workspace-rules-drift-state"]').text()).toBe('Compiled stale')
    expect(wrapper.get('[data-testid="workspace-rules-document-content"]').text()).toBe('Document without a target path.')
    const row = wrapper.get('[data-testid="workspace-rules-detection-only-output-row"]')
    const cells = row.findAll('td')
    expect(cells[0].text()).toBe('Unknown source')
    expect(cells[2].text()).toBe('Detection only')
    expect(cells[3].text()).toBe('Reported')
    expect(cells[5].text()).toBe('{}')
  })

  it('handles an absent drift state and an output without a source kind', async () => {
    const base = workspaceRules()
    const wrapper = await mountWith(
      workspaceRules({
        drift: { ...base.drift, state: undefined, label: 'Unknown' },
        detection_only_outputs: [{ ...base.detection_only_outputs[0], source_kind: undefined }],
      }),
    )

    expect(wrapper.get('[data-testid="workspace-rules-drift-state"]').text()).toBe('Compiled stale')
    const row = wrapper.get('[data-testid="workspace-rules-detection-only-output-row"]')
    expect(row.findAll('td')[0].text()).toBe('Unknown source')
  })

  it('renders the unavailable state when the request rejects and recovers on retry', async () => {
    apiMocks.workspaceRules
      .mockRejectedValueOnce(new Error('network down'))
      .mockResolvedValueOnce(ok(workspaceRules()))
    const wrapper = mount(WorkspaceRulesView)
    await flushPromises()

    expect(wrapper.find('[data-testid="workspace-rules-unavailable"]').exists()).toBe(true)
    await wrapper.get('[data-testid="workspace-rules-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="workspace-rules-content"]').exists()).toBe(true)
  })

  it('renders an unavailable state and fetches again on retry', async () => {
    apiMocks.workspaceRules
      .mockResolvedValueOnce({ data: null, error: { detail: 'unavailable' } })
      .mockResolvedValueOnce(ok(workspaceRules()))
    const wrapper = mount(WorkspaceRulesView)
    await flushPromises()

    const unavailable = wrapper.get('[data-testid="workspace-rules-unavailable"]')
    expect(unavailable.attributes('aria-live')).toBe('assertive')
    expect(wrapper.find('[data-testid="workspace-rules-content"]').exists()).toBe(false)

    await wrapper.get('[data-testid="workspace-rules-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="workspace-rules-unavailable"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="workspace-rules-content"]').exists()).toBe(true)
  })
})
