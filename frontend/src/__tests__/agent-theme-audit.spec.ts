import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick, type Component } from 'vue'

vi.mock('vue-router', () => ({
  useRouter: vi.fn(() => ({ push: vi.fn(), isReady: vi.fn(() => Promise.resolve()) })),
  useRoute: vi.fn(() => ({ name: 'login', params: { id: 'test-id' }, path: '/', query: {} })),
  RouterLink: { template: '<a><slot /></a>' },
  // RunDetailView pulls in the Analyze action (FAR-1235), whose assistant
  // store chain imports @/router — that module builds a router on import.
  createRouter: vi.fn(() => ({
    install: vi.fn(),
    push: vi.fn(),
    replace: vi.fn(),
    resolve: vi.fn(),
    go: vi.fn(),
    back: vi.fn(),
    forward: vi.fn(),
    beforeEach: vi.fn(),
    afterEach: vi.fn(),
    onError: vi.fn(),
    currentRoute: { value: {} },
    getRoutes: vi.fn(() => []),
    addRoute: vi.fn(),
    removeRoute: vi.fn(),
    hasRoute: vi.fn(() => false),
    isReady: vi.fn(() => Promise.resolve(true)),
  })),
  createWebHistory: vi.fn(() => ({})),
}))

vi.mock('../composables/useApi', () => ({
  useApi: vi.fn(() => ({
    get: vi.fn().mockResolvedValue({ items: [] }),
    post: vi.fn().mockResolvedValue({}),
    put: vi.fn().mockResolvedValue({}),
    del: vi.fn().mockResolvedValue({}),
  })),
}))

vi.mock('../lib/api/client', () => ({
  api: {
    GET: vi.fn().mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            run_id: 'test-run-id',
            pipeline_id: 'test-pipeline',
            status: 'complete',
            queue_priority: 5,
          },
          error: null,
        })
      }
      return Promise.resolve({ data: { items: [], total: 0 }, error: null })
    }),
    POST: vi.fn().mockResolvedValue({ data: {}, error: null }),
    PUT: vi.fn().mockResolvedValue({ data: {}, error: null }),
    DELETE: vi.fn().mockResolvedValue({ response: { status: 204, ok: true }, error: null }),
  },
  getAccessToken: vi.fn(() => null),
  setAccessToken: vi.fn(),
  onAuthChange: vi.fn(),
}))

vi.mock('../stores/planStore', () => ({
  usePlanStore: vi.fn(() => ({
    fetchPlan: vi.fn(),
    currentTier: 'community',
    features: {},
    isTeam: false,
    isLoading: false,
    isFree: true,
    featureEnabled: vi.fn(() => true),
    // FAR-47: PageTabs consults the tier API to resolve locked tabs.
    isAtMinimumTier: vi.fn(() => false),
    getTierLabel: vi.fn((tierId: string) => tierId),
  })),
}))

import AdminAuditView from '../views/AdminAuditView.vue'
import AdminFeaturesView from '../views/AdminFeaturesView.vue'
import AdminSpendLimitsView from '../views/AdminSpendLimitsView.vue'
import AdminUsersView from '../views/AdminUsersView.vue'
import DashboardView from '../views/DashboardView.vue'
import CheckEditorView from '../views/CheckEditorView.vue'
import FeedbackInboxView from '../views/FeedbackInboxView.vue'
import LibraryPipelineWizard from '../views/LibraryPipelineWizard.vue'
import LibraryView from '../views/LibraryView.vue'
import LoginView from '../views/LoginView.vue'
import MyProfileView from '../views/MyProfileView.vue'
import PipelineEditorView from '../views/PipelineEditorView.vue'
import RunDetailView from '../views/RunDetailView.vue'
import SchemaInferenceView from '../views/SchemaInferenceView.vue'
import SettingsObservabilityView from '../views/SettingsObservabilityView.vue'
import SettingsRateLimitsView from '../views/SettingsRateLimitsView.vue'
import SettingsRuntimeConfigView from '../views/SettingsRuntimeConfigView.vue'
import SettingsSsoView from '../views/SettingsSsoView.vue'
import SettingsTeamsView from '../views/SettingsTeamsView.vue'
import SettingsTriggerEventLogView from '../views/SettingsTriggerEventLogView.vue'
import VariantCompareView from '../views/VariantCompareView.vue'

const viewModules: Record<string, Component> = {
  AdminAuditView,
  AdminFeaturesView,
  AdminSpendLimitsView,
  AdminUsersView,
  DashboardView,
  CheckEditorView,
  FeedbackInboxView,
  LibraryPipelineWizard,
  LibraryView,
  LoginView,
  MyProfileView,
  PipelineEditorView,
  RunDetailView,
  SchemaInferenceView,
  SettingsObservabilityView,
  SettingsRateLimitsView,
  SettingsRuntimeConfigView,
  SettingsSsoView,
  SettingsTeamsView,
  SettingsTriggerEventLogView,
  VariantCompareView,
}

function globalStubs() {
  return {
    stubs: {
      RouterLink: true,
      VueFlow: { template: '<div><slot /></div>' },
      Background: true,
      Controls: true,
      FeatureGate: { template: '<div><slot /></div>' },
      LockIcon: true,
      Card: { template: '<div><slot /></div>' },
      CardHeader: { template: '<div><slot /></div>' },
      CardTitle: { template: '<div><slot /></div>' },
      CardDescription: { template: '<div><slot /></div>' },
      CardContent: { template: '<div><slot /></div>' },
      Input: { template: '<input v-bind="$attrs" />' },
      Button: { template: '<button type="button"><slot /></button>' },
      OwnershipPicker: true,
      SsoProviderForm: true,
      EmptyState: { template: '<div><slot /></div>' },
    },
  }
}

describe('agent-theme-audit', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  // FAR-2756: no view opts into a per-view theme - every page inherits the
  // app's single `.light` / `:root` palette - so this spec audits rendering and
  // testid coverage only.
  for (const [name, component] of Object.entries(viewModules)) {
    describe(name, () => {
      it('renders without crashing', async () => {
        const wrapper = mount(component, { global: globalStubs() })
        await nextTick()
        expect(wrapper.exists()).toBe(true)
      })

      it('has data-testid on interactive elements', async () => {
        const wrapper = mount(component, { global: globalStubs() })
        await nextTick()
        const interactives = wrapper.findAll(
          'button, a, input, select, textarea, [data-testid]',
        )
        for (const el of interactives) {
          if (el.isVisible()) {
            const tag = el.element.tagName.toLowerCase()
            if (tag === 'button' || tag === 'a' || tag === 'input' || tag === 'select' || tag === 'textarea') {
              expect(el.attributes('data-testid'), `${name}: ${tag} is missing data-testid`).toBeTruthy()
            }
          }
        }
      })
    })
  }
})
