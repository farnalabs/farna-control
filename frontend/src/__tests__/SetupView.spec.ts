import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const mockReplace = vi.fn()
const mockPush = vi.fn()

vi.mock('vue-router', () => ({
  useRoute: () => ({ path: '/setup', fullPath: '/setup', params: {}, query: {}, hash: '', matched: [], name: 'setup' }),
  useRouter: () => ({ replace: mockReplace, push: mockPush }),
}))

const { createFirstAdmin, fetchSetupStatus, setAccessToken, setMustChangePassword } = vi.hoisted(() => ({
  createFirstAdmin: vi.fn(),
  fetchSetupStatus: vi.fn(),
  setAccessToken: vi.fn(),
  setMustChangePassword: vi.fn(),
}))

vi.mock('../lib/api/setup', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../lib/api/setup')>()
  return {
    ...actual,
    createFirstAdmin,
    fetchSetupStatus,
    resetSetupStatusCache: vi.fn(),
  }
})

vi.mock('../lib/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../lib/api/client')>()
  return { ...actual, getAccessToken: vi.fn().mockReturnValue(null), setAccessToken }
})

vi.mock('../lib/mustChangePassword', () => ({ setMustChangePassword }))

import SetupView from '../views/SetupView.vue'
import { SetupRequestError } from '../lib/api/setup'

function mountView() {
  return mount(SetupView)
}

async function fillValid(wrapper: ReturnType<typeof mountView>, password = 'C0rr3ct-Horse-Battery') {
  await wrapper.find('[data-testid="setup-email"]').setValue('admin@example.com')
  await wrapper.find('[data-testid="setup-password"]').setValue(password)
  await wrapper.find('[data-testid="setup-confirm"]').setValue(password)
}

function loginResponse(ok = true): Response {
  return {
    ok,
    status: ok ? 200 : 401,
    json: () => Promise.resolve(ok ? { access_token: 'tok', must_change_password: false } : { detail: 'Incorrect email or password' }),
  } as Response
}

describe('FAR-3038: SetupView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    fetchSetupStatus.mockResolvedValue({ requires_setup: true, setup_allowed: true })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(loginResponse(true)))
  })

  it('renders the first-admin form when setup is required and allowed', async () => {
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-submit"]').exists()).toBe(true)
    })
    expect(wrapper.text()).toContain('Create the first administrator')
  })

  it('associates every input with its Field label id', async () => {
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-submit"]').exists()).toBe(true)
    })
    for (const id of ['setup-email', 'setup-display-name', 'setup-password', 'setup-confirm']) {
      expect(wrapper.find(`input#${id}`).exists()).toBe(true)
      expect(wrapper.find(`label[for="${id}"]`).exists()).toBe(true)
    }
    const ids = wrapper.findAll('[id]').map((element) => element.attributes('id'))
    expect(new Set(ids).size).toBe(ids.length)
  })

  it('passes an optional display name to the create call', async () => {
    createFirstAdmin.mockResolvedValue({ account_id: 'a', email: 'admin@example.com', organisation_id: 'o' })
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-submit"]').exists()).toBe(true)
    })
    await wrapper.find('[data-testid="setup-display-name"]').setValue('First Admin')
    await fillValid(wrapper)
    await wrapper.find('form').trigger('submit.prevent')

    await vi.waitFor(() => {
      expect(createFirstAdmin).toHaveBeenCalledWith(expect.objectContaining({ display_name: 'First Admin' }))
    })
  })

  it('redirects to login when setup is not required', async () => {
    fetchSetupStatus.mockResolvedValue({ requires_setup: false, setup_allowed: true })
    mountView()
    await vi.waitFor(() => {
      expect(mockReplace).toHaveBeenCalledWith('/login')
    })
  })

  it('redirects to login when this client may not create the admin', async () => {
    fetchSetupStatus.mockResolvedValue({ requires_setup: true, setup_allowed: false })
    mountView()
    await vi.waitFor(() => {
      expect(mockReplace).toHaveBeenCalledWith('/login')
    })
  })

  it('blocks submission when the passwords do not match', async () => {
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-submit"]').exists()).toBe(true)
    })
    await wrapper.find('[data-testid="setup-email"]').setValue('admin@example.com')
    await wrapper.find('[data-testid="setup-password"]').setValue('C0rr3ct-Horse-Battery')
    await wrapper.find('[data-testid="setup-confirm"]').setValue('Different-Password1')
    await wrapper.find('form').trigger('submit.prevent')

    expect(createFirstAdmin).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="setup-error"]').text()).toContain('Passwords do not match')
  })

  it('blocks submission when the password fails the strength rule', async () => {
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-submit"]').exists()).toBe(true)
    })
    await fillValid(wrapper, 'short')
    await wrapper.find('form').trigger('submit.prevent')

    expect(createFirstAdmin).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="setup-error"]').exists()).toBe(true)
  })

  it('creates the admin, signs in through the login route, and lands on the dashboard', async () => {
    createFirstAdmin.mockResolvedValue({ account_id: 'a', email: 'admin@example.com', organisation_id: 'o' })
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-submit"]').exists()).toBe(true)
    })
    await fillValid(wrapper)
    await wrapper.find('form').trigger('submit.prevent')

    await vi.waitFor(() => {
      expect(createFirstAdmin).toHaveBeenCalledWith({
        email: 'admin@example.com',
        password: 'C0rr3ct-Horse-Battery',
        display_name: null,
      })
      expect(setAccessToken).toHaveBeenCalledWith('tok')
      expect(mockPush).toHaveBeenCalledWith('/')
    })
    expect(setMustChangePassword).toHaveBeenCalledWith(false)
    expect(vi.mocked(fetch)).toHaveBeenCalledWith('/api/v1/auth/login', expect.objectContaining({ method: 'POST' }))
  })

  it('sends the user to login when the setup slot was already taken (409)', async () => {
    createFirstAdmin.mockRejectedValue(new SetupRequestError('An account already exists; setup is complete', 409))
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-submit"]').exists()).toBe(true)
    })
    await fillValid(wrapper)
    await wrapper.find('form').trigger('submit.prevent')

    await vi.waitFor(() => {
      expect(mockReplace).toHaveBeenCalledWith('/login')
    })
  })

  it('surfaces other server failures inline', async () => {
    createFirstAdmin.mockRejectedValue(new SetupRequestError('Password is too weak', 400))
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-submit"]').exists()).toBe(true)
    })
    await fillValid(wrapper)
    await wrapper.find('form').trigger('submit.prevent')

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-error"]').text()).toContain('Password is too weak')
    })
  })

  it('shows the generic failure when the thrown value is not an Error', async () => {
    createFirstAdmin.mockRejectedValue('boom')
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-submit"]').exists()).toBe(true)
    })
    await fillValid(wrapper)
    await wrapper.find('form').trigger('submit.prevent')

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-error"]').text()).toContain('Setup failed. Please try again.')
    })
  })

  it('shows the generic failure when the Error has no message', async () => {
    createFirstAdmin.mockRejectedValue(new Error(''))
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-submit"]').exists()).toBe(true)
    })
    await fillValid(wrapper)
    await wrapper.find('form').trigger('submit.prevent')

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-error"]').text()).toContain('Setup failed. Please try again.')
    })
  })

  it('surfaces the login error detail when sign-in is refused', async () => {
    createFirstAdmin.mockResolvedValue({ account_id: 'a', email: 'admin@example.com', organisation_id: 'o' })
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: false,
        status: 401,
        json: () => Promise.resolve({ detail: 'Incorrect email or password' }),
      } as Response),
    )
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-submit"]').exists()).toBe(true)
    })
    await fillValid(wrapper)
    await wrapper.find('form').trigger('submit.prevent')

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-error"]').text()).toContain('Incorrect email or password')
    })
    expect(setAccessToken).not.toHaveBeenCalled()
  })

  it('falls back to the sign-in failure text when the login error body is not JSON', async () => {
    createFirstAdmin.mockResolvedValue({ account_id: 'a', email: 'admin@example.com', organisation_id: 'o' })
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: false,
        status: 502,
        json: () => Promise.reject(new Error('not json')),
      } as Response),
    )
    const wrapper = mountView()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-submit"]').exists()).toBe(true)
    })
    await fillValid(wrapper)
    await wrapper.find('form').trigger('submit.prevent')

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="setup-error"]').text()).toContain(
        'The account was created, but signing in failed',
      )
    })
  })
})
