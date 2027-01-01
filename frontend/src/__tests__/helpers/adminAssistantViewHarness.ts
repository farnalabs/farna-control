/**
 * Shared fixtures and mount host for the AdminAssistantView specs.
 *
 * `AdminAssistantView.spec.ts` and `AdminAssistantView-branches.spec.ts` each
 * carried their own copy of the same assistant-config / provider fixtures and
 * the same `mountAssistant` host. The module doubles live in
 * ./adminAssistantViewApi (they must be loadable from a hoisted `vi.mock`
 * factory, so they import nothing but `vitest`); the fixtures and the host are
 * here.
 *
 * `availableProviders` is an explicit option rather than a single default
 * because the branch spec needs a custom provider type to exercise the
 * custom-backend table, while the main spec pins the empty-customTypes state.
 */
import { vi } from 'vitest'
import { mount, flushPromises, type VueWrapper } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { nextTick } from 'vue'

import AdminAssistantView from '../../views/AdminAssistantView.vue'
import {
  mockAssistantConfig,
  mockAvailableProviders,
  type AvailableProviders,
} from './adminAssistantViewApi'

export { AdminAssistantView }
export {
  mockAssistantConfig,
  mockAvailableProviders,
  mockAvailableProvidersWithCustom,
} from './adminAssistantViewApi'

export function skill(overrides: Record<string, unknown> = {}) {
  return {
    id: 'skill-1',
    name: 'Deploy Helper',
    description: 'Helps with deploys',
    triggers: ['deploy', 'release'],
    active: true,
    ...overrides,
  }
}

export interface MountAssistantOverrides {
  skills?: Array<Record<string, unknown>>
  backends?: Array<Record<string, unknown>>
  contextSources?: Record<string, string>
  configOverrides?: Record<string, unknown>
  availableProviders?: AvailableProviders
}

/** Mount on a fresh Pinia with the current GET stub, then settle the queries. */
export async function mountAssistantRaw(): Promise<VueWrapper> {
  setActivePinia(createPinia())
  const wrapper = mount(AdminAssistantView)
  await flushPromises()
  await nextTick()
  return wrapper
}

/** Re-stub GET for one case, then mount the view through {@link mountAssistantRaw}. */
export async function mountAssistant(overrides: MountAssistantOverrides = {}): Promise<VueWrapper> {
  const { api } = await import('../../lib/api/client')
  const availableProviders = overrides.availableProviders ?? mockAvailableProviders
  vi.mocked(api.GET).mockImplementation(((path: string) => {
    if (path === '/api/v1/admin/assistant/config') {
      return Promise.resolve({ data: { ...mockAssistantConfig, ...overrides.configOverrides }, error: undefined })
    }
    if (path === '/api/v1/admin/assistant/available-providers') {
      return Promise.resolve({ data: availableProviders, error: undefined })
    }
    if (path === '/api/v1/admin/assistant/context-sources') {
      return Promise.resolve({ data: overrides.contextSources ?? {}, error: undefined })
    }
    if (path === '/api/v1/admin/assistant/skills') {
      return Promise.resolve({ data: overrides.skills ?? [], error: undefined })
    }
    if (path === '/api/v1/model-backends') {
      return Promise.resolve({ data: { items: overrides.backends ?? [] }, error: undefined })
    }
    if (path.includes('/api/v1/admin/users') || path.includes('/api/v1/admin/teams')) {
      return Promise.resolve({ data: { items: [] }, error: undefined })
    }
    return Promise.resolve({ data: null, error: undefined })
  }) as never)

  return mountAssistantRaw()
}

export function section(wrapper: ReturnType<typeof mount>, title: string) {
  // DataCard renders its title in an <h2> inside a .card wrapper
  const cards = wrapper.findAll('.card')
  return cards.find((c) => c.find('h2').text().includes(title))
}
