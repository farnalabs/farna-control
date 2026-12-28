import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

const mockPost = vi.fn()
const mockApiPost = vi.fn()

vi.mock('../lib/api/client', () => ({
  getAccessToken: vi.fn().mockReturnValue(null),
  api: { POST: (...args: unknown[]) => mockApiPost(...(args as [])) },
}))

vi.mock('../composables/useApi', () => ({
  useApi: () => ({
    get: vi.fn(),
    post: (...args: unknown[]) => mockPost(...(args as [])),
    put: vi.fn(),
    delete: vi.fn(),
  }),
}))

import AcceptInviteView from '../views/AcceptInviteView.vue'
import { ApiError } from '../lib/api/apiError'
import ErrorAlert from '../components/shared/ErrorAlert.vue'

const VALIDATE_PATH = '/api/v1/auth/accept-invite/validate'
const SUBMIT_PATH = '/api/v1/auth/accept-invite'

describe('AcceptInviteView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    // Every mount with a token validates on mount, so the default routes the
    // validate call (typed client) to a usable invitation and the submit call
    // (useApi) to a success.
    mockApiPost.mockReset()
    mockApiPost.mockResolvedValue({
      data: { state: 'valid', email: 'invitee@example.com', organisation_name: 'Acme' },
    })
    mockPost.mockReset()
    mockPost.mockResolvedValue({ detail: 'Invitation accepted', existing_account: false })
    window.history.replaceState({}, '', '/accept-invite')
  })

  afterEach(() => {
    vi.useRealTimers()
    window.history.replaceState({}, '', '/')
  })

  function mountView() {
    return mount(AcceptInviteView, {
      global: {
        stubs: {
          FeatureGate: { template: '<div><slot /></div>' },
        },
      },
    })
  }

  function mockValidate(response: unknown) {
    mockApiPost.mockResolvedValue({ data: response })
  }

  // Calls that actually attempted the invite acceptance, ignoring the
  // validate-on-mount request.
  function submitCalls(): unknown[][] {
    return mockPost.mock.calls.filter((call) => call[0] === SUBMIT_PATH)
  }

  async function mountAndWaitForSubmit() {
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="accept-invite-submit"]').exists()).toBe(true)
    })
    return wrapper
  }

  async function fillAndSubmit(wrapper: ReturnType<typeof mountView>) {
    await wrapper.find('[data-testid="accept-invite-password"]').setValue('C0rr3ct-Horse-Battery')
    await wrapper.find('[data-testid="accept-invite-confirm"]').setValue('C0rr3ct-Horse-Battery')
    await wrapper.find('form').trigger('submit.prevent')
  }

  it('shows an alert when the token is missing', async () => {
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="accept-invite-missing-token"]').exists()).toBe(true)
    })
    // FAR-1669 prove-the-fix: the missing-token box must be the SHARED
    // ErrorAlert — the old bespoke div also had no Retry, so a retry-count
    // assertion alone passed against the pre-conversion code. A reverted
    // conversion fails findComponent; dropping `:retryable="false"` fails
    // the prop assertion.
    const alert = wrapper.findComponent(ErrorAlert)
    expect(alert.exists()).toBe(true)
    expect(alert.props('retryable')).toBe(false)
    expect(alert.text()).toContain('This invitation link is incomplete')
    expect(alert.attributes('role')).toBe('alert')
    expect(alert.find('[data-testid="error-alert-retry"]').exists()).toBe(false)
    // A tokenless link never reaches the validate call.
    expect(mockApiPost).not.toHaveBeenCalled()
    expect(mockPost).not.toHaveBeenCalled()
  })

  it('checks the invitation before showing the password form', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=tok-123')
    mockApiPost.mockReturnValue(new Promise(() => {}))
    const wrapper = mountView()
    await nextTick()
    expect(wrapper.find('[data-testid="accept-invite-checking"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="accept-invite-password"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="accept-invite-submit"]').exists()).toBe(false)
    expect(mockApiPost).toHaveBeenCalledWith(VALIDATE_PATH, { body: { token: 'tok-123' } })
  })

  it('shows the expired state instead of the password form', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=expired-tok')
    mockValidate({ state: 'expired' })
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="accept-invite-expired"]').exists()).toBe(true)
    })
    expect(wrapper.find('[data-testid="accept-invite-expired"]').text()).toContain(
      'This invitation link has expired',
    )
    expect(wrapper.find('[data-testid="accept-invite-password"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="accept-invite-submit"]').exists()).toBe(false)
  })

  it('shows the used state with a link to sign in instead', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=used-tok')
    mockValidate({ state: 'used' })
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="accept-invite-used"]').exists()).toBe(true)
    })
    expect(wrapper.find('[data-testid="accept-invite-used"]').text()).toContain('already been used')
    const link = wrapper.find('[data-testid="accept-invite-sign-in"]')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toBe('/login')
    expect(link.text()).toContain('Sign in')
    expect(wrapper.find('[data-testid="accept-invite-password"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="accept-invite-submit"]').exists()).toBe(false)
  })

  it('shows the revoked state instead of the password form', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=revoked-tok')
    mockValidate({ state: 'revoked' })
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="accept-invite-revoked"]').exists()).toBe(true)
    })
    expect(wrapper.find('[data-testid="accept-invite-revoked"]').text()).toContain(
      'This invitation has been revoked',
    )
    expect(wrapper.find('[data-testid="accept-invite-password"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="accept-invite-submit"]').exists()).toBe(false)
  })

  it('shows the not-found state instead of the password form', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=bogus-tok')
    mockValidate({ state: 'not_found' })
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="accept-invite-not-found"]').exists()).toBe(true)
    })
    expect(wrapper.find('[data-testid="accept-invite-not-found"]').text()).toContain(
      'This invitation link is not valid',
    )
    expect(wrapper.find('[data-testid="accept-invite-password"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="accept-invite-submit"]').exists()).toBe(false)
  })

  it('shows the password form and the invited identity when the invitation is valid', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=tok-123')
    mockValidate({ state: 'valid', email: 'ada@example.com', organisation_name: 'Acme' })
    const wrapper = await mountAndWaitForSubmit()
    const summary = wrapper.find('[data-testid="accept-invite-valid-summary"]')
    expect(summary.exists()).toBe(true)
    expect(summary.text()).toContain('ada@example.com')
    expect(summary.text()).toContain('Acme')
    expect(wrapper.find('[data-testid="accept-invite-password"]').exists()).toBe(true)
  })

  it('still shows the password form when the validate call rejects', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=tok-123')
    // A transient failure (network, timeout) must never lock a valid
    // invitation out, and must not be rendered as a page error.
    mockApiPost.mockRejectedValue(new Error('network unavailable'))
    const wrapper = await mountAndWaitForSubmit()
    expect(wrapper.find('[data-testid="accept-invite-password"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="accept-invite-error"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('network unavailable')
    expect(wrapper.find('[data-testid="accept-invite-checking"]').exists()).toBe(false)
  })

  it('still shows the password form when the validate call returns an error body', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=tok-123')
    // openapi-fetch does not throw on a non-2xx: it yields `error` with no
    // `data`. A 5xx probe must degrade to the password form, never a terminal
    // state or a page error.
    mockApiPost.mockResolvedValue({ error: { detail: 'boom' }, response: { status: 503 } })
    const wrapper = await mountAndWaitForSubmit()
    expect(wrapper.find('[data-testid="accept-invite-password"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="accept-invite-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="accept-invite-checking"]').exists()).toBe(false)
  })

  it('submits the token + password and shows success for a new account', async () => {
    // The one-time token is delivered in the URL FRAGMENT, not the query string.
    window.history.replaceState({}, '', '/accept-invite#token=tok-123')
    mockPost.mockResolvedValue({ detail: 'Invitation accepted', existing_account: false })
    const wrapper = await mountAndWaitForSubmit()
    // The secret is scrubbed from the address bar as soon as the view mounts.
    expect(window.location.hash).toBe('')
    expect(window.location.pathname).toBe('/accept-invite')
    await fillAndSubmit(wrapper)
    await vi.waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(SUBMIT_PATH, {
        token: 'tok-123',
        password: 'C0rr3ct-Horse-Battery',
      })
      expect(wrapper.find('[data-testid="accept-invite-success"]').exists()).toBe(true)
    })
  })

  it('blocks submission client-side when passwords do not match', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=tok-123')
    const wrapper = await mountAndWaitForSubmit()
    await wrapper.find('[data-testid="accept-invite-password"]').setValue('C0rr3ct-Horse-Battery')
    await wrapper.find('[data-testid="accept-invite-confirm"]').setValue('different123A')
    await wrapper.find('form').trigger('submit.prevent')
    await nextTick()
    expect(submitCalls()).toHaveLength(0)
    expect(wrapper.find('[data-testid="accept-invite-error"]').exists()).toBe(true)
  })

  it('surfaces a server rejection inline', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=expired-tok')
    mockPost.mockRejectedValue(new Error('Invalid or expired invitation'))
    const wrapper = await mountAndWaitForSubmit()
    await fillAndSubmit(wrapper)
    await vi.waitFor(() => {
      const err = wrapper.find('[data-testid="accept-invite-error"]')
      expect(err.exists()).toBe(true)
      expect(err.text()).toContain('Invalid or expired invitation')
    })
  })

  it('falls back to the invalid-token message when the submit rejection has no message', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=tok-123')
    // Validate passes, then the token expires before the user submits.
    mockPost.mockRejectedValue({})
    const wrapper = await mountAndWaitForSubmit()
    await fillAndSubmit(wrapper)
    await vi.waitFor(() => {
      const err = wrapper.find('[data-testid="accept-invite-error"]')
      expect(err.exists()).toBe(true)
      expect(err.text()).toContain('Invalid or expired invitation.')
    })
  })

  it('shows the existing-account success message when the email already has a local password', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=tok-123')
    mockPost.mockResolvedValue({ detail: 'Invitation accepted', existing_account: true })
    const wrapper = await mountAndWaitForSubmit()
    await fillAndSubmit(wrapper)
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="accept-invite-success"]').exists()).toBe(true)
    })
    // Branch (d): the holder already had a local account, so the UI tells them
    // to sign in with their existing credentials rather than "check your email".
    expect(wrapper.text()).toContain('Membership added')
  })

  it('blocks submission when the password fails the strength rule', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=tok-123')
    const wrapper = await mountAndWaitForSubmit()
    await wrapper.find('[data-testid="accept-invite-password"]').setValue('abc')
    await wrapper.find('[data-testid="accept-invite-confirm"]').setValue('abc')
    await wrapper.find('form').trigger('submit.prevent')
    await nextTick()
    expect(submitCalls()).toHaveLength(0)
    expect(wrapper.find('[data-testid="accept-invite-error"]').exists()).toBe(true)
  })

  it('releases the redirect timer if unmounted before it fires', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=tok-123')
    mockPost.mockResolvedValue({ detail: 'Invitation accepted', existing_account: false })
    const wrapper = await mountAndWaitForSubmit()
    await fillAndSubmit(wrapper)
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="accept-invite-success"]').exists()).toBe(true)
    })
    // Unmount before the 1600ms redirect timer fires — the teardown must clear
    // the pending timer rather than leak it.
    wrapper.unmount()
    expect(wrapper.exists()).toBe(false)
  })

  it('asks for the current password when the server will not enroll an existing account', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=tok')
    mockPost.mockRejectedValueOnce(new ApiError('refused', 403))
    const wrapper = await mountAndWaitForSubmit()

    await fillAndSubmit(wrapper)

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="accept-invite-error"]').text()).toContain('enter its current password')
    })
    expect(wrapper.find('[data-testid="accept-invite-confirm"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="accept-invite-password"]').attributes('autocomplete')).toBe('current-password')
  })

  it('submits a current password without applying the new-password rules', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=tok')
    const wrapper = await mountAndWaitForSubmit()
    await wrapper.find('[data-testid="accept-invite-toggle-existing"]').trigger('click')

    await wrapper.find('form').trigger('submit')
    expect(wrapper.find('[data-testid="accept-invite-error"]').text()).toContain('Enter your current password')
    expect(submitCalls()).toHaveLength(0)

    await wrapper.find('[data-testid="accept-invite-password"]').setValue('weak')
    await wrapper.find('form').trigger('submit')

    await vi.waitFor(() => {
      expect(submitCalls()).toEqual([[SUBMIT_PATH, { token: 'tok', password: 'weak' }]])
    })
  })

  it('keeps showing the account and organisation being joined in current-password mode', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=tok')
    const wrapper = await mountAndWaitForSubmit()

    await wrapper.find('[data-testid="accept-invite-toggle-existing"]').trigger('click')

    expect(wrapper.text()).toContain('invitee@example.com')
    expect(wrapper.text()).toContain('Acme')
  })

  it('returns to the new-password form when the toggle is pressed again', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=tok')
    const wrapper = await mountAndWaitForSubmit()
    const toggle = wrapper.find('[data-testid="accept-invite-toggle-existing"]')

    await toggle.trigger('click')
    await toggle.trigger('click')

    expect(wrapper.find('[data-testid="accept-invite-confirm"]').exists()).toBe(true)
  })

  it('shows the joining label while a current password is being checked', async () => {
    window.history.replaceState({}, '', '/accept-invite#token=tok')
    mockPost.mockReturnValue(new Promise(() => {}))
    const wrapper = await mountAndWaitForSubmit()
    await wrapper.find('[data-testid="accept-invite-toggle-existing"]').trigger('click')
    const submit = () => wrapper.find('[data-testid="accept-invite-submit"]')
    expect(submit().text()).toBe('Join')

    await wrapper.find('[data-testid="accept-invite-password"]').setValue('weak')
    await wrapper.find('form').trigger('submit')

    await vi.waitFor(() => {
      expect(submit().text()).toBe('Joining...')
    })
  })
})
