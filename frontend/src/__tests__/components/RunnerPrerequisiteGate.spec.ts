import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

const getAccessTokenMock = vi.hoisted(() => vi.fn())

vi.mock('../../lib/api/client', () => ({
  getAccessToken: (...args: unknown[]) => getAccessTokenMock(...args),
}))

import RunnerPrerequisiteGate from '../../components/onboarding/RunnerPrerequisiteGate.vue'

const RouterLinkStub = {
  name: 'RouterLink',
  props: ['to'],
  emits: ['click'],
  template: '<a :data-route="String(to && to.name)" @click="$emit(\'click\')"><slot /></a>',
}

function tokenFor(role: string): string {
  return `x.${btoa(JSON.stringify({ sub: 'user-1', org_role: role, is_system_admin: false }))}.y`
}

const readyRunner = {
  state: 'ready' as const,
  runner: 'bundled-runner',
  reason: null,
  fix: null,
  required_for_first_run: false,
}

const notReadyRunner = {
  state: 'not_ready' as const,
  runner: null,
  reason: 'Docker engine unreachable on this host',
  fix: 'Start the Docker engine, or configure an E2B or Kubernetes runner profile',
  required_for_first_run: true,
}

const unknownRunner = {
  state: 'unknown' as const,
  runner: null,
  reason: null,
  fix: null,
  required_for_first_run: false,
}

function mountGate(over: Record<string, unknown> = {}) {
  return mount(RunnerPrerequisiteGate, {
    props: {
      runnerReadiness: null,
      rechecking: false,
      ...over,
    },
    global: {
      stubs: { RouterLink: RouterLinkStub },
    },
  })
}

const writeText = vi.fn()

beforeEach(() => {
  getAccessTokenMock.mockReset()
  getAccessTokenMock.mockReturnValue(tokenFor('admin'))
  writeText.mockReset()
  writeText.mockResolvedValue(undefined)
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: { writeText },
  })
})

describe('RunnerPrerequisiteGate - ready state', () => {
  it('names the runner, states it can execute and offers the sandbox next step', async () => {
    const wrapper = mountGate({ runnerReadiness: readyRunner })

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate"]').attributes('data-runner-state')).toBe('ready')
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-status"]').text()).toContain('bundled-runner')
    expect(wrapper.text()).toContain('can run agents that edit code and run tools')

    const link = wrapper.find('[data-testid="first-run-wizard-runner-gate-sandbox-run"]')
    expect(link.exists()).toBe(true)
    expect(link.attributes('data-route')).toBe('pipeline-list')

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-recheck"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-ask-admin"]').exists()).toBe(false)

    await link.trigger('click')
    expect(wrapper.emitted('navigate')).toHaveLength(1)
  })

  it('still renders ready without a runner name rather than downgrading the state', () => {
    const wrapper = mountGate({ runnerReadiness: { ...readyRunner, runner: null } })

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate"]').attributes('data-runner-state')).toBe('ready')
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-status"]').text()).toBe('Runner ready')
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-sandbox-run"]').exists()).toBe(true)
  })
})

describe('RunnerPrerequisiteGate - not_ready state', () => {
  it('shows the specific reason and fix, hard-blocks the sandbox step and lets an admin open Runners', async () => {
    const wrapper = mountGate({ runnerReadiness: notReadyRunner })

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate"]').attributes('data-runner-state')).toBe('not_ready')
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-status"]').text()).toContain('cannot run agent tool-work yet')
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-reason"]').text()).toContain('Docker engine unreachable on this host')
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-fix"]').text()).toContain('Start the Docker engine')

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-sandbox-run"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-ask-admin"]').exists()).toBe(false)

    const runnersLink = wrapper.find('[data-testid="first-run-wizard-runner-gate-runners-link"]')
    expect(runnersLink.attributes('data-route')).toBe('admin-runners-profiles')
    await runnersLink.trigger('click')
    expect(wrapper.emitted('navigate')).toHaveLength(1)

    await wrapper.find('[data-testid="first-run-wizard-runner-gate-recheck"]').trigger('click')
    expect(wrapper.emitted('recheck')).toHaveLength(1)
  })

  it('falls back to the built-in guidance when the payload carries no reason or fix', () => {
    const wrapper = mountGate({
      runnerReadiness: { ...notReadyRunner, reason: null, fix: null },
    })

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-reason"]').text()).toContain('No usable sandbox runner is active')
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-fix"]').text()).toContain('Docker engine')
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-fix"]').text()).toContain('E2B or Kubernetes')
  })

  it('shows the loading label while a re-check is in flight', () => {
    const wrapper = mountGate({ runnerReadiness: notReadyRunner, rechecking: true })

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-recheck"]').text()).toContain('Checking...')
  })
})

describe('RunnerPrerequisiteGate - unknown state', () => {
  it('does not present an unknown state as ready and hard-blocks the sandbox step', async () => {
    for (const readiness of [null, unknownRunner]) {
      const wrapper = mountGate({ runnerReadiness: readiness })

      expect(wrapper.find('[data-testid="first-run-wizard-runner-gate"]').attributes('data-runner-state')).toBe('unknown')
      const status = wrapper.find('[data-testid="first-run-wizard-runner-gate-status"]').text()
      expect(status).toContain('not verified yet')
      expect(status).not.toContain('Runner ready')
      expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-sandbox-run"]').exists()).toBe(false)

      await wrapper.find('[data-testid="first-run-wizard-runner-gate-recheck"]').trigger('click')
      expect(wrapper.emitted('recheck')).toHaveLength(1)
    }
  })
})

describe('RunnerPrerequisiteGate - non-admin path', () => {
  it('offers a copyable ask-an-admin request instead of the admin Runners link for an operator', async () => {
    getAccessTokenMock.mockReturnValue(tokenFor('operator'))
    const wrapper = mountGate({ runnerReadiness: notReadyRunner })

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-runners-link"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-ask-admin"]').exists()).toBe(true)

    const message = wrapper.find('[data-testid="first-run-wizard-runner-gate-request-message"]').text()
    expect(message).toContain('Docker engine unreachable on this host')
    expect(message).toContain('configure an E2B or Kubernetes runner profile')

    await wrapper.find('[data-testid="first-run-wizard-runner-gate-copy-request"]').trigger('click')
    await flushPromises()

    expect(writeText).toHaveBeenCalledWith(message)
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-copy-status"]').text()).toContain('copied to clipboard')

    await wrapper.setProps({ runnerReadiness: unknownRunner })
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-copy-status"]').text()).toBe('')
  })

  it('offers the sandbox step to a non-admin once the runner is ready without asking for an admin', () => {
    getAccessTokenMock.mockReturnValue(tokenFor('viewer'))
    const wrapper = mountGate({ runnerReadiness: readyRunner })

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-sandbox-run"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-ask-admin"]').exists()).toBe(false)
  })

  it('treats a viewer as non-admin and reports a clipboard failure honestly', async () => {
    getAccessTokenMock.mockReturnValue(tokenFor('viewer'))
    writeText.mockRejectedValueOnce(new Error('clipboard denied'))
    const wrapper = mountGate({ runnerReadiness: unknownRunner })

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-ask-admin"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-request-message"]').text()).toContain('no fresh runner health probe')

    await wrapper.find('[data-testid="first-run-wizard-runner-gate-copy-request"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-copy-status"]').text()).toContain('Could not copy automatically')
  })

  it('treats a missing role token as non-admin without rendering a disabled dead end', () => {
    getAccessTokenMock.mockReturnValue(null)
    const wrapper = mountGate({ runnerReadiness: notReadyRunner })

    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-ask-admin"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-recheck"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-runner-gate-copy-request"]').attributes('disabled')).toBeUndefined()
  })
})
