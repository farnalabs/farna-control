import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'

const { apiGetMock } = vi.hoisted(() => ({ apiGetMock: vi.fn() }))

vi.mock('../../lib/api/client', () => ({
  api: { GET: apiGetMock },
}))

import WorkspaceFolderSelector from '../../components/runners/WorkspaceFolderSelector.vue'

const DEFAULT_FOLDER = {
  id: '11111111-1111-1111-1111-111111111111',
  name: 'Default run directory',
  read_only: false,
  is_default: true,
  exists_on_disk: true,
}

const READ_ONLY_FOLDER = {
  id: '22222222-2222-2222-2222-222222222222',
  name: 'Reference code',
  read_only: true,
  is_default: false,
  exists_on_disk: true,
}

const MISSING_FOLDER = {
  id: '33333333-3333-3333-3333-333333333333',
  name: 'Missing folder',
  read_only: false,
  is_default: false,
  exists_on_disk: false,
}

function capability(overrides: Record<string, unknown> = {}) {
  return {
    allowlist_enforced: true,
    local_runner_available: true,
    local_runner_state: 'available',
    default_workspace_exists: true,
    local_supports_read_only: false,
    docker_supports_read_only: true,
    docker_engine_configured: true,
    workspace_selection_field: 'config_json.workspace_folder_id',
    folders: [DEFAULT_FOLDER, READ_ONLY_FOLDER],
    ...overrides,
  }
}

function mountSelector(props: Record<string, unknown> = {}) {
  return mount(WorkspaceFolderSelector, {
    props: {
      modelValue: null,
      providerType: 'local',
      capability: capability(),
      loading: false,
      loaded: true,
      error: null,
      ...props,
    },
  })
}

describe('WorkspaceFolderSelector', () => {
  beforeEach(() => {
    apiGetMock.mockReset()
  })

  it('renders a loading state with a live region instead of options', () => {
    const wrapper = mountSelector({ loading: true, loaded: false })
    const loading = wrapper.find('[data-testid="workspace-folder-loading"]')
    expect(loading.exists()).toBe(true)
    expect(loading.attributes('aria-live')).toBe('polite')
    expect(wrapper.find('[data-testid="workspace-folder-options"]').exists()).toBe(false)
  })

  it('renders an actionable error state and emits retry', async () => {
    const wrapper = mountSelector({ loaded: false, error: 'Forbidden' })
    const error = wrapper.find('[data-testid="workspace-folder-load-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('Forbidden')
    await wrapper.find('[data-testid="workspace-folder-retry"]').trigger('click')
    expect(wrapper.emitted('retry')).toHaveLength(1)
  })

  it('falls back to the localized load-failed copy when the error message is empty', () => {
    const wrapper = mountSelector({ loaded: false, error: '' })
    const error = wrapper.find('[data-testid="workspace-folder-load-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('Could not load run directories.')
  })

  it('shows an empty-list state while still allowing the no-folder choice', () => {
    const wrapper = mountSelector({ capability: capability({ folders: [] }) })
    expect(wrapper.find('[data-testid="workspace-folder-empty"]').exists()).toBe(true)
    const radios = wrapper.findAll('input[type="radio"]')
    expect(radios).toHaveLength(1)
    expect(radios[0].attributes('value')).toBe('')
  })

  it('treats a missing capability payload as an empty folder list', () => {
    const withoutCapability = mountSelector({ capability: null })
    expect(withoutCapability.find('[data-testid="workspace-folder-empty"]').exists()).toBe(true)

    const missingFolders = mountSelector({
      capability: capability({ folders: undefined }),
    })
    expect(missingFolders.find('[data-testid="workspace-folder-empty"]').exists()).toBe(true)
  })

  it('labels default and read-only folders and shows the selected summary', () => {
    const wrapper = mountSelector({ providerType: 'runner_docker', modelValue: DEFAULT_FOLDER.id })
    const text = wrapper.text()
    expect(text).toContain('Default run directory')
    expect(text).toContain('Default')
    expect(text).toContain('Read-only')
    const summary = wrapper.find('[data-testid="workspace-folder-selected"]')
    expect(summary.exists()).toBe(true)
    expect(summary.text()).toContain('Default run directory')
    expect(summary.text()).toContain('Default')
    expect(summary.text()).toContain('Read-write')
  })

  it('emits the selected folder id and null for the provider-default option', async () => {
    const wrapper = mountSelector()
    const folderInput = wrapper.find(`input[type="radio"][value="${DEFAULT_FOLDER.id}"]`)
    await folderInput.trigger('change')
    expect(wrapper.emitted('update:modelValue')?.[0]).toEqual([DEFAULT_FOLDER.id])

    const noneInput = wrapper.find('input[type="radio"][value=""]')
    await noneInput.trigger('change')
    expect(wrapper.emitted('update:modelValue')?.[1]).toEqual([null])
  })

  it('disables read-only folders for the local runner and explains why', () => {
    const wrapper = mountSelector({ providerType: 'local' })
    const readOnlyInput = wrapper.find(`input[type="radio"][value="${READ_ONLY_FOLDER.id}"]`)
    expect(readOnlyInput.attributes('disabled')).toBeDefined()
    expect(wrapper.find('[data-testid="workspace-folder-readonly-note"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Read-only folders are not supported')
  })

  it('allows a read-only folder on the Docker runner when its capability supports it', () => {
    const wrapper = mountSelector({ providerType: 'runner_docker', modelValue: READ_ONLY_FOLDER.id })
    const readOnlyInput = wrapper.find(`input[type="radio"][value="${READ_ONLY_FOLDER.id}"]`)
    expect(readOnlyInput.attributes('disabled')).toBeUndefined()
    expect(wrapper.find('[data-testid="workspace-folder-readonly-warning"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="workspace-folder-selected"]').text()).toContain('Read-only')
  })

  it('blocks a read-only folder on a Docker runner whose capability disables it', () => {
    const wrapper = mountSelector({
      providerType: 'runner_docker',
      capability: capability({ docker_supports_read_only: false }),
      modelValue: READ_ONLY_FOLDER.id,
    })
    expect(wrapper.find('[data-testid="workspace-folder-readonly-warning"]').text()).toContain('Bundled Runner (Docker)')
    const readOnlyInput = wrapper.find(`input[type="radio"][value="${READ_ONLY_FOLDER.id}"]`)
    expect(readOnlyInput.attributes('disabled')).toBeDefined()
  })

  it('shows and blocks a saved read-only folder that the local runner cannot enforce', () => {
    const wrapper = mountSelector({ providerType: 'local', modelValue: READ_ONLY_FOLDER.id })
    expect(wrapper.find('[data-testid="workspace-folder-readonly-warning"]').exists()).toBe(true)
    const readOnlyInput = wrapper.find(`input[type="radio"][value="${READ_ONLY_FOLDER.id}"]`)
    expect(readOnlyInput.attributes('disabled')).toBeDefined()
  })

  it('shows a stale saved folder no longer in the allowlist', () => {
    const staleId = '99999999-9999-9999-9999-999999999999'
    const wrapper = mountSelector({ modelValue: staleId })
    expect(wrapper.find('[data-testid="workspace-folder-stale-warning"]').exists()).toBe(true)
    const staleInput = wrapper.find(`input[type="radio"][value="${staleId}"]`)
    expect(staleInput.exists()).toBe(true)
    expect(staleInput.attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain(staleId)
  })

  it('shows and disables a folder missing on disk', () => {
    const wrapper = mountSelector({
      capability: capability({ folders: [DEFAULT_FOLDER, MISSING_FOLDER] }),
      modelValue: MISSING_FOLDER.id,
    })
    expect(wrapper.find('[data-testid="workspace-folder-missing-warning"]').exists()).toBe(true)
    const missingInput = wrapper.find(`input[type="radio"][value="${MISSING_FOLDER.id}"]`)
    expect(missingInput.attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('Missing on disk')
  })

  it('warns when a saved selection cannot be verified because loading failed', () => {
    const wrapper = mountSelector({
      loaded: false,
      error: 'Forbidden',
      modelValue: DEFAULT_FOLDER.id,
    })
    expect(wrapper.find('[data-testid="workspace-folder-unverified-warning"]').exists()).toBe(true)
  })

  it('can omit the no-folder option for a surface that requires a folder', () => {
    const wrapper = mountSelector({ allowNone: false })
    const radios = wrapper.findAll('input[type="radio"]')
    expect(radios.some(radio => radio.attributes('value') === '')).toBe(false)
    expect(wrapper.find(`input[type="radio"][value="${DEFAULT_FOLDER.id}"]`).exists()).toBe(true)
  })

  it('honours label, help and empty-description overrides', () => {
    const wrapper = mountSelector({
      capability: capability({ folders: [] }),
      allowNone: false,
      label: 'Custom label',
      help: 'Custom help',
      emptyDescription: 'Custom empty copy',
    })
    expect(wrapper.find('legend').text()).toBe('Custom label')
    expect(wrapper.text()).toContain('Custom help')
    expect(wrapper.find('[data-testid="workspace-folder-empty"]').text()).toContain('Custom empty copy')
  })
})
