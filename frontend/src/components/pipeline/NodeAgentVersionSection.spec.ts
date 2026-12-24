import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import NodeAgentVersionSection from './NodeAgentVersionSection.vue'
import enUS from '../../locales/en-US.js'
import type { AgentVersionRecord, GraphValidationIssue } from './nodeAgentVersion'

const MESSAGES = enUS as unknown as {
  views: { PipelineEditorView: Record<string, string> }
}

const AGENTS = [
  { id: 'agent-1', name: 'PR Reviewer' },
  { id: 'agent-2', name: 'Builder' },
]

function version(id: string, versionNo: number, status = 'published'): AgentVersionRecord {
  return {
    id,
    organisation_id: 'org-1',
    agent_id: 'agent-1',
    version_no: versionNo,
    status,
    kind: 'harness',
    source: 'authored',
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  }
}

const VERSIONS: AgentVersionRecord[] = [
  version('v3', 3, 'published'),
  version('v2', 2, 'draft'),
  version('v1', 1, 'archived'),
  version('v0', 0, 'mystery'),
]

function mountSection(overrides: Record<string, unknown> = {}) {
  return mount(NodeAgentVersionSection, {
    props: {
      nodeId: 'sandbox-1',
      agentId: null,
      agentVersionId: null,
      agents: AGENTS,
      agentCatalogLoaded: true,
      versions: [],
      versionsLoading: false,
      versionsError: null,
      readOnly: false,
      pendingVersionRequired: false,
      validationIssues: [],
      saveError: null,
      runError: null,
      ...overrides,
    },
  })
}

function agentSelect(wrapper: ReturnType<typeof mountSection>) {
  return wrapper
    .findAllComponents({ name: 'Select' })
    .find((component) => component.props('inputId') === 'pipeline-node-agent')
}

function versionSelect(wrapper: ReturnType<typeof mountSection>) {
  return wrapper
    .findAllComponents({ name: 'Select' })
    .find((component) => component.props('inputId') === 'pipeline-node-agent-version')
}

function optionLabels(select: ReturnType<typeof agentSelect>): string[] {
  return (select!.props('options') as Array<{ label: string }>).map((option) => option.label)
}

describe('NodeAgentVersionSection', () => {
  it('renders labelled agent and version selects with i18n help and empty-agent state', () => {
    const wrapper = mountSection({ agents: [] })

    expect(wrapper.find('label[for="pipeline-node-agent"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_agent_agent_label,
    )
    expect(wrapper.find('label[for="pipeline-node-agent-version"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_agent_version_label,
    )
    expect(wrapper.find('#pipeline-node-agent-help').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_agent_select_hint,
    )
    expect(wrapper.find('#pipeline-node-agent-version-help').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_agent_version_hint,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-agent-empty"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_agent_no_agents,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-agent"]').exists()).toBe(true)
    expect(versionSelect(wrapper)!.props('disabled')).toBe(true)
    wrapper.unmount()
  })

  it('lists agents plus legacy none, preserves an unavailable bound agent and version', () => {
    const wrapper = mountSection({
      agentId: 'agent-missing',
      agentVersionId: 'version-missing',
      versions: VERSIONS,
    })

    expect(optionLabels(agentSelect(wrapper))).toEqual([
      MESSAGES.views.PipelineEditorView.node_agent_none,
      MESSAGES.views.PipelineEditorView.node_agent_unavailable,
      'PR Reviewer',
      'Builder',
    ])
    expect(agentSelect(wrapper)!.props('modelValue')).toBe('agent-missing')
    expect(optionLabels(versionSelect(wrapper))).toEqual([
      MESSAGES.views.PipelineEditorView.node_agent_version_none,
      expect.stringContaining('Unavailable version'),
      'v3 — Published',
      'v2 — Draft',
      'v1 — Archived',
      'v0 — mystery',
    ])
    expect(versionSelect(wrapper)!.props('modelValue')).toBe('version-missing')
    wrapper.unmount()
  })

  it('shows version status labels including empty and unknown statuses', () => {
    const wrapper = mountSection({
      agentId: 'agent-1',
      versions: [
        version('v3', 3, 'published'),
        version('v4', 4, ''),
        version('v5', 5, 'mystery'),
      ],
    })

    expect(optionLabels(versionSelect(wrapper))).toEqual([
      MESSAGES.views.PipelineEditorView.node_agent_version_none,
      'v3 — Published',
      `v4 — ${MESSAGES.views.PipelineEditorView.node_agent_version_status_unknown}`,
      'v5 — mystery',
    ])
    wrapper.unmount()
  })

  it('uses the select-agent prompt when no agent is chosen and enables once an agent is present', () => {
    const empty = mountSection()
    expect(optionLabels(versionSelect(empty))[0]).toBe(
      MESSAGES.views.PipelineEditorView.node_agent_version_select_agent,
    )
    empty.unmount()

    const withAgent = mountSection({ agentId: 'agent-1', versions: VERSIONS })
    expect(optionLabels(versionSelect(withAgent))[0]).toBe(
      MESSAGES.views.PipelineEditorView.node_agent_version_none,
    )
    expect(versionSelect(withAgent)!.props('disabled')).toBe(false)
    withAgent.unmount()
  })

  it('emits agent changes with a cleared version and pending flag, and clears on legacy', async () => {
    const wrapper = mountSection()
    agentSelect(wrapper)!.vm.$emit('update:modelValue', 'agent-1')
    await nextTick()
    expect(wrapper.emitted('update:selection')).toEqual([
      [{ agentId: 'agent-1', agentVersionId: null, pendingVersion: true }],
    ])

    await wrapper.setProps({ agentId: 'agent-1', versions: VERSIONS })
    agentSelect(wrapper)!.vm.$emit('update:modelValue', 'agent-1')
    await nextTick()
    expect(wrapper.emitted('update:selection')).toHaveLength(1)

    agentSelect(wrapper)!.vm.$emit('update:modelValue', '')
    await nextTick()
    expect(wrapper.emitted('update:selection')?.[1]).toEqual([
      { agentId: null, agentVersionId: null, pendingVersion: false },
    ])
    wrapper.unmount()
  })

  it('emits the exact version id and clears it explicitly', async () => {
    const wrapper = mountSection({ agentId: 'agent-1', versions: VERSIONS })
    versionSelect(wrapper)!.vm.$emit('update:modelValue', 'v3')
    await nextTick()
    versionSelect(wrapper)!.vm.$emit('update:modelValue', '')
    await nextTick()

    expect(wrapper.emitted('update:selection')).toEqual([
      [{ agentId: 'agent-1', agentVersionId: 'v3', pendingVersion: false }],
      [{ agentId: 'agent-1', agentVersionId: null, pendingVersion: false }],
    ])
    wrapper.unmount()
  })

  it('does not emit or change controls while read-only', async () => {
    const wrapper = mountSection({ readOnly: true, agentId: 'agent-1', versions: VERSIONS })
    expect(agentSelect(wrapper)!.props('disabled')).toBe(true)
    expect(versionSelect(wrapper)!.props('disabled')).toBe(true)
    agentSelect(wrapper)!.vm.$emit('update:modelValue', 'agent-2')
    versionSelect(wrapper)!.vm.$emit('update:modelValue', 'v3')
    await nextTick()
    expect(wrapper.emitted('update:selection')).toBeUndefined()
    wrapper.unmount()
  })

  it('shows loading, empty and retryable version-load states', async () => {
    const loading = mountSection({ agentId: 'agent-1', versionsLoading: true })
    expect(loading.find('[data-testid="pipeline-editor-node-agent-versions-loading"]').attributes('aria-live')).toBe('polite')
    expect(versionSelect(loading)!.props('disabled')).toBe(true)
    loading.unmount()

    const empty = mountSection({ agentId: 'agent-1' })
    expect(empty.find('[data-testid="pipeline-editor-node-agent-versions-empty"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_agent_versions_empty,
    )
    empty.unmount()

    const failed = mountSection({ agentId: 'agent-1', versionsError: 'network down' })
    const error = failed.find('[data-testid="pipeline-editor-node-agent-error"]')
    expect(error.attributes('role')).toBe('alert')
    expect(error.text()).toContain('network down')
    await failed.find('[data-testid="pipeline-editor-node-agent-versions-retry"]').trigger('click')
    expect(failed.emitted('retryVersions')).toHaveLength(1)
    failed.unmount()
  })

  it('shows the exact-version requirement while a newly chosen agent has no version', () => {
    const wrapper = mountSection({ agentId: 'agent-1', pendingVersionRequired: true })
    const error = wrapper.find('[data-testid="pipeline-editor-node-agent-error"]')
    expect(error.attributes('role')).toBe('alert')
    expect(error.text()).toContain(MESSAGES.views.PipelineEditorView.node_agent_version_required)
    expect(error.text()).toContain(MESSAGES.views.PipelineEditorView.node_agent_error_guidance)
    wrapper.unmount()
  })

  it('renders server validation issues, save errors and run errors verbatim for the node', () => {
    const issues: GraphValidationIssue[] = [
      {
        severity: 'error',
        code: 'agent_version_kind_mismatch',
        node_id: 'sandbox-1',
        message: "agent_version_kind_mismatch: node 'sandbox-1' has kind inline_llm",
      },
      {
        severity: 'error',
        code: 'ENV_MISSING_CAPABILITIES',
        node_id: 'sandbox-1',
        message: 'runner section handles this',
      },
      {
        severity: 'error',
        code: 'agent_version_not_published',
        node_id: 'sandbox-2',
        message: 'other node only',
      },
    ]
    const wrapper = mountSection({
      agentId: 'agent-1',
      validationIssues: issues,
      saveError: "agent_version_model_class_unresolved: node 'sandbox-1' pinned harness version 'v3' model_class could not be resolved",
      runError: "agent_version_capability_mismatch: node 'sandbox-1' requires harness:opencodev1",
    })

    const text = wrapper.find('[data-testid="pipeline-editor-node-agent-error"]').text()
    expect(text).toContain("agent_version_kind_mismatch: node 'sandbox-1' has kind inline_llm")
    expect(text).toContain("agent_version_model_class_unresolved: node 'sandbox-1'")
    expect(text).toContain("agent_version_capability_mismatch: node 'sandbox-1'")
    expect(text).not.toContain('runner section handles this')
    expect(text).not.toContain('other node only')
    wrapper.unmount()
  })
})
