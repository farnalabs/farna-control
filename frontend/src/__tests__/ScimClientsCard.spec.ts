import { describe, it, expect, vi, beforeEach, type Mock } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

vi.mock('../lib/api/client', () => ({
  api: { GET: vi.fn(), POST: vi.fn(), DELETE: vi.fn() },
}))

import ScimClientsCard from '../components/settings/ScimClientsCard.vue'
import { api } from '../lib/api/client'

const client = (over: Record<string, unknown> = {}) => ({
  id: 'row-1',
  client_id: 'scim_abc',
  name: 'Entra',
  created_at: '2026-12-28T00:00:00Z',
  secret_rotated_at: null,
  last_token_issued_at: null,
  revoked_at: null,
  minted_by_email: 'admin@example.com',
  minted_by_authorised: true,
  ...over,
})

const details = (over: Record<string, unknown> = {}) => ({
  scim_enabled: true,
  is_target_organisation: true,
  can_mint: true,
  token_endpoint: 'https://farna.example.com/scim/oauth/token',
  scim_base_url: 'https://farna.example.com/scim/v2',
  clients: [client()],
  ...over,
})

const stubs = {
  FormDialog: {
    props: ['modelValue', 'confirmTestId'],
    emits: ['update:modelValue', 'confirm'],
    template:
      '<div v-if="modelValue"><slot /><button :data-testid="confirmTestId" @click="$emit(\'confirm\')">ok</button>' +
      '<button :data-testid="`${confirmTestId}-cancel`" @click="$emit(\'update:modelValue\', false)">no</button></div>',
  },
}

async function mountCard() {
  const wrapper = mount(ScimClientsCard, { global: { stubs } })
  await flushPromises()
  return wrapper
}

const byId = (id: string) => `[data-testid="${id}"]`

beforeEach(() => {
  vi.clearAllMocks()
  ;(api.GET as Mock).mockResolvedValue({ data: details(), error: undefined })
  ;(api.POST as Mock).mockResolvedValue({ data: { client: client(), client_secret: 'scims_shown-once' }, error: undefined })
  ;(api.DELETE as Mock).mockResolvedValue({ data: client(), error: undefined })
})

describe('ScimClientsCard', () => {
  it('shows who minted the secret', async () => {
    const wrapper = await mountCard()
    expect(wrapper.find(byId('scim-minted-by')).text()).toContain('admin@example.com')
    expect(wrapper.find(byId('scim-creator-unauthorised')).exists()).toBe(false)
  })

  it('warns when the minter has lost authority or no longer exists', async () => {
    ;(api.GET as Mock).mockResolvedValue({
      data: details({ clients: [client({ minted_by_email: null, minted_by_authorised: false })] }),
      error: undefined,
    })
    const wrapper = await mountCard()
    expect(wrapper.find(byId('scim-minted-by')).text()).toContain('no longer exists')
    expect(wrapper.find(byId('scim-creator-unauthorised')).text()).toContain('rotate')
  })

  it('shows the connection URLs and clients and says it is unverified', async () => {
    const wrapper = await mountCard()
    expect(wrapper.find(byId('scim-token-endpoint')).text()).toBe('https://farna.example.com/scim/oauth/token')
    expect(wrapper.find(byId('scim-base-url')).text()).toBe('https://farna.example.com/scim/v2')
    expect(wrapper.find(byId('scim-client-row')).text()).toContain('scim_abc')
    expect(wrapper.find(byId('scim-unverified')).text()).toContain('not yet been verified')
  })

  it('stays hidden while SCIM is off and no client exists', async () => {
    ;(api.GET as Mock).mockResolvedValue({ data: details({ scim_enabled: false, clients: [] }), error: undefined })
    const wrapper = await mountCard()
    expect(wrapper.find(byId('scim-clients-card')).exists()).toBe(false)
  })

  it('stays hidden when the response is not a client listing', async () => {
    ;(api.GET as Mock).mockResolvedValue({ data: [], error: undefined })
    const wrapper = await mountCard()
    expect(wrapper.find(byId('scim-clients-card')).exists()).toBe(false)
  })

  it.each([
    [{ scim_enabled: false }, 'not enabled'],
    [{ is_target_organisation: false }, 'different organisation'],
    [{ can_mint: false }, 'Only a system administrator'],
  ])('offers only revoke when a client cannot be minted (%o)', async (over, message) => {
    ;(api.GET as Mock).mockResolvedValue({ data: details(over), error: undefined })
    const wrapper = await mountCard()
    expect(wrapper.find(byId('scim-unavailable')).text()).toContain(message)
    expect(wrapper.find(byId('scim-create')).exists()).toBe(false)
    expect(wrapper.find(byId('scim-rotate')).exists()).toBe(false)
    expect(wrapper.find(byId('scim-revoke')).exists()).toBe(true)
  })

  it('describes revoked and used clients and hides actions on revoked ones', async () => {
    ;(api.GET as Mock).mockResolvedValue({
      data: details({
        clients: [client({ revoked_at: '2026-12-28T00:00:00Z' }), client({ id: 'row-2', last_token_issued_at: '2026-12-28T00:00:00Z' })],
      }),
      error: undefined,
    })
    const wrapper = await mountCard()
    const rows = wrapper.findAll(byId('scim-client-row'))
    expect(rows[0].text()).toContain('Revoked')
    expect(rows[0].find(byId('scim-revoke')).exists()).toBe(false)
    expect(rows[1].text()).toContain('Last token issued')
  })

  it('shows an empty state', async () => {
    ;(api.GET as Mock).mockResolvedValue({ data: details({ clients: [] }), error: undefined })
    const wrapper = await mountCard()
    expect(wrapper.find(byId('scim-no-clients')).exists()).toBe(true)
  })

  it.each([
    ['error body', () => (api.GET as Mock).mockResolvedValue({ data: undefined, error: { detail: 'nope' } })],
    ['rejected call', () => (api.GET as Mock).mockRejectedValue(new Error('nope'))],
  ])('surfaces a load failure from an %s', async (_label, arrange) => {
    arrange()
    const wrapper = await mountCard()
    expect(wrapper.text()).toContain('nope')
  })

  it('creates a client, shows the secret once and wipes it on close', async () => {
    const wrapper = await mountCard()
    await wrapper.find(byId('scim-client-name')).setValue('  Okta ')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    expect(api.POST).toHaveBeenCalledWith('/api/v1/admin/scim/clients', { body: { name: 'Okta' } })
    const secret = wrapper.find(byId('scim-created-client-secret')).element as HTMLInputElement
    expect(secret.value).toBe('scims_shown-once')

    await wrapper.find(byId('scim-secret-done')).trigger('click')
    expect(wrapper.find(byId('scim-created-client-secret')).exists()).toBe(false)
    expect(wrapper.html()).not.toContain('scims_shown-once')
  })

  it('does not create a client with a blank name', async () => {
    const wrapper = await mountCard()
    await wrapper.find('form').trigger('submit')
    expect(api.POST).not.toHaveBeenCalled()
  })

  it.each([
    ['copied', vi.fn().mockResolvedValue(undefined), 'Copied'],
    ['refused', vi.fn().mockRejectedValue(new Error('insecure')), 'manually'],
  ])('reports a %s clipboard write', async (_label, writeText, message) => {
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    const wrapper = await mountCard()
    await wrapper.find(byId('scim-client-name')).setValue('Okta')
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    await wrapper.find(byId('scim-copy-secret')).trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith('scims_shown-once')
    expect(wrapper.find(byId('scim-copy-state')).text()).toContain(message)
  })

  it('rotates after confirmation and shows the new secret', async () => {
    const wrapper = await mountCard()
    await wrapper.find(byId('scim-rotate')).trigger('click')
    expect(api.POST).not.toHaveBeenCalled()
    await wrapper.find(byId('scim-confirm')).trigger('click')
    await flushPromises()
    expect(api.POST).toHaveBeenCalledWith('/api/v1/admin/scim/clients/{client_row_id}/rotate', { params: { path: { client_row_id: 'row-1' } } })
    expect(wrapper.find(byId('scim-created-client-secret')).exists()).toBe(true)
  })

  it('revokes after confirmation and reloads', async () => {
    const wrapper = await mountCard()
    await wrapper.find(byId('scim-revoke')).trigger('click')
    await wrapper.find(byId('scim-confirm')).trigger('click')
    await flushPromises()
    expect(api.DELETE).toHaveBeenCalledWith('/api/v1/admin/scim/clients/{client_row_id}', { params: { path: { client_row_id: 'row-1' } } })
    expect(api.GET).toHaveBeenCalledTimes(2)
  })

  it('cancels a pending action', async () => {
    const wrapper = await mountCard()
    await wrapper.find(byId('scim-revoke')).trigger('click')
    await wrapper.find(byId('scim-confirm-cancel')).trigger('click')
    expect(wrapper.find(byId('scim-confirm')).exists()).toBe(false)
    expect(api.DELETE).not.toHaveBeenCalled()
  })

  it.each([
    ['create', () => (api.POST as Mock).mockResolvedValue({ data: undefined, error: { detail: 'refused' } })],
    ['create', () => (api.POST as Mock).mockRejectedValue(new Error('refused'))],
    ['rotate', () => (api.POST as Mock).mockResolvedValue({ data: undefined, error: { detail: 'refused' } })],
    ['revoke', () => (api.DELETE as Mock).mockResolvedValue({ error: { detail: 'refused' } })],
  ])('shows the error when %s fails', async (action, arrange) => {
    arrange()
    const wrapper = await mountCard()
    if (action === 'create') {
      await wrapper.find(byId('scim-client-name')).setValue('Okta')
      await wrapper.find('form').trigger('submit')
    } else {
      await wrapper.find(byId(`scim-${action}`)).trigger('click')
      await wrapper.find(byId('scim-confirm')).trigger('click')
    }
    await flushPromises()
    expect(wrapper.find(byId('scim-action-error')).text()).toContain('refused')
    expect(wrapper.find(byId('scim-created-client-secret')).exists()).toBe(false)
  })

  it('masks the secret once the reveal countdown ends', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    try {
      const wrapper = await mountCard()
      await wrapper.find(byId('scim-client-name')).setValue('Okta')
      await wrapper.find('form').trigger('submit')
      await flushPromises()
      const secret = () => wrapper.find(byId('scim-created-client-secret')).attributes('type')
      expect(secret()).toBe('text')
      await vi.advanceTimersByTimeAsync(10_000)
      expect(secret()).toBe('password')
    } finally {
      vi.useRealTimers()
    }
  })

  it('ignores a confirm that arrives with nothing pending', async () => {
    const wrapper = await mountCard()
    wrapper.findAllComponents(stubs.FormDialog)[0].vm.$emit('confirm')
    await flushPromises()
    expect(api.POST).not.toHaveBeenCalled()
    expect(api.DELETE).not.toHaveBeenCalled()
  })
})
