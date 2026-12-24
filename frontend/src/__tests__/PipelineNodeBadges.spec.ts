import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import enUS from '../locales/en-US.js'
import PipelineNodeBadges from '../components/pipeline/PipelineNodeBadges.vue'
import type { ConnectorBadgeSource } from '../components/pipeline/nodes/NodeRegistry'

const i18n = createI18n({
  legacy: false,
  locale: 'en-US',
  messages: { 'en-US': enUS },
})

function mountBadges(node: Record<string, unknown>, connectors?: ConnectorBadgeSource[]) {
  return mount(PipelineNodeBadges, {
    props: { node, connectors },
    global: { plugins: [i18n] },
  })
}

/** The rendered badge test ids, in order (the outer wrapper is excluded). */
function badgeTestIds(wrapper: ReturnType<typeof mountBadges>): string[] {
  return wrapper
    .findAll('[data-testid="pipeline-node-semantic-badges"] > span')
    .map((badge) => String(badge.attributes('data-testid')))
}

describe('PipelineNodeBadges', () => {
  it('renders connector, allowed-operations and operation badges for a bound node', () => {
    const wrapper = mountBadges(
      {
        node_type: 'connector',
        connector_binding: { type: 'github', instance_id: 'c-1', operation: 'query' },
      },
      [{ id: 'c-1', allowed_operations: ['read', '', 'write'] }],
    )

    expect(badgeTestIds(wrapper)).toEqual([
      'pipeline-node-semantic-connector',
      'pipeline-node-semantic-allowed-operations',
      'pipeline-node-semantic-operation',
    ])
    const connector = wrapper.get('[data-testid="pipeline-node-semantic-connector"]')
    expect(connector.text()).toContain('github')
    expect(connector.findAll('span')).toHaveLength(2)
    expect(wrapper.get('[data-testid="pipeline-node-semantic-allowed-operations"]').text()).toContain('read, write')
    expect(wrapper.get('[data-testid="pipeline-node-semantic-operation"]').text()).toContain('query')
    wrapper.unmount()
  })

  it('renders the connector badge without a detail when the binding has no type', () => {
    const wrapper = mountBadges({
      node_type: 'connector',
      connector_binding: { instance_id: 'c-1', operation: 'dispatch' },
    })

    // `operation: 'dispatch'` is carried by the dispatch badge, not the operation badge.
    expect(badgeTestIds(wrapper)).toEqual(['pipeline-node-semantic-connector'])
    const connector = wrapper.get('[data-testid="pipeline-node-semantic-connector"]')
    expect(connector.findAll('span')).toHaveLength(1)
    wrapper.unmount()
  })

  it('renders a dispatch badge only when a dispatch node carries a resource or action', () => {
    const withTarget = mountBadges({
      node_type: 'dispatch',
      connector_binding: { instance_id: 'c-1', dispatch_action: 'trigger_run' },
    })
    expect(badgeTestIds(withTarget)).toEqual([
      'pipeline-node-semantic-connector',
      'pipeline-node-semantic-dispatch',
    ])
    expect(withTarget.get('[data-testid="pipeline-node-semantic-dispatch"]').text()).toContain('trigger_run')

    const withoutTarget = mountBadges({
      node_type: 'dispatch',
      connector_binding: { instance_id: 'c-1', resource: '', dispatch_action: '' },
    })
    expect(badgeTestIds(withoutTarget)).toEqual(['pipeline-node-semantic-connector'])

    const withoutBinding = mountBadges({ node_type: 'dispatch' })
    expect(badgeTestIds(withoutBinding)).toEqual([])
    withTarget.unmount()
    withoutTarget.unmount()
    withoutBinding.unmount()
  })

  it('renders the router rule-count badge only when the router declares rules', () => {
    const withRules = mountBadges({ node_type: 'router', router_config: { rules: [{}, {}] } })
    expect(badgeTestIds(withRules)).toEqual(['pipeline-node-semantic-router'])
    expect(withRules.get('[data-testid="pipeline-node-semantic-router"]').text()).toContain('2 routes')

    const noRules = mountBadges({ node_type: 'router', router_config: { rules: [] } })
    expect(badgeTestIds(noRules)).toEqual([])

    const rulesNotAList = mountBadges({ node_type: 'router', router_config: { rules: 'two' } })
    expect(badgeTestIds(rulesNotAList)).toEqual([])

    const noConfig = mountBadges({ node_type: 'router' })
    expect(badgeTestIds(noConfig)).toEqual([])
    withRules.unmount()
    noRules.unmount()
    rulesNotAList.unmount()
    noConfig.unmount()
  })

  it('renders HITL and check badges from the gate config', () => {
    const withCheck = mountBadges({
      node_type: 'hitl',
      hitl_config: { label: 'Release approval', check_condition: { check_name: 'release-suite' } },
    })
    expect(badgeTestIds(withCheck)).toEqual([
      'pipeline-node-semantic-hitl',
      'pipeline-node-semantic-check',
    ])
    expect(withCheck.get('[data-testid="pipeline-node-semantic-hitl"]').text()).toContain('Release approval')
    expect(withCheck.get('[data-testid="pipeline-node-semantic-check"]').text()).toContain('release-suite')

    const withoutCheck = mountBadges({ node_type: 'hitl', hitl_config: { label: 'Sign-off' } })
    expect(badgeTestIds(withoutCheck)).toEqual(['pipeline-node-semantic-hitl'])

    const nonStringCheckName = mountBadges({
      node_type: 'hitl',
      hitl_config: { check_condition: { check_name: 42 } },
    })
    expect(badgeTestIds(nonStringCheckName)).toEqual(['pipeline-node-semantic-hitl'])
    expect(nonStringCheckName.get('[data-testid="pipeline-node-semantic-hitl"]').findAll('span')).toHaveLength(1)

    const noGate = mountBadges({ node_type: 'hitl' })
    expect(badgeTestIds(noGate)).toEqual([])
    withCheck.unmount()
    withoutCheck.unmount()
    nonStringCheckName.unmount()
    noGate.unmount()
  })

  it('renders nothing when a node has no semantic fields', () => {
    const wrapper = mountBadges({ node_type: 'agent' })

    expect(badgeTestIds(wrapper)).toEqual([])
    expect(wrapper.find('[data-testid="pipeline-node-semantic-badges"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('ignores a malformed binding and a non-string node type', () => {
    const arrayBinding = mountBadges({ node_type: 'connector', connector_binding: [] })
    expect(badgeTestIds(arrayBinding)).toEqual([])

    const nullBinding = mountBadges({ node_type: 'dispatch', connector_binding: null })
    expect(badgeTestIds(nullBinding)).toEqual([])

    const primitiveBinding = mountBadges({ node_type: 'connector', connector_binding: 'c-1' })
    expect(badgeTestIds(primitiveBinding)).toEqual([])

    const missingInstanceId = mountBadges({
      node_type: 'connector',
      connector_binding: { type: 'github' },
    })
    expect(badgeTestIds(missingInstanceId)).toEqual([])

    const nonStringNodeType = mountBadges({
      node_type: 7,
      hitl_config: { label: 'x' },
      router_config: { rules: [{}] },
    })
    expect(badgeTestIds(nonStringNodeType)).toEqual([])
    arrayBinding.unmount()
    nullBinding.unmount()
    primitiveBinding.unmount()
    missingInstanceId.unmount()
    nonStringNodeType.unmount()
  })

  it('skips the allowed-operations badge when the bound connector is not loaded', () => {
    const node = {
      node_type: 'connector',
      connector_binding: { instance_id: 'c-1', operation: 'write' },
    }

    const noConnectorList = mountBadges(node)
    expect(badgeTestIds(noConnectorList)).toEqual([
      'pipeline-node-semantic-connector',
      'pipeline-node-semantic-operation',
    ])

    const unknownConnector = mountBadges(node, [{ id: 'c-2', allowed_operations: ['read'] }])
    expect(badgeTestIds(unknownConnector)).toEqual([
      'pipeline-node-semantic-connector',
      'pipeline-node-semantic-operation',
    ])
    noConnectorList.unmount()
    unknownConnector.unmount()
  })
})
