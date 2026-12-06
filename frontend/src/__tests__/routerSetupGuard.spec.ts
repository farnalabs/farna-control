import { beforeEach, describe, expect, it, vi } from 'vitest'

// The guard test must drive the REAL router module (the shared setup mocks
// vue-router globally so component tests can call useRouter()). The setup
// module is mocked because the real one performs a network fetch.
vi.mock('vue-router', async () => {
  const actual = await vi.importActual<typeof import('vue-router')>('vue-router')
  return actual
})

const { fetchSetupStatus } = vi.hoisted(() => ({ fetchSetupStatus: vi.fn() }))

vi.mock('../lib/api/setup', () => ({ fetchSetupStatus }))

import { routeTierGuard } from '../router'
import { clearAccessToken, setAccessToken } from '../lib/api/auth'

function makeRoute(name: string, meta: Record<string, unknown> = {}): never {
  return { name, meta, matched: [] } as never
}

beforeEach(() => {
  vi.clearAllMocks()
  clearAccessToken()
})

describe('FAR-3038: first-run setup navigation guard', () => {
  it('routes an anonymous bootstrap to /setup when setup is required and allowed', async () => {
    fetchSetupStatus.mockResolvedValue({ requires_setup: true, setup_allowed: true })
    await expect(routeTierGuard(makeRoute('dashboard'))).resolves.toEqual({ name: 'setup' })
  })

  it('routes the login page to /setup on a fresh install', async () => {
    fetchSetupStatus.mockResolvedValue({ requires_setup: true, setup_allowed: true })
    await expect(routeTierGuard(makeRoute('login'))).resolves.toEqual({ name: 'setup' })
  })

  it('does not redirect when setup is not required', async () => {
    fetchSetupStatus.mockResolvedValue({ requires_setup: false, setup_allowed: true })
    await expect(routeTierGuard(makeRoute('dashboard'))).resolves.toEqual({ name: 'login' })
    await expect(routeTierGuard(makeRoute('login'))).resolves.toBe(true)
  })

  it('keeps a non-loopback client on the login page (CLI hint path)', async () => {
    fetchSetupStatus.mockResolvedValue({ requires_setup: true, setup_allowed: false })
    await expect(routeTierGuard(makeRoute('dashboard'))).resolves.toEqual({ name: 'login' })
    await expect(routeTierGuard(makeRoute('login'))).resolves.toBe(true)
  })

  it('sends /setup to login when the instance no longer needs setup', async () => {
    fetchSetupStatus.mockResolvedValue({ requires_setup: false, setup_allowed: true })
    await expect(routeTierGuard(makeRoute('setup'))).resolves.toEqual({ name: 'login' })
  })

  it('sends /setup to login when this client may not create the admin', async () => {
    fetchSetupStatus.mockResolvedValue({ requires_setup: true, setup_allowed: false })
    await expect(routeTierGuard(makeRoute('setup'))).resolves.toEqual({ name: 'login' })
  })

  it('admits /setup when setup is required and allowed', async () => {
    fetchSetupStatus.mockResolvedValue({ requires_setup: true, setup_allowed: true })
    await expect(routeTierGuard(makeRoute('setup'))).resolves.toBe(true)
  })

  it('sends an authenticated visitor to the dashboard from /setup', async () => {
    setAccessToken('session-token')
    await expect(routeTierGuard(makeRoute('setup'))).resolves.toEqual({ name: 'dashboard' })
    expect(fetchSetupStatus).not.toHaveBeenCalled()
  })

  it('admits a public non-setup route without a token', async () => {
    await expect(routeTierGuard(makeRoute('some-public-route', { public: true }))).resolves.toBe(true)
    expect(fetchSetupStatus).not.toHaveBeenCalled()
  })

  it('sends an authenticated visitor from /login to the dashboard', async () => {
    setAccessToken('session-token')
    await expect(routeTierGuard(makeRoute('login'))).resolves.toEqual({ name: 'dashboard' })
    expect(fetchSetupStatus).not.toHaveBeenCalled()
  })
})
