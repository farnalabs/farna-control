import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'

const getMock = vi.hoisted(() => vi.fn())

vi.mock('@/lib/api/client', () => ({
  api: { GET: (...args: unknown[]) => getMock(...args) },
}))

import SourceLocalWorkspace from '../../components/onboarding/SourceLocalWorkspace.vue'

function folder(over: Record<string, unknown> = {}) {
  return {
    id: '11111111-1111-1111-1111-111111111111',
    name: 'App code',
    read_only: false,
    is_default: true,
    exists_on_disk: true,
    ...over,
  }
}

function capability(folders: Array<Record<string, unknown>>) {
  return {
    allowlist_enforced: true,
    local_runner_available: true,
    local_runner_state: 'available',
    default_workspace_exists: true,
    local_supports_read_only: false,
    docker_supports_read_only: true,
    docker_engine_configured: true,
    workspace_selection_field: 'config_json.workspace_folder_id',
    folders,
  }
}

async function settle() {
  await nextTick()
  await flushPromises()
  await nextTick()
  await flushPromises()
  await nextTick()
}

function mountWorkspace(props: Record<string, unknown> = {}) {
  return mount(SourceLocalWorkspace, { props })
}

beforeEach(() => {
  getMock.mockReset()
})

describe('SourceLocalWorkspace', () => {
  it('loads the shared capability endpoint and emits the selected folder id, flags and name', async () => {
    getMock.mockResolvedValue({ data: capability([folder()]), error: undefined })
    const wrapper = mountWorkspace({ initialSelection: { kind: 'local', workspaceFolderId: '11111111-1111-1111-1111-111111111111', readOnly: false, folderName: 'App code' } })
    await settle()

    expect(getMock).toHaveBeenCalledWith('/api/v1/runners/workspaces/capability')
    expect(wrapper.find('[data-testid="first-run-wizard-source-local-meaning"]').text()).toContain('host machine')
    expect(wrapper.find('[data-testid="workspace-folder-selected"]').text()).toContain('App code')
    expect(wrapper.find('[data-testid="workspace-folder-selected"]').text()).toContain('Default')
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { kind: 'local', workspaceFolderId: '11111111-1111-1111-1111-111111111111', readOnly: false, folderName: 'App code' },
    ])
    expect(wrapper.text()).not.toContain('/home/')
  })

  it('offers no no-folder option and asks for a folder when nothing is selected', async () => {
    getMock.mockResolvedValue({ data: capability([folder()]), error: undefined })
    const wrapper = mountWorkspace()
    await settle()

    expect(wrapper.find('[data-testid="workspace-folder-option-none"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-source-local-required"]').exists()).toBe(true)
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([null])
  })

  it('blocks a read-only folder when the local provider cannot enforce read-only', async () => {
    const readOnlyFolder = folder({ id: '22222222-2222-2222-2222-222222222222', name: 'Reference', read_only: true, is_default: false })
    getMock.mockResolvedValue({ data: capability([readOnlyFolder]), error: undefined })
    const wrapper = mountWorkspace({ initialSelection: { kind: 'local', workspaceFolderId: readOnlyFolder.id, readOnly: true, folderName: 'Reference' } })
    await settle()

    expect(wrapper.find('[data-testid="workspace-folder-readonly-warning"]').exists()).toBe(true)
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([null])
  })

  it('surfaces a stale removed folder without emitting a selection', async () => {
    getMock.mockResolvedValue({ data: capability([folder()]), error: undefined })
    const wrapper = mountWorkspace({ initialSelection: { kind: 'local', workspaceFolderId: '33333333-3333-3333-3333-333333333333', readOnly: false, folderName: 'Removed' } })
    await settle()

    expect(wrapper.find('[data-testid="workspace-folder-stale-warning"]').exists()).toBe(true)
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([null])
  })

  it('surfaces a missing-on-disk folder without emitting a selection', async () => {
    const missing = folder({ id: '44444444-4444-4444-4444-444444444444', name: 'Missing', exists_on_disk: false, is_default: false })
    getMock.mockResolvedValue({ data: capability([missing]), error: undefined })
    const wrapper = mountWorkspace({ initialSelection: { kind: 'local', workspaceFolderId: missing.id, readOnly: false, folderName: 'Missing' } })
    await settle()

    expect(wrapper.find('[data-testid="workspace-folder-missing-warning"]').exists()).toBe(true)
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([null])
  })

  it('shows an actionable load error with retry when the capability read fails', async () => {
    getMock.mockRejectedValueOnce(new Error('network down'))
    getMock.mockResolvedValueOnce({ data: capability([folder()]), error: undefined })
    const wrapper = mountWorkspace({ initialSelection: { kind: 'local', workspaceFolderId: '11111111-1111-1111-1111-111111111111', readOnly: false, folderName: null } })
    await settle()

    expect(wrapper.find('[data-testid="workspace-folder-load-error"]').exists()).toBe(true)
    expect(wrapper.emitted('restore-settled')).toBeUndefined()
    await wrapper.find('[data-testid="workspace-folder-retry"]').trigger('click')
    await settle()

    expect(getMock).toHaveBeenCalledTimes(2)
    expect(wrapper.emitted('restore-settled')).toHaveLength(1)
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { kind: 'local', workspaceFolderId: '11111111-1111-1111-1111-111111111111', readOnly: false, folderName: 'App code' },
    ])
  })

  it('does not emit restore-settled when a retry fails and the capability is still unavailable', async () => {
    getMock.mockRejectedValue(new Error('network down'))
    const wrapper = mountWorkspace({
      initialSelection: {
        kind: 'local',
        workspaceFolderId: '11111111-1111-1111-1111-111111111111',
        readOnly: false,
        folderName: 'App code',
      },
    })
    await settle()

    expect(wrapper.find('[data-testid="workspace-folder-load-error"]').exists()).toBe(true)
    expect(wrapper.emitted('restore-settled')).toBeUndefined()

    await wrapper.find('[data-testid="workspace-folder-retry"]').trigger('click')
    await settle()

    expect(wrapper.emitted('restore-settled')).toBeUndefined()
  })

  it('renders the empty allowlist description pointing at the admin folder page', async () => {
    getMock.mockResolvedValue({ data: capability([]), error: undefined })
    const wrapper = mountWorkspace()
    await settle()

    expect(wrapper.find('[data-testid="workspace-folder-empty"]').text()).toContain('Run directories')
    expect(wrapper.find('[data-testid="workspace-folder-empty"]').text()).not.toContain('provider default run directory')
  })

  it('emits a selection when the user picks an existing folder', async () => {
    getMock.mockResolvedValue({ data: capability([folder()]), error: undefined })
    const wrapper = mountWorkspace()
    await settle()

    const radio = wrapper.find('[data-testid="workspace-folder-option"]')
    await radio.setValue(true)
    await settle()

    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { kind: 'local', workspaceFolderId: '11111111-1111-1111-1111-111111111111', readOnly: false, folderName: 'App code' },
    ])
  })

  it('emits restore-settled after the capability load concludes so a pending restore can resolve', async () => {
    getMock.mockResolvedValue({ data: capability([folder()]), error: undefined })
    const wrapper = mountWorkspace({
      initialSelection: {
        kind: 'local',
        workspaceFolderId: '11111111-1111-1111-1111-111111111111',
        readOnly: false,
        folderName: 'App code',
      },
    })
    await settle()

    expect(wrapper.emitted('restore-settled')).toHaveLength(1)
    expect(wrapper.emitted('update:value')?.at(-1)).toEqual([
      { kind: 'local', workspaceFolderId: '11111111-1111-1111-1111-111111111111', readOnly: false, folderName: 'App code' },
    ])
  })
})
