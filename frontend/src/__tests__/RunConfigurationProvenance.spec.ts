import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import RunConfigurationProvenance from '../components/runs/RunConfigurationProvenance.vue'

const SHA = 'a'.repeat(64)

function mountWith(output: unknown) {
  return mount(RunConfigurationProvenance, { props: { output } })
}

describe('RunConfigurationProvenance', () => {
  it('renders the reported digest when profile_tree_sha is present', () => {
    const wrapper = mountWith({ profile_tree_sha: SHA })
    const sha = wrapper.find('[data-testid="run-detail-configuration-provenance-sha"]')
    expect(sha.exists()).toBe(true)
    expect(sha.text()).toBe(SHA)
    // No probe block when the run reported no probe.
    expect(wrapper.find('[data-testid="run-detail-configuration-provenance-probe"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders the probe block even when the digest is absent', () => {
    // Presence probe only: the block renders, but the digest v-if is false.
    const wrapper = mountWith({ presence_probe: { status: 'passed' } })
    expect(wrapper.find('[data-testid="run-detail-configuration-provenance"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-detail-configuration-provenance-sha"]').exists()).toBe(false)
    const probe = wrapper.find('[data-testid="run-detail-configuration-provenance-probe"]')
    expect(probe.exists()).toBe(true)
    expect(probe.text()).toContain('passed')
    // Method and elapsed are absent -> their v-if branches are not taken.
    expect(probe.text()).not.toContain('Method')
    expect(probe.text()).not.toContain('Elapsed')
    wrapper.unmount()
  })

  it('renders method and elapsed when the probe carries them', () => {
    const wrapper = mountWith({ presence_probe: { status: 'passed', method: 'http', elapsed_seconds: 2.5 } })
    const probe = wrapper.find('[data-testid="run-detail-configuration-provenance-probe"]')
    expect(probe.text()).toContain('http')
    expect(probe.text()).toContain('2.5s')
    wrapper.unmount()
  })

  it('drops a non-numeric, non-finite or negative elapsed value', () => {
    for (const elapsed of ['2.5', Number.POSITIVE_INFINITY, Number.NaN, -1]) {
      const wrapper = mountWith({ presence_probe: { status: 'passed', elapsed_seconds: elapsed } })
      const probe = wrapper.find('[data-testid="run-detail-configuration-provenance-probe"]')
      expect(probe.exists()).toBe(true)
      expect(probe.text()).not.toContain('Elapsed')
      wrapper.unmount()
    }
  })

  it('renders nothing for a non-object or array output', () => {
    for (const output of [null, undefined, 'text', 5, []]) {
      const wrapper = mountWith(output)
      expect(wrapper.find('[data-testid="run-detail-configuration-provenance"]').exists()).toBe(false)
      wrapper.unmount()
    }
  })

  it('renders nothing when the probe lacks a string status', () => {
    const wrapper = mountWith({ presence_probe: { status: 42 } })
    expect(wrapper.find('[data-testid="run-detail-configuration-provenance"]').exists()).toBe(false)
    wrapper.unmount()
  })
})
