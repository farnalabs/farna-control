import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import NodeRunnerSection from './NodeRunnerSection.vue'
import enUS from '../../locales/en-US.js'

const MESSAGES = enUS as unknown as {
  views: { PipelineEditorView: Record<string, string> }
  components: { RunnerTier: Record<string, string> }
}

const PROFILES = [
  { id: 'prof-docker', name: 'Staging Docker', provider_type: 'runner_docker' },
  { id: 'prof-e2b', name: 'Cloud Sandbox', provider_type: 'e2b' },
]

function mountRunner(overrides: Record<string, unknown> = {}) {
  return mount(NodeRunnerSection, {
    props: {
      nodeId: 'node-1',
      nodeType: 'sandbox_agent',
      environmentProfileId: null,
      pipelineDefaultProfileId: null,
      profiles: PROFILES,
      readOnly: false,
      saveError: null,
      runError: null,
      validationIssues: [],
      snapshotPins: null,
      ...overrides,
    },
  })
}

function runnerSelect(wrapper: ReturnType<typeof mountRunner>) {
  return wrapper.findComponent({ name: 'Select' })
}

function optionLabels(wrapper: ReturnType<typeof mountRunner>): string[] {
  return (runnerSelect(wrapper).props('options') as Array<{ label: string }>).map((option) => option.label)
}

describe('NodeRunnerSection', () => {
  it('labels the sandbox selector with i18n text and help association, and lists inherit plus profiles', () => {
    const wrapper = mountRunner()

    const label = wrapper.find('label[for="pipeline-node-runner"]')
    expect(label.exists()).toBe(true)
    expect(label.text()).toBe(MESSAGES.views.PipelineEditorView.node_runner_label)
    expect(wrapper.find('#pipeline-node-runner-help').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_hint,
    )
    expect(runnerSelect(wrapper).props('inputId')).toBe('pipeline-node-runner')
    expect(runnerSelect(wrapper).props('modelValue')).toBe('')
    expect(optionLabels(wrapper)).toEqual([
      MESSAGES.views.PipelineEditorView.node_runner_inherit_pipeline_default,
      `Staging Docker — ${MESSAGES.components.RunnerTier.bundled_docker}`,
      `Cloud Sandbox — ${MESSAGES.components.RunnerTier.external_e2b}`,
    ])
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_no_profile,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_legacy_default,
    )
    expect(wrapper.find('p[aria-live="polite"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('separates each runner label from its value with a single space and no margin class', () => {
    const wrapper = mountRunner()

    const effective = MESSAGES.views.PipelineEditorView.node_runner_no_profile
    const source = MESSAGES.views.PipelineEditorView.node_runner_source_legacy_default
    const paragraph = wrapper.find('p[aria-live="polite"]')
    expect(paragraph.text()).toContain(
      `${MESSAGES.views.PipelineEditorView.node_runner_effective_label}: ${effective}`,
    )
    expect(paragraph.text()).toContain(
      `${MESSAGES.views.PipelineEditorView.node_runner_source_label}: ${source}`,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').classes()).not.toContain('ml-1')
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').classes()).not.toContain('ml-1')
    wrapper.unmount()
  })

  it('emits the chosen profile id and an explicit null for inherit, rejecting non-string values', async () => {
    const wrapper = mountRunner()

    runnerSelect(wrapper).vm.$emit('update:modelValue', 'prof-docker')
    await nextTick()
    await wrapper.setProps({ environmentProfileId: 'prof-docker' })
    runnerSelect(wrapper).vm.$emit('update:modelValue', '')
    await nextTick()
    runnerSelect(wrapper).vm.$emit('update:modelValue', { id: 'ignored' })
    await nextTick()

    expect(wrapper.emitted('update:environmentProfileId')).toEqual([['prof-docker'], [null], [null]])
    wrapper.unmount()
  })

  it('does not emit while read-only and disables the select', async () => {
    const wrapper = mountRunner({ readOnly: true, environmentProfileId: 'prof-docker' })

    expect(runnerSelect(wrapper).props('disabled')).toBe(true)
    runnerSelect(wrapper).vm.$emit('update:modelValue', 'prof-e2b')
    await nextTick()

    expect(wrapper.emitted('update:environmentProfileId')).toBeUndefined()
    wrapper.unmount()
  })

  it('shows a bound profile with a node override source and keeps an unresolved binding visible', () => {
    const wrapper = mountRunner({ environmentProfileId: 'prof-external' })

    const options = runnerSelect(wrapper).props('options') as Array<{ value: string; label: string }>
    expect(options[1]).toEqual({
      value: 'prof-external',
      label: MESSAGES.views.PipelineEditorView.environment_profile_unavailable,
    })
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe('prof-external')
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_node,
    )
    wrapper.unmount()
  })

  it('shows a pipeline-default effective runner for an unbound sandbox node', () => {
    const wrapper = mountRunner({ pipelineDefaultProfileId: 'prof-e2b' })

    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      `Cloud Sandbox — ${MESSAGES.components.RunnerTier.external_e2b}`,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_pipeline_default,
    )
    wrapper.unmount()
  })

  it('resolves an enclosing composite scope for a sandbox node before the pipeline default', async () => {
    const wrapper = mountRunner({
      pipelineDefaultProfileId: 'prof-e2b',
      enclosingCompositeScopes: [{ nodeId: 'scope-1', environmentProfileId: 'prof-docker' }],
    })

    expect(optionLabels(wrapper)[0]).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_inherit_composite_scope,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      `Staging Docker — ${MESSAGES.components.RunnerTier.bundled_docker}`,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_composite,
    )

    await wrapper.setProps({ environmentProfileId: 'prof-e2b' })
    expect(optionLabels(wrapper)[0]).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_inherit_composite_scope,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      `Cloud Sandbox — ${MESSAGES.components.RunnerTier.external_e2b}`,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_node,
    )
    wrapper.unmount()
  })

  it('renders composite node scope labels, hint and effective source', async () => {
    const wrapper = mountRunner({ nodeType: 'composite', environmentProfileId: 'prof-docker' })

    expect(wrapper.find('label[for="pipeline-node-runner"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_scope_label,
    )
    expect(wrapper.find('#pipeline-node-runner-help').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_scope_hint,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      `Staging Docker — ${MESSAGES.components.RunnerTier.bundled_docker}`,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_composite,
    )

    await wrapper.setProps({ environmentProfileId: null, pipelineDefaultProfileId: 'prof-e2b' })
    expect(optionLabels(wrapper)[0]).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_inherit_pipeline_default,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      `Cloud Sandbox — ${MESSAGES.components.RunnerTier.external_e2b}`,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_pipeline_default,
    )

    await wrapper.setProps({
      environmentProfileId: null,
      pipelineDefaultProfileId: 'prof-e2b',
      enclosingCompositeScopes: [{ nodeId: 'outer-composite', environmentProfileId: 'prof-docker' }],
    })
    expect(optionLabels(wrapper)[0]).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_inherit_composite_scope,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      `Staging Docker — ${MESSAGES.components.RunnerTier.bundled_docker}`,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_composite,
    )

    await wrapper.setProps({ environmentProfileId: 'prof-e2b' })
    expect(optionLabels(wrapper)[0]).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_inherit_composite_scope,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      `Cloud Sandbox — ${MESSAGES.components.RunnerTier.external_e2b}`,
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_composite,
    )
    wrapper.unmount()
  })

  it('shows unmodified profile name without a dangling separator', () => {
    const wrapper = mountRunner({
      profiles: [{ id: 'prof-plain', name: 'Plain Profile', provider_type: 'mystery' }],
      environmentProfileId: 'prof-plain',
    })

    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe('Plain Profile')
    expect(optionLabels(wrapper)[1]).toBe('Plain Profile')
    wrapper.unmount()
  })

  it('uses frozen snapshot pins when present, including composite scope and explicit unbound leaves', () => {
    const composite = mountRunner({
      snapshotPins: {
        leaves: {
          'node-1': { effective_profile_id: 'prof-docker', scope_source: 'composite:scope-1' },
        },
      },
      pipelineDefaultProfileId: 'prof-e2b',
    })
    expect(composite.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      `Staging Docker — ${MESSAGES.components.RunnerTier.bundled_docker}`,
    )
    expect(composite.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_composite,
    )
    composite.unmount()

    const unbound = mountRunner({
      snapshotPins: { leaves: { 'node-1': { effective_profile_id: null, scope_source: null } } },
      pipelineDefaultProfileId: 'prof-e2b',
    })
    expect(unbound.find('[data-testid="pipeline-editor-node-runner-effective"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_no_profile,
    )
    expect(unbound.find('[data-testid="pipeline-editor-node-runner-source"]').text()).toBe(
      MESSAGES.views.PipelineEditorView.node_runner_source_legacy_default,
    )
    unbound.unmount()
  })

  it('renders server save errors for the node as an assertive alert with guidance', () => {
    const wrapper = mountRunner({
      saveError: "node_environment_profile_invalid: node 'node-1' environment_profile_id 'x' does not resolve to an environment profile in this organisation",
    })

    const error = wrapper.find('[data-testid="pipeline-editor-node-runner-error"]')
    expect(error.exists()).toBe(true)
    expect(error.attributes('role')).toBe('alert')
    expect(error.text()).toContain("node_environment_profile_invalid: node 'node-1'")
    expect(error.text()).toContain(MESSAGES.views.PipelineEditorView.node_runner_error_guidance)
    wrapper.unmount()
  })

  it('ignores non-runner node save errors and runner issues for other nodes', () => {
    const wrapper = mountRunner({
      saveError: "SANDBOX_MISSING_COMMAND: node 'node-1' requires at least one command",
      runError: "HITL_REVIEW_DESCRIPTION_REQUIRED: node 'node-1' description is too short",
      validationIssues: [
        { node_id: 'node-1', code: 'SANDBOX_MISSING_COMMAND', message: 'node missing command', severity: 'error' },
        { node_id: 'other-node', code: 'NODE_ENV_PROFILE_INVALID', message: 'other issue', severity: 'error' },
      ],
    })

    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders server validation issues for the node and capability errors for a bound profile', async () => {
    const wrapper = mountRunner({
      environmentProfileId: 'prof-docker',
      validationIssues: [
        {
          node_id: 'node-1',
          code: 'ENV_PROFILE_WALL_CLOCK_EXCEEDS_RUN_CEILING',
          message: 'ENV_PROFILE_WALL_CLOCK_EXCEEDS_RUN_CEILING: profile too slow',
          severity: 'error',
        },
        { node_id: 'node-2', code: 'ENV_MISSING_CAPABILITIES', message: 'ignored', severity: 'error' },
        { node_id: 'node-1', code: 'SANDBOX_MISSING_COMMAND', message: 'not a runner issue', severity: 'error' },
      ],
    })

    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').text()).toContain(
      'ENV_PROFILE_WALL_CLOCK_EXCEEDS_RUN_CEILING: profile too slow',
    )
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').text()).not.toContain('ignored')

    await wrapper.setProps({ validationIssues: [] })
    await wrapper.setProps({
      runError: "Agent 'A' requires capabilities ['docker'] not declared by EnvironmentProfile 'Staging Docker'",
    })
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').text()).toContain(
      "requires capabilities ['docker']",
    )

    await wrapper.setProps({ runError: 'node_environment_profile_binding_disabled: flag required' })
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').text()).toContain(
      'node_environment_profile_binding_disabled',
    )
    wrapper.unmount()
  })

  it('renders a profile load failure with a retry affordance', async () => {
    const wrapper = mountRunner({ profilesError: 'profiles endpoint down' })

    const error = wrapper.find('[data-testid="pipeline-editor-node-runner-error"]')
    expect(error.exists()).toBe(true)
    expect(error.attributes('role')).toBe('alert')
    expect(error.text()).toContain('Failed to load environment profiles')
    expect(error.text()).toContain('profiles endpoint down')
    const retry = wrapper.find('[data-testid="pipeline-editor-node-runner-profiles-retry"]')
    expect(retry.exists()).toBe(true)
    await retry.trigger('click')
    expect(wrapper.emitted('retryProfiles')).toHaveLength(1)
    wrapper.unmount()
  })

  it('does not invent a compatibility warning when a profile carries no declared capabilities', () => {
    const wrapper = mountRunner({
      environmentProfileId: 'prof-docker',
      profiles: [{ id: 'prof-docker', name: 'Docker', provider_type: 'runner_docker', capabilities: [] }],
    })

    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows inherited pipeline-default validation issues with node_id null and ignores non-runner null-node issues', () => {
    const wrapper = mountRunner({
      pipelineDefaultProfileId: 'prof-e2b',
      validationIssues: [
        {
          node_id: null,
          code: 'ENV_MISSING_CAPABILITIES',
          message: "Agent 'A' requires capabilities ['docker'] not declared by EnvironmentProfile 'Cloud Sandbox'",
          severity: 'error',
        },
        { node_id: null, code: 'SANDBOX_MISSING_COMMAND', message: 'not a runner issue', severity: 'error' },
      ],
    })

    const error = wrapper.find('[data-testid="pipeline-editor-node-runner-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain("requires capabilities ['docker']")
    expect(error.text()).not.toContain('not a runner issue')
    wrapper.unmount()
  })

  it('ignores inherited pipeline-default issues on an overridden node unless the message names its effective profile', async () => {
    const wrapper = mountRunner({
      environmentProfileId: 'prof-docker',
      pipelineDefaultProfileId: 'prof-e2b',
      validationIssues: [
        {
          node_id: null,
          code: 'ENV_MISSING_CAPABILITIES',
          message: "Agent 'A' requires capabilities ['docker'] not declared by EnvironmentProfile 'Cloud Sandbox'",
          severity: 'warn',
        },
      ],
    })
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').exists()).toBe(false)

    await wrapper.setProps({
      validationIssues: [
        {
          node_id: null,
          code: 'ENV_PROFILE_NOT_FOUND',
          message: 'EnvironmentProfile prof-docker not found',
          severity: 'error',
        },
      ],
    })
    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').text()).toContain(
      'EnvironmentProfile prof-docker not found',
    )
    wrapper.unmount()
  })

  it('ignores a runner save error that names a different node', () => {
    const wrapper = mountRunner({
      saveError:
        "node_environment_profile_invalid: node 'node-2' environment_profile_id 'x' does not resolve to an environment profile in this organisation",
    })

    expect(wrapper.find('[data-testid="pipeline-editor-node-runner-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows the agent-on-runner summary with the effective runner and source', () => {
    const wrapper = mountRunner({
      pipelineDefaultProfileId: 'prof-e2b',
      showAgentSummary: true,
      agentLabel: 'PR Reviewer v3',
    })

    const summary = wrapper.find('[data-testid="pipeline-editor-node-agent-summary"]')
    expect(summary.exists()).toBe(true)
    expect(summary.text()).toContain('Runs PR Reviewer v3 on')
    expect(summary.text()).toContain(
      `Cloud Sandbox — ${MESSAGES.components.RunnerTier.external_e2b}`,
    )
    expect(summary.text()).toContain(
      MESSAGES.views.PipelineEditorView.node_runner_source_pipeline_default,
    )
    wrapper.unmount()
  })

  it('shows the legacy inline summary when no agent label is bound', async () => {
    const wrapper = mountRunner({
      showAgentSummary: true,
      agentLabel: null,
    })

    expect(wrapper.find('[data-testid="pipeline-editor-node-agent-summary"]').text()).toContain(
      'Legacy inline prompt and commands on',
    )
    expect(
      wrapper.find('[data-testid="pipeline-editor-node-agent-summary"]').text(),
    ).toContain(MESSAGES.views.PipelineEditorView.node_runner_source_legacy_default)

    await wrapper.setProps({ showAgentSummary: false })
    expect(wrapper.find('[data-testid="pipeline-editor-node-agent-summary"]').exists()).toBe(false)
    wrapper.unmount()
  })
})
