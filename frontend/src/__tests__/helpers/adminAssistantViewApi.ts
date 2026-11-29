/**
 * Dependency-free module doubles for the AdminAssistantView specs.
 *
 * A spec's `vi.mock` factory is hoisted above its imports, so it may only reach
 * code that is safe to load before the view: this module imports nothing but
 * `vitest`. The fixtures and mount host live in ./adminAssistantViewHarness.
 */
import { vi } from 'vitest'

export const mockAssistantConfig = {
  access_list: { user_ids: [], team_ids: [], org_roles: ['admin'] },
  default_provider: 'anthropic',
  default_model: '',
  default_context_window: 200000,
  allowed_providers: ['anthropic'],
  allowed_models: [],
  system_prompt: '',
  additional_guidance: '',
}

export const mockAvailableProviders = {
  native: [
    { id: 'anthropic', label: 'Anthropic' },
    { id: 'openai', label: 'OpenAI' },
  ],
  customTypes: [],
}

export const mockAvailableProvidersWithCustom = {
  native: mockAvailableProviders.native,
  customTypes: [{ id: 'custom-1', label: 'Custom Provider' }],
}

export interface AvailableProviders {
  native: Array<{ id: string; label: string }>
  customTypes: Array<{ id: string; label: string }>
}

/**
 * `vi.mock('../lib/api/client', async () => (await import('./helpers/adminAssistantViewApi')).adminAssistantApiMock())`.
 *
 * The default context-source modes are all `always_on` so the mount-time
 * hydration assertions of the main spec see a fully-configured panel.
 */
export function adminAssistantApiMock(
  availableProviders: AvailableProviders = mockAvailableProviders,
) {
  return {
    api: {
      GET: vi.fn().mockImplementation((path: string) => {
        if (path === '/api/v1/admin/assistant/config') {
          return Promise.resolve({ data: mockAssistantConfig, error: undefined })
        }
        if (path === '/api/v1/admin/assistant/available-providers') {
          return Promise.resolve({ data: availableProviders, error: undefined })
        }
        if (path === '/api/v1/admin/assistant/context-sources') {
          return Promise.resolve({ data: { product_primer: 'always_on', page_context: 'always_on', user_profile: 'always_on' }, error: undefined })
        }
        if (path === '/api/v1/admin/assistant/skills') {
          return Promise.resolve({ data: [], error: undefined })
        }
        if (path === '/api/v1/model-backends') {
          return Promise.resolve({ data: { items: [] }, error: undefined })
        }
        if (path.includes('/api/v1/admin/users') || path.includes('/api/v1/admin/teams')) {
          return Promise.resolve({ data: { items: [] }, error: undefined })
        }
        return Promise.resolve({ data: null, error: undefined })
      }),
      PUT: vi.fn().mockResolvedValue({ data: null, error: undefined }),
      POST: vi.fn().mockResolvedValue({ data: null, error: undefined }),
      DELETE: vi.fn().mockResolvedValue({ data: null, error: undefined }),
      PATCH: vi.fn().mockResolvedValue({ data: null, error: undefined }),
    },
  }
}

/** The branch spec's default: a custom provider type so its table renders. */
export function adminAssistantApiMockWithCustom() {
  return adminAssistantApiMock(mockAvailableProvidersWithCustom)
}
