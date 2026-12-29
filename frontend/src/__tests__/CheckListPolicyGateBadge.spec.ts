// Component tests for the check-list policy-gate badge (FAR-1694).
// `escalate` is a real policy-gate action between warn and block; the badge
// must render each action with its own label and a distinct non-destructive
// style instead of collapsing escalate into the warn badge.
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'

import CheckList from '../components/check/CheckList.vue'

const checks = [
  {
    id: 'check-warn',
    pipeline_id: 'p1',
    node_id: null,
    name: 'Warned Check',
    check_type: 'regex',
    config_json: {},
    created_by: 'user-1',
  },
  {
    id: 'check-escalate',
    pipeline_id: 'p1',
    node_id: null,
    name: 'Escalated Check',
    check_type: 'regex',
    config_json: {},
    created_by: 'user-1',
  },
  {
    id: 'check-block',
    pipeline_id: 'p1',
    node_id: null,
    name: 'Blocked Check',
    check_type: 'regex',
    config_json: {},
    created_by: 'user-1',
  },
  {
    id: 'check-gateless',
    pipeline_id: 'p1',
    node_id: null,
    name: 'Gateless Check',
    check_type: 'regex',
    config_json: {},
    created_by: 'user-1',
  },
]

function mountList(checkGateActions: Record<string, string>) {
  return mount(CheckList, {
    props: {
      checks,
      checksError: null,
      checksLoading: false,
      selectedPipelineId: 'p1',
      checkGateActions,
      canDeleteCheck: false,
      deletingCheckId: null,
      deleting: false,
    },
  })
}

describe('CheckList policy-gate badge', () => {
  it('renders each policy-gate action with its own label and class', () => {
    const wrapper = mountList({
      'check-warn': 'warn',
      'check-escalate': 'escalate',
      'check-block': 'block',
    })

    const badges = wrapper.findAll('[data-testid="policy-gate-badge"]')
    expect(badges).toHaveLength(3)

    const expected = [
      { label: 'warn', className: 'bg-warning/10' },
      { label: 'escalate', className: 'bg-primary/10' },
      { label: 'block', className: 'bg-destructive/10' },
    ]
    for (let index = 0; index < expected.length; index++) {
      expect(badges[index].text()).toBe(expected[index].label)
      expect(badges[index].classes()).toContain(expected[index].className)
    }

    // Each action keeps its own class: escalate is neither the warn nor the
    // destructive presentation it collapses into without the mapping.
    expect(badges[1].classes()).not.toContain('bg-warning/10')
    expect(badges[1].classes()).not.toContain('bg-destructive/10')
  })

  it('falls back to the warn presentation for an unknown action', () => {
    const wrapper = mountList({ 'check-warn': 'unexpected-action' })

    const badges = wrapper.findAll('[data-testid="policy-gate-badge"]')
    expect(badges).toHaveLength(1)
    expect(badges[0].text()).toBe('warn')
    expect(badges[0].classes()).toContain('bg-warning/10')
    expect(badges[0].classes()).not.toContain('bg-primary/10')
    expect(badges[0].classes()).not.toContain('bg-destructive/10')
  })

  it('renders no badge for a check without a gate', () => {
    const wrapper = mountList({ 'check-warn': 'warn' })

    expect(wrapper.findAll('[data-testid="policy-gate-badge"]')).toHaveLength(1)
    expect(wrapper.text()).not.toContain('escalate')
  })
})
