import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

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
  name: 'Default workspace',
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

function payload(folders = [FOLDER]) {
  return {
    data: {
      folders,
      capability: {
        allowlist_enforced: true,
        local_runner_available: true,
        local_runner_state: 'available',
        default_workspace_path: '/home/dev/.farna-control/workspace',
        default_workspace_exists: true,
        local_supports_read_only: false,
        docker_supports_read_only: true,
        docker_engine_configured: true,
        workspace_selection_field: 'config_json.workspace_folder_id',
      },
    },
    error: null,
  }
}

function problem(detail: string) {
  return {
    type: 'urn:problem:modulo:bad_request',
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

  it('loads and renders allowlisted folders with resolved paths and capability', async () => {
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    expect(api.GET).toHaveBeenCalledWith('/api/v1/runners/workspaces')
    expect(wrapper.find('[data-testid="runner-workspace-capability"]').text()).toContain('/home/dev/.farna-control/workspace')
    expect(wrapper.findAll('[data-testid="runner-workspace-row"]')).toHaveLength(1)
    expect(wrapper.find('[data-testid="runner-workspace-path"]').text()).toBe(FOLDER.path)
    expect(wrapper.find('[data-testid="runner-workspace-default-badge"]').exists()).toBe(true)
    const removeButton = wrapper.find('[data-testid="runner-workspace-remove"]')
    expect(removeButton.attributes('aria-label')).toContain(FOLDER.path)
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

  it('removes a folder through the API and announces the outcome', async () => {
    api.DELETE.mockResolvedValue({ data: FOLDER, error: null })
    api.GET.mockResolvedValueOnce(payload()).mockResolvedValueOnce(payload([]))
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    await wrapper.find('[data-testid="runner-workspace-remove"]').trigger('click')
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

  it('shows a retryable error alert when loading fails and retries on click', async () => {
    api.GET.mockResolvedValueOnce({ data: undefined, error: problem('Database temporarily unavailable.') })
    const wrapper = mount(WorkspaceFoldersPanel)
    await flushPromises()

    const alert = wrapper.find('[data-testid="runner-workspace-error"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('Database temporarily unavailable.')
    const retry = wrapper.find('[data-testid="error-alert-retry"]')
    expect(retry.exists()).toBe(true)

    api.GET.mockResolvedValueOnce(payload())
    await retry.trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="runner-workspace-error"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="runner-workspace-row"]')).toHaveLength(1)
  })
})
