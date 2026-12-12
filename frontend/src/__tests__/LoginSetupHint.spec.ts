import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const cached = vi.hoisted(() => ({ value: null as { requires_setup: boolean; setup_allowed: boolean } | null }))

vi.mock('../lib/api/setup', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../lib/api/setup')>()
  return { ...actual, getCachedSetupStatus: () => cached.value }
})

import LoginView from '../views/LoginView.vue'

function loginContextResponse(): Response {
  return {
    ok: true,
    json: () => Promise.resolve({ multi_org: false, org: { slug: 'default', name: 'Default Organisation' } }),
  } as Response
}

function ssoProvidersResponse(): Response {
  return { ok: true, json: () => Promise.resolve({ oidc: [], saml: false }) } as Response
}

function stubAnonymousReads() {
  vi.spyOn(global, 'fetch').mockImplementation((input) => {
    const url = String(input)
    if (url.includes('/api/v1/auth/login-context')) return Promise.resolve(loginContextResponse())
    if (url.includes('/api/v1/auth/sso/providers')) return Promise.resolve(ssoProvidersResponse())
    return Promise.resolve({ ok: false, status: 500, json: () => Promise.resolve({}) } as Response)
  })
}

describe('FAR-3038: login-page setup hint', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    cached.value = null
    stubAnonymousReads()
  })

  it('shows the exact CLI fallback when setup is required but this client is not loopback', async () => {
    cached.value = { requires_setup: true, setup_allowed: false }
    const wrapper = mount(LoginView)
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="login-email"]').exists()).toBe(true)
    })
    const hint = wrapper.find('[data-testid="login-setup-hint"]')
    expect(hint.exists()).toBe(true)
    expect(hint.text()).toContain('No account exists yet')
    expect(hint.text()).toContain('farna-control users add you@example.com --admin')
    expect(hint.text()).toContain('FARNA_CONTROL_USERS')
    expect(hint.text()).toContain('farna-control users add on the server')
    expect(hint.text()).toContain('The first account becomes')
    expect(hint.text()).toContain('system administrator')
  })

  it('shows no hint when setup is not required', async () => {
    cached.value = { requires_setup: false, setup_allowed: true }
    const wrapper = mount(LoginView)
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="login-email"]').exists()).toBe(true)
    })
    expect(wrapper.find('[data-testid="login-setup-hint"]').exists()).toBe(false)
  })

  it('shows no hint when this loopback client is being routed to setup', async () => {
    cached.value = { requires_setup: true, setup_allowed: true }
    const wrapper = mount(LoginView)
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="login-email"]').exists()).toBe(true)
    })
    expect(wrapper.find('[data-testid="login-setup-hint"]').exists()).toBe(false)
  })
})
