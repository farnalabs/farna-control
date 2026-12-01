// Using the assistant needs the runner role: the assistant's controls are only
// offered to an org role the backend accepts. The first block reads the backend
// permission registry so the frontend copy cannot drift unnoticed.
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const session = vi.hoisted(() => ({ role: 'viewer' }))
const apiMocks = vi.hoisted(() => ({
  GET: vi.fn(),
  POST: vi.fn(),
  PUT: vi.fn(),
  PATCH: vi.fn(),
  DELETE: vi.fn(),
}))

vi.mock('@/lib/api/client', () => ({
  api: apiMocks,
  getAccessToken: vi.fn(() => 'mock-token'),
  getAuthHeaders: vi.fn(() => ({})),
  setAccessToken: vi.fn(),
  clearAccessTokenForLogout: vi.fn(),
  isDemoSession: vi.fn(() => false),
  onAuthChange: vi.fn(() => vi.fn()),
}))
vi.mock('@/lib/jwt', () => ({
  decodeJwtPayload: () => ({ org_role: session.role }),
  principalSubject: () => null,
}))
vi.mock('vue-router', async (importOriginal) => ({
  ...(await importOriginal<typeof import('vue-router')>()),
  useRoute: () => ({ name: 'dashboard', path: '/', params: {}, query: {}, meta: {} }),
  useRouter: () => ({ push: vi.fn(), currentRoute: { value: { path: '/' } } }),
}))
vi.mock('@/stores/planStore', () => ({
  usePlanStore: () => ({
    devMode: true,
    loaded: true,
    features: {},
    fetchPlan: vi.fn(() => Promise.resolve()),
    featureEnabled: () => true,
    userPermissions: [],
    permissionsLoaded: true,
    fetchPermissions: vi.fn(() => Promise.resolve()),
    hasPermission: () => false,
  }),
}))

import AppLayout from '../components/AppLayout.vue'
import AnalyzeRunButton from '../components/runs/AnalyzeRunButton.vue'
import AssistantOnlyView from '../views/AssistantOnlyView.vue'
import UserAssistantSkillsView from '../views/UserAssistantSkillsView.vue'
import { ASSISTANT_PERMISSION_ROLES } from '../composables/useAssistantPermissions'

const registrySource = readFileSync(
  resolve(__dirname, '../../../backend/src/farna/auth/permissions.py'),
  'utf-8',
)

const SKILL = {
  id: 's-1',
  name: 'Skill one',
  description: null,
  triggers: [],
  body: 'Body',
  active: true,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
}

let wrapper: VueWrapper | null = null

const has = (testid: string) => wrapper!.find(`[data-testid="${testid}"]`).exists()

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  session.role = 'viewer'
  setActivePinia(createPinia())
  apiMocks.GET.mockImplementation((url: string) =>
    Promise.resolve({
      data: url === '/api/v1/me/assistant/skills' ? [SKILL] : { items: [] },
      error: undefined,
    }),
  )
  apiMocks.POST.mockResolvedValue({ data: { id: 'sess-1', session_number: 1 }, error: undefined })
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
})

describe('assistant permission map', () => {
  it.each(Object.entries(ASSISTANT_PERMISSION_ROLES))(
    'requires the same minimum role for %s as the backend registry',
    (permission, role) => {
      const declared = new RegExp(`^\\s*"${permission.replaceAll('.', '\\.')}": "(\\w+)",`, 'm')
      expect(declared.exec(registrySource)?.[1]).toBe(role)
    },
  )
})

describe('app shell assistant panel', () => {
  const mountShell = async () => {
    wrapper = mount(AppLayout, {
      shallow: true,
      global: { stubs: { AssistantPanel: { template: '<div data-testid="assistant-panel-stub" />' } } },
    })
    await flushPromises()
  }

  it('offers no assistant panel or launcher to a viewer', async () => {
    await mountShell()
    expect(has('assistant-panel-stub')).toBe(false)
  })

  it('offers the assistant panel to a runner', async () => {
    session.role = 'runner'
    await mountShell()
    expect(has('assistant-panel-stub')).toBe(true)
  })
})

describe('assistant-only page', () => {
  const mountPage = async () => {
    wrapper = mount(AssistantOnlyView, {
      global: {
        stubs: {
          AssistantChat: true,
          AssistantSkillManager: true,
          AssistantContextSources: true,
          AssistantSessionDrawer: true,
        },
      },
    })
    await flushPromises()
  }

  it('tells a viewer the runner role is needed and makes no assistant requests', async () => {
    await mountPage()

    expect(wrapper!.find('[data-testid="assistant-only-unavailable"]').text()).toContain('runner role')
    expect(has('assistant-only-new-tab')).toBe(false)
    expect(apiMocks.GET).not.toHaveBeenCalled()
    expect(apiMocks.POST).not.toHaveBeenCalled()
  })

  it('gives a runner the chat workspace', async () => {
    session.role = 'runner'
    await mountPage()

    expect(has('assistant-only-unavailable')).toBe(false)
    expect(has('assistant-only-new-tab')).toBe(true)
  })
})

describe('analyze run button', () => {
  const mountButton = async () => {
    wrapper = mount(AnalyzeRunButton, {
      props: {
        run: {
          runId: 'run-1',
          runNumber: 1,
          pipelineId: 'pipe-1',
          pipelineName: 'Pipeline',
          status: 'failed',
          errorCode: null,
          errorDetail: null,
          failingNode: null,
        },
      },
    })
    await flushPromises()
  }

  it('is not offered to a viewer and checks nothing on load', async () => {
    await mountButton()

    expect(has('run-detail-analyze-button')).toBe(false)
    expect(apiMocks.GET).not.toHaveBeenCalled()
  })

  it('is offered to a runner', async () => {
    session.role = 'runner'
    await mountButton()

    expect(has('run-detail-analyze-button')).toBe(true)
  })
})

describe('personal assistant skills page', () => {
  const mountPage = async () => {
    wrapper = mount(UserAssistantSkillsView)
    await flushPromises()
  }

  it('shows a viewer their skills without add, edit, delete or toggle actions', async () => {
    await mountPage()

    expect(has('assistant-user-skill-row-s-1')).toBe(true)
    expect(has('assistant-user-skills-read-only')).toBe(true)
    expect(has('assistant-user-skills-add')).toBe(false)
    expect(has('assistant-user-skill-edit-s-1')).toBe(false)
    expect(has('assistant-user-skill-delete-s-1')).toBe(false)
    const toggle = wrapper!.find('[data-testid="assistant-user-skill-toggle-s-1"]')
    expect(toggle.attributes('disabled')).toBeDefined()
    expect(apiMocks.PUT).not.toHaveBeenCalled()
  })

  it('gives a runner every skill action', async () => {
    session.role = 'runner'
    await mountPage()

    expect(has('assistant-user-skills-read-only')).toBe(false)
    expect(has('assistant-user-skills-add')).toBe(true)
    expect(has('assistant-user-skill-edit-s-1')).toBe(true)
    expect(has('assistant-user-skill-delete-s-1')).toBe(true)
    const toggle = wrapper!.find('[data-testid="assistant-user-skill-toggle-s-1"]')
    expect(toggle.attributes('disabled')).toBeUndefined()
  })
})
