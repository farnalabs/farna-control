import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'

const { api } = vi.hoisted(() => ({
  api: {
    GET: vi.fn(),
    POST: vi.fn(),
    DELETE: vi.fn(),
  },
}))

vi.mock('../../lib/api/client', async (importOriginal) => {
  const actual = (await importOriginal()) as Record<string, unknown>
  return { ...actual, api }
})

import WorkspaceFoldersPanel from '../../components/runners/WorkspaceFoldersPanel.vue'

const FOLDER = {
  id: '11111111-1111-1111-1111-111111111111',
  name: 'Default run directory',
  path: '/home/dev/.farna-control/workspace',
  read_only: false,
  is_default: true,
  created_at: '2026-01-01T00:00:00+00:00',
}

const ADDED = {
  id: '22222222-2222-2222-2222-222222222222',
  name: 'Project',
  path: '/srv/projects/project',
  read_only: true,
  is_default: false,
  created_at: '2026-01-02T00:00:00+00:00',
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
    ...overrides,
  }
}

function payload(folders = [FOLDER], capabilityOverrides: Record<string, unknown> = {}) {
  return {
    data: {
      folders,
      capability: capability(capabilityOverrides),
    },
    error: null,
  }
}

function problem(detail: string) {
  return {
    type: 'urn:problem:farna:bad_request',
    title: 'Bad Request',
    status: 422,
    detail,
  }
}

describe('WorkspaceFoldersPanel', () => {
  beforeEach(() => {
    api.GET.mockReset()
    api.POST.mockReset()
    api.DELETE.mockReset()
    api.GET.mockResolvedValue(payload())
  })

  it('loads and renders allowlisted folders and a localized capability summary without host paths', async () => {
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    expect(api.GET).toHaveBeenCalledWith('/api/v1/runners/workspaces')
    const summary = wrapper.find('[data-testid="runner-workspace-capability"]')
    expect(summary.text()).toContain('ready')
    expect(summary.text()).toContain('Default run directory (allowlisted)')
    expect(summary.text()).not.toContain('/home/dev/.farna-control/workspace')
    expect(wrapper.findAll('[data-testid="runner-workspace-row"]')).toHaveLength(1)
    expect(wrapper.find('[data-testid="runner-workspace-path"]').text()).toBe(FOLDER.path)
    expect(wrapper.find('[data-testid="runner-workspace-default-badge"]').exists()).toBe(true)
    const removeButton = wrapper.find('[data-testid="runner-workspace-remove"]')
    expect(removeButton.attributes('aria-label')).toContain(FOLDER.path)
  })

  it('maps local runner states and a removed or missing default to human copy', async () => {
    api.GET.mockResolvedValueOnce(payload([], { local_runner_available: false, local_runner_state: 'executor_missing' }))
    const first = mount(WorkspaceFoldersPanel)
    await flushPromises()
    const summary = first.find('[data-testid="runner-workspace-capability"]').text()
    expect(summary).toContain('MXC executor not found')
    expect(summary).toContain('the default folder is not in the allowlist')
    expect(summary).not.toContain('executor_missing')

    api.GET.mockResolvedValueOnce(
      payload([], {
        local_runner_available: false,
        local_runner_state: 'executor_unusable',
        default_workspace_exists: false,
      }),
    )
    const second = mount(WorkspaceFoldersPanel)
    await flushPromises()
    const secondSummary = second.find('[data-testid="runner-workspace-capability"]').text()
    expect(secondSummary).toContain('MXC executor unusable')
    expect(secondSummary).toContain('the default folder is missing on disk')
  })

  it('marks an allowlisted default folder that is missing on disk', async () => {
    api.GET.mockResolvedValueOnce(payload([FOLDER], { default_workspace_exists: false }))
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    expect(wrapper.find('[data-testid="runner-workspace-capability"]').text()).toContain(
      'Default run directory (allowlisted, missing on disk)',
    )
  })

  it('shows a neutral hint and keeps read-only disabled until capability loads', async () => {
    let resolveGet: ((value: unknown) => void) | undefined
    api.GET.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveGet = resolve
      }),
    )
    const wrapper = mount(WorkspaceFoldersPanel)
    await nextTick()

    expect(wrapper.find('[data-testid="runner-workspace-capability"]').exists()).toBe(false)
    const checkbox = wrapper.find('[data-testid="runner-workspace-readonly-input"]')
    expect((checkbox.element as HTMLInputElement).disabled).toBe(true)
    const hint = wrapper.find('[data-testid="runner-workspace-readonly-hint"]')
    expect(hint.text()).toContain('Checking whether read-only folders are supported')
    expect(hint.text()).not.toContain('not configured on this deployment')

    resolveGet?.(payload())
    await flushPromises()
    expect(wrapper.find('[data-testid="runner-workspace-readonly-hint"]').exists()).toBe(false)
    expect((wrapper.find('[data-testid="runner-workspace-readonly-input"]').element as HTMLInputElement).disabled).toBe(false)
  })

  it('branches the read-only hint on Docker support and local support', async () => {
    api.GET.mockResolvedValueOnce(
      payload([FOLDER], { docker_engine_configured: true, docker_supports_read_only: false, local_supports_read_only: false }),
    )
    const unsupported = mount(WorkspaceFoldersPanel)
    await flushPromises()
    expect(unsupported.find('[data-testid="runner-workspace-readonly-hint"]').text()).toContain(
      'not supported by this deployment',
    )

    api.GET.mockResolvedValueOnce(
      payload([FOLDER], { docker_engine_configured: false, docker_supports_read_only: false, local_supports_read_only: true }),
    )
    const localSupported = mount(WorkspaceFoldersPanel)
    await flushPromises()
    expect((localSupported.find('[data-testid="runner-workspace-readonly-input"]').element as HTMLInputElement).disabled).toBe(false)
    expect(localSupported.find('[data-testid="runner-workspace-readonly-hint"]').exists()).toBe(false)
  })

  it('links the disabled read-only control to its hint with aria-describedby', async () => {
    api.GET.mockResolvedValueOnce(
      payload([FOLDER], { docker_engine_configured: false, docker_supports_read_only: false }),
    )
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    const checkbox = wrapper.find('[data-testid="runner-workspace-readonly-input"]')
    expect(checkbox.attributes('aria-describedby')).toBe('runner-workspace-readonly-hint')
    expect(wrapper.find('#runner-workspace-readonly-hint').exists()).toBe(true)
  })

  it('disables the read-only option with an explanation when no Docker engine is configured', async () => {
    api.GET.mockResolvedValueOnce(
      payload([FOLDER], { docker_engine_configured: false, docker_supports_read_only: false }),
    )
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    const checkbox = wrapper.find('[data-testid="runner-workspace-readonly-input"]')
    expect((checkbox.element as HTMLInputElement).disabled).toBe(true)
    expect(wrapper.find('[data-testid="runner-workspace-readonly-hint"]').text()).toContain('Docker runner only')
    expect(wrapper.find('[data-testid="runner-workspace-capability"]').text()).toContain('not configured on this deployment')
  })

  it('adds a folder and shows a polite status message', async () => {
    api.POST.mockResolvedValue({ data: ADDED, error: null })
    api.GET.mockResolvedValueOnce(payload()).mockResolvedValueOnce(payload([FOLDER, ADDED]))
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    await wrapper.find('[data-testid="runner-workspace-path-input"]').setValue('/srv/projects/project')
    await wrapper.find('[data-testid="runner-workspace-name-input"]').setValue('Project')
    await wrapper.find('[data-testid="runner-workspace-readonly-input"]').setValue(true)
    await wrapper.find('[data-testid="runner-workspace-add"]').trigger('click')
    await flushPromises()

    expect(api.POST).toHaveBeenCalledWith('/api/v1/runners/workspaces', {
      body: { path: '/srv/projects/project', name: 'Project', read_only: true },
    })
    expect(wrapper.find('[data-testid="runner-workspace-status"]').attributes('aria-live')).toBe('polite')
    expect(wrapper.findAll('[data-testid="runner-workspace-row"]')).toHaveLength(2)
  })

  it('surfaces a rejected path as an assertive alert without clearing the input', async () => {
    api.POST.mockResolvedValue({ data: undefined, error: problem('workspace_path_root_forbidden: Refusing to allow the filesystem root') })
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    await wrapper.find('[data-testid="runner-workspace-path-input"]').setValue('/')
    await wrapper.find('[data-testid="runner-workspace-add"]').trigger('click')
    await flushPromises()

    const error = wrapper.find('[data-testid="runner-workspace-error"]')
    expect(error.attributes('role')).toBe('alert')
    expect(error.attributes('aria-live')).toBe('assertive')
    expect(error.text()).toContain('workspace_path_root_forbidden')
    expect((wrapper.find('[data-testid="runner-workspace-path-input"]').element as HTMLInputElement).value).toBe('/')
  })

  it('confirms a removal inline, mentions files are kept, and cancels cleanly', async () => {
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    await wrapper.find('[data-testid="runner-workspace-remove"]').trigger('click')
    expect(api.DELETE).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('The folder and its files are not deleted.')
    expect(wrapper.find('[data-testid="runner-workspace-remove-confirm"]').exists()).toBe(true)

    await wrapper.find('[data-testid="runner-workspace-remove-cancel"]').trigger('click')
    expect(wrapper.find('[data-testid="runner-workspace-remove-confirm"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="runner-workspace-remove"]').exists()).toBe(true)
    expect(api.DELETE).not.toHaveBeenCalled()
  })

  it('moves focus to the confirm button, back to Remove on cancel, and to a sensible target after removal', async () => {
    api.DELETE.mockResolvedValue({ data: FOLDER, error: null })
    api.GET.mockResolvedValueOnce(payload()).mockResolvedValueOnce(payload([]))
    const wrapper = mount(WorkspaceFoldersPanel, { attachTo: document.body })
    await flushPromises()
    try {
      const removeButton = wrapper.find('[data-testid="runner-workspace-remove"]')
      await removeButton.trigger('click')
      await nextTick()
      const confirmButton = wrapper.find('[data-testid="runner-workspace-remove-confirm"]')
      expect(document.activeElement).toBe(confirmButton.element)

      await wrapper.find('[data-testid="runner-workspace-remove-cancel"]').trigger('click')
      await nextTick()
      expect(document.activeElement).toBe(wrapper.find('[data-testid="runner-workspace-remove"]').element)

      await wrapper.find('[data-testid="runner-workspace-remove"]').trigger('click')
      await nextTick()
      await wrapper.find('[data-testid="runner-workspace-remove-confirm"]').trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="runner-workspace-empty"]').exists()).toBe(true)
      expect(document.activeElement).toBe(wrapper.find('[data-testid="runner-workspace-path-input"]').element)
    } finally {
      wrapper.unmount()
    }
  })

  it('focuses the next remaining Remove button after a removal', async () => {
    api.DELETE.mockResolvedValue({ data: FOLDER, error: null })
    api.GET.mockResolvedValueOnce(payload()).mockResolvedValueOnce(payload([ADDED]))
    const wrapper = mount(WorkspaceFoldersPanel, { attachTo: document.body })
    await flushPromises()
    try {
      await wrapper.find('[data-testid="runner-workspace-remove"]').trigger('click')
      await nextTick()
      await wrapper.find('[data-testid="runner-workspace-remove-confirm"]').trigger('click')
      await flushPromises()
      expect(document.activeElement).toBe(wrapper.find('[data-testid="runner-workspace-remove"]').element)
    } finally {
      wrapper.unmount()
    }
  })

  it('removes a confirmed folder through the API and announces the outcome', async () => {
    api.DELETE.mockResolvedValue({ data: FOLDER, error: null })
    api.GET.mockResolvedValueOnce(payload()).mockResolvedValueOnce(payload([]))
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    await wrapper.find('[data-testid="runner-workspace-remove"]').trigger('click')
    await wrapper.find('[data-testid="runner-workspace-remove-confirm"]').trigger('click')
    await flushPromises()

    expect(api.DELETE).toHaveBeenCalledWith('/api/v1/runners/workspaces/{folder_id}', {
      params: { path: { folder_id: FOLDER.id } },
    })
    expect(wrapper.find('[data-testid="runner-workspace-status"]').text()).toContain(FOLDER.path)
    expect(wrapper.find('[data-testid="runner-workspace-empty"]').exists()).toBe(true)
  })

  it('validates an empty path client-side with an alert', async () => {
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    await wrapper.find('[data-testid="runner-workspace-add"]').trigger('click')
    await flushPromises()

    expect(api.POST).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="runner-workspace-error"]').attributes('role')).toBe('alert')
  })

  it('shows a polite loading state while folders load', async () => {
    let resolveGet: ((value: unknown) => void) | undefined
    api.GET.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveGet = resolve
      }),
    )
    const wrapper = mount(WorkspaceFoldersPanel)
    await nextTick()

    const loading = wrapper.find('[data-testid="runner-workspace-loading"]')
    expect(loading.exists()).toBe(true)
    expect(loading.attributes('aria-live')).toBe('polite')
    expect(loading.text()).toContain('Loading run directories')

    resolveGet?.(payload())
    await flushPromises()
    expect(wrapper.find('[data-testid="runner-workspace-loading"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="runner-workspace-row"]')).toHaveLength(1)
  })

  it('shows a retryable load error with its own testid and retries on click', async () => {
    api.GET.mockResolvedValueOnce({ data: undefined, error: problem('Database temporarily unavailable.') })
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    const alert = wrapper.find('[data-testid="runner-workspace-load-error"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('Database temporarily unavailable.')
    expect(wrapper.find('[data-testid="runner-workspace-error"]').exists()).toBe(false)
    const retry = wrapper.find('[data-testid="error-alert-retry"]')
    expect(retry.exists()).toBe(true)

    api.GET.mockResolvedValueOnce(payload())
    await retry.trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="runner-workspace-load-error"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="runner-workspace-row"]')).toHaveLength(1)
  })

  it('falls back to the generic unavailable label for an unknown local runner state', async () => {
    api.GET.mockResolvedValueOnce(
      payload([FOLDER], { local_runner_available: false, local_runner_state: 'executor_stopped' }),
    )
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    expect(wrapper.find('[data-testid="runner-workspace-capability"]').text()).toContain('Local runner: unavailable.')
  })

  it('clears the read-only choice when a reload loses read-only support', async () => {
    api.GET.mockResolvedValueOnce(
      payload([FOLDER], { docker_engine_configured: true, docker_supports_read_only: true, local_supports_read_only: false }),
    ).mockResolvedValueOnce(
      payload([FOLDER], { docker_engine_configured: false, docker_supports_read_only: false, local_supports_read_only: false }),
    )
    api.POST.mockResolvedValue({ data: ADDED, error: null })
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    const readOnly = wrapper.find('[data-testid="runner-workspace-readonly-input"]')
    expect((readOnly.element as HTMLInputElement).disabled).toBe(false)
    await readOnly.setValue(true)
    expect((readOnly.element as HTMLInputElement).checked).toBe(true)
    await wrapper.find('[data-testid="runner-workspace-path-input"]').setValue('/srv/projects/project')
    await wrapper.find('[data-testid="runner-workspace-add"]').trigger('click')
    await flushPromises()

    expect((wrapper.find('[data-testid="runner-workspace-readonly-input"]').element as HTMLInputElement).checked).toBe(false)
  })

  it('surfaces a thrown add failure as an alert and keeps the entered path', async () => {
    api.POST.mockRejectedValueOnce(new TypeError('network down'))
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    await wrapper.find('[data-testid="runner-workspace-path-input"]').setValue('/srv/projects/project')
    await wrapper.find('[data-testid="runner-workspace-add"]').trigger('click')
    await flushPromises()

    const error = wrapper.find('[data-testid="runner-workspace-error"]')
    expect(error.exists()).toBe(true)
    expect(error.attributes('role')).toBe('alert')
    expect(error.text()).not.toBe('')
    expect((wrapper.find('[data-testid="runner-workspace-path-input"]').element as HTMLInputElement).value).toBe('/srv/projects/project')
  })

  it('keeps the confirmation open and reports an API refusal when removal fails', async () => {
    api.DELETE.mockResolvedValue({ data: undefined, error: problem('Database temporarily unavailable.') })
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    await wrapper.find('[data-testid="runner-workspace-remove"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="runner-workspace-remove-confirm"]').trigger('click')
    await flushPromises()

    const error = wrapper.find('[data-testid="runner-workspace-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('Database temporarily unavailable.')
    expect(wrapper.find('[data-testid="runner-workspace-remove-confirm"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="runner-workspace-row"]')).toHaveLength(1)
  })

  it('reports a thrown removal failure without dropping the folder', async () => {
    api.DELETE.mockRejectedValueOnce(new TypeError('network down'))
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    await wrapper.find('[data-testid="runner-workspace-remove"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="runner-workspace-remove-confirm"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="runner-workspace-error"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="runner-workspace-row"]')).toHaveLength(1)
  })
})
